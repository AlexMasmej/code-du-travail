"""Merge an accepted contribution through GitHub's protected PR merge endpoint."""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from orchestrator_gate import (CHECK, OWNER_APPROVED, GitHub, SHA, StaleBranch, admin_title, all_comments,
                               authorization_current, base_tip, bound_gate_run, evaluate, lease_number, live_pr, pr_number, project_admin_route,
                               revision, verdict)
from review_sweep import BOT, login
from validate_contribution import Invalid, PATH, require


# Re-read GitHub's merge calculation and full check rollup immediately before merging.
# Page through formal change requests, including ones on a branch without required reviews.
READY = """query($owner:String!,$name:String!,$number:Int!,$base_ref:String!,$after:String,$checks:String) {
  repository(owner:$owner,name:$name) {
    ref(qualifiedName:$base_ref) {target {oid} branchProtectionRule {requiresStatusChecks requiredStatusCheckContexts}}
    pullRequest(number:$number) {
      state isDraft isCrossRepository baseRefName headRefOid baseRefOid mergeable mergeStateStatus reviewDecision
      latestOpinionatedReviews(first:100,after:$after) {
        nodes {state} pageInfo {hasNextPage endCursor}
      }
      commits(last:1) {nodes {commit {oid statusCheckRollup {state
          contexts(first:100,after:$checks) {pageInfo {hasNextPage endCursor} nodes {
            __typename
            ... on StatusContext {context state description targetUrl creator {login __typename} isRequired(pullRequestNumber:$number)}
            ... on CheckRun {name status conclusion isRequired(pullRequestNumber:$number)}
          }}
        }
        status {context(name:"orchestrateur/revue") {state description targetUrl creator {login __typename}}}
      }}}
    }
  }
}"""


def checked_gate(pr, head):
    nodes = pr["commits"]["nodes"]
    if len(nodes) != 1:
        return None
    commit = nodes[0]["commit"]
    gate = (commit.get("status") or {}).get("context")
    if (commit["oid"] != head or not gate or gate["state"] != "SUCCESS"
            or login(gate.get("creator")) != BOT):
        return None
    return gate


def passed_check(context):
    if context.get("__typename") == "StatusContext":
        return context.get("state") == "SUCCESS"
    return (context.get("__typename") == "CheckRun" and context.get("status") == "COMPLETED"
            and context.get("conclusion") in {"SUCCESS", "NEUTRAL", "SKIPPED"})


def trusted_run(api, repository, branch, base, url, *, conclusion="success"):
    prefix = re.escape(f"https://github.com/{repository}/actions/runs/")
    match = re.fullmatch(prefix + rf"([1-9][0-9]*)#base-{base}", url or "", re.IGNORECASE)
    if not match:
        return False
    run = api.request(f"actions/runs/{match[1]}")
    return (run["repository"]["full_name"].casefold() == repository.casefold()
            and run["path"] == ".github/workflows/review.yml" and run["head_branch"] == branch
            and run["head_sha"] == base and run["status"] == "completed" and run["conclusion"] == conclusion)


ACTIONS_APP_ID = 15368


def has_required_gate(checks, app_field):
    return any(check.get("context") == CHECK and check.get(app_field) == ACTIONS_APP_ID
               for check in checks or [])


def strict_gate_rule(rule):
    parameters = rule.get("parameters") or {}
    return (rule.get("type") == "required_status_checks"
            and parameters.get("strict_required_status_checks_policy") is True
            and has_required_gate(parameters.get("required_status_checks"), "integration_id"))


def require_strict_gate(api, branch):
    # Effective branch rules include rules inherited from a parent organization.
    # The ordinary merge endpoint accepts an expected head, but no expected base.
    name = quote(branch, safe="")
    diagnostics = []

    def read(endpoint):
        try:
            return api.request(endpoint)
        except HTTPError as error:
            if error.code not in (403, 404):
                raise
            diagnostics.append(f"{endpoint} : HTTP {error.code}")
            return None

    page = 1
    while True:
        rules = read(f"rules/branches/{name}?per_page=100&page={page}")
        if rules is None:
            break
        for rule in rules:
            if not strict_gate_rule(rule):
                continue
            rule_id = rule.get("ruleset_id")
            if type(rule_id) is not int or rule_id <= 0:
                continue
            source = read(f"rulesets/{rule_id}")
            if not source or source.get("id") != rule_id or source.get("enforcement") != "active":
                continue
            # Missing bypass_actors can mean GitHub hid them from this token.
            bypass = source.get("current_user_can_bypass")
            if bypass == "never" or (bypass is None and source.get("bypass_actors") == []):
                if any(strict_gate_rule(item) for item in source.get("rules", [])):
                    return
        if len(rules) < 100:
            break
        page += 1

    classic = read(f"branches/{name}/protection") or {}
    checks = classic.get("required_status_checks") or {}
    reviews = classic.get("required_pull_request_reviews") or {}
    allowances = reviews.get("bypass_pull_request_allowances") or {}
    if (checks.get("strict") is True and has_required_gate(checks.get("checks"), "app_id")
            and (classic.get("enforce_admins") or {}).get("enabled") is True
            and not any(app.get("id") == ACTIONS_APP_ID for app in allowances.get("apps", []))):
        return
    details = " (" + ", ".join(diagnostics) + ")" if diagnostics else ""
    raise RuntimeError(f"Fusion suspendue : impossible de confirmer sur {branch} le contrôle obligatoire "
                       f"strict {CHECK} de GitHub Actions sans contournement pour ce jeton{details}.")


class ProtectedMergeAPI(GitHub):
    """Limit writes to protected merges, branch updates with an expected SHA, and sync notices."""

    def __init__(self, repository, token, branch):
        super().__init__(repository, token)
        self.branch = branch

    def request(self, endpoint, payload=None, *, method=None, before_merge=None):
        if payload is not None or method not in (None, "GET"):
            if method == "PUT" and re.fullmatch(r"pulls/[1-9][0-9]*/merge", endpoint):
                require(isinstance(payload, dict) and set(payload) == {"sha", "merge_method"}
                        and payload["merge_method"] == "merge" and re.fullmatch(SHA, payload["sha"]),
                        "Paramètres de fusion invalides.")
                require_strict_gate(self, self.branch)
                if before_merge is not None:
                    before_merge()
            elif method == "PUT" and re.fullmatch(r"pulls/[1-9][0-9]*/update-branch", endpoint):
                require(isinstance(payload, dict) and set(payload) == {"expected_head_sha"}
                        and re.fullmatch(SHA, payload["expected_head_sha"]), "Tête attendue manquante.")
            else:
                require(method in (None, "POST") and re.fullmatch(r"issues/[1-9][0-9]*/comments", endpoint)
                        and isinstance(payload, dict) and set(payload) == {"body"}
                        and payload["body"].startswith("Actualisation de la contribution.")
                        and re.search(rf"<!-- actualisation-fork:{SHA} -->\Z", payload["body"]),
                        "Écriture étrangère à la fusion ou à l’actualisation.")
        return super().request(endpoint, payload, method=method)


def review_pages(repository, number, api=None, branch="main"):
    owner, name = repository.split("/")
    if api is None:
        api = GitHub(repository, os.environ["GH_TOKEN"])
    variables = {"owner": owner, "name": name, "number": number, "base_ref": "refs/heads/" + branch,
                 "after": None, "checks": None}
    while True:
        response = api.graphql(READY, variables)
        require(not response.get("errors"), "GitHub n’a pas pu vérifier les revues et les contrôles.")
        repository_state = response["data"]["repository"]
        pr = repository_state["pullRequest"]
        # baseRefOid can retain the PR's opening snapshot after main advances.
        # Every page must instead identify the live branch reference.
        live_base = ((repository_state.get("ref") or {}).get("target") or {}).get("oid")
        require(re.fullmatch(SHA, live_base or ""), "Pointe de fusion GitHub non vérifiable.")
        require(pr is not None, "PR de fusion GitHub introuvable.")
        pr["classicProtection"] = repository_state["ref"].get("branchProtectionRule", {})
        pr["liveBaseRefOid"] = live_base
        yield pr
        reviews = pr["latestOpinionatedReviews"]["pageInfo"]
        rollup = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        checks = rollup["contexts"]["pageInfo"] if rollup else {"hasNextPage": False}
        if not reviews["hasNextPage"] and not checks["hasNextPage"]:
            return
        if reviews["hasNextPage"]:
            variables["after"] = reviews["endCursor"]
        if checks["hasNextPage"]:
            variables["checks"] = checks["endCursor"]


def required_contexts(api, branch, classic):
    """Include effective requirements with no result on this head yet."""
    required = set()
    if classic is not None:
        require(isinstance(classic, dict) and type(classic.get("requiresStatusChecks")) is bool,
                "Contrôles classiques de la branche inconnus.")
        if classic["requiresStatusChecks"]:
            names = classic.get("requiredStatusCheckContexts")
            require(isinstance(names, list) and all(isinstance(n, str) and n for n in names),
                    "Liste des contrôles classiques illisible.")
            required.update(names)
    page = 1
    while True:
        try:
            rules = api.request(f"rules/branches/{quote(branch, safe='')}?per_page=100&page={page}")
        except HTTPError as error:
            if error.code not in (403, 404):
                raise
            raise Invalid(f"Règles effectives de {branch} indisponibles (HTTP {error.code}).") from error
        require(isinstance(rules, list), "Règles effectives inconnues.")
        for rule in rules:
            kind = rule.get("type")
            require(kind in {"required_status_checks", "pull_request", "deletion", "non_fast_forward",
                             "creation", "update", "required_linear_history", "required_signatures"},
                    f"Règle non vérifiable pour une fusion instable : {kind}.")
            if kind == "required_status_checks":
                checks = (rule.get("parameters") or {}).get("required_status_checks")
                require(isinstance(checks, list) and all(isinstance(c, dict) and isinstance(c.get("context"), str)
                        and c["context"] for c in checks), "Liste des contrôles obligatoires illisible.")
                required.update(c["context"] for c in checks)
        if len(rules) < 100:
            require(CHECK in required, f"Obligation de {CHECK} non confirmée dans les règles de branche.")
            return required
        page += 1


def merge_ready(api, repository, branch, pr, head, base, *, owner=False):
    required_passed = set()
    gate_required = False
    optional_unfinished = False
    snapshot = None
    for fresh in review_pages(repository, pr["number"], api, branch):
        require(fresh["state"] == "OPEN" and not fresh["isDraft"], "PR fermée ou en brouillon.")
        require(fresh["baseRefName"] == branch and (fresh["headRefOid"], fresh.get("liveBaseRefOid")) == (head, base),
                "La tête ou la base a changé pendant la vérification GitHub.")
        decision = fresh["reviewDecision"]
        require(decision in (None, "APPROVED"), f"Revue GitHub : {decision}.")
        require(all(r["state"] != "CHANGES_REQUESTED" for r in fresh["latestOpinionatedReviews"]["nodes"]),
                "Une revue GitHub demande des modifications.")
        require(fresh["mergeable"] == "MERGEABLE", f"Fusion GitHub : {fresh['mergeable']}.")
        state = fresh["mergeStateStatus"]
        gate = checked_gate(fresh, head)
        require(gate, f"Contrôle {CHECK} absent, périmé ou non validé par GitHub Actions.")
        if owner:
            require(fresh.get("isCrossRepository") is False and gate.get("description") == OWNER_APPROVED
                    and gate.get("creator", {}).get("__typename") == "Bot", "Voie propriétaire non confirmée.")
        rollup = fresh["commits"]["nodes"][0]["commit"].get("statusCheckRollup") or {}
        aggregate = rollup.get("state")
        require(aggregate in {"SUCCESS", "PENDING", "EXPECTED", "FAILURE", "ERROR"},
                f"État des contrôles indisponible (fusion {state}).")
        current = (state, aggregate, gate.get("targetUrl"), fresh.get("classicProtection", {}))
        require(snapshot is None or snapshot == current, "État GitHub modifié pendant la pagination.")
        snapshot = current
        contexts = rollup.get("contexts") or {}
        require(isinstance(contexts.get("nodes"), list) and type((contexts.get("pageInfo") or {}).get("hasNextPage")) is bool,
                "Liste des contrôles GitHub incomplète.")
        for check in contexts["nodes"]:
            kind = check.get("__typename")
            label = check.get("context") if kind == "StatusContext" else check.get("name")
            required = check.get("isRequired")
            require(kind in {"StatusContext", "CheckRun"} and type(required) is bool,
                    f"Caractère obligatoire du contrôle {label or kind} inconnu.")
            passed = passed_check(check)
            if required:
                outcome = check.get("conclusion") or check.get("status") or check.get("state")
                require(passed, f"Contrôle obligatoire {label or kind} : {outcome} (fusion {state}).")
                required_passed.add(label)
                gate_required |= kind == "StatusContext" and label == CHECK
            elif not passed:
                optional_unfinished = True
    require(snapshot and gate_required, f"Contrôle obligatoire {CHECK} absent du bilan GitHub.")
    state, aggregate, url, classic = snapshot
    require(state in {"CLEAN", "UNSTABLE"}, f"GitHub bloque la fusion : {state}.")
    if state == "UNSTABLE" or aggregate != "SUCCESS":
        if not owner:
            absent = required_contexts(api, branch, classic) - required_passed
            require(not absent, f"Contrôles obligatoires absents : {', '.join(sorted(absent))}.")
        # A suite without check runs may coexist with a fully green commit rollup.
        require(optional_unfinished or (not owner and aggregate == "SUCCESS"),
                f"Bilan {aggregate} inexpliqué pour la fusion {state}.")
    if owner:
        run = bound_gate_run(api, repository, pr["number"], head, base, branch, url)
        require(run and run.get("status") == "completed" and run.get("conclusion") == "success",
                "Exécution du contrôle propriétaire non confirmée pour ces révisions.")
    else:
        require(trusted_run(api, repository, branch, base, url), "Exécution du contrôle juridique non confirmée.")
    return state.lower()


def owner_route(api, repository, pr):
    if not admin_title(pr):
        return None
    return project_admin_route(
        api, repository, pr["number"], (pr.get("user") or {}).get("login", ""),
        (pr["head"].get("repo") or {}).get("full_name", ""), pr["head"]["sha"], pr["base"]["sha"],
        pr["changed_files"], title=pr["title"], pr=pr,
    )


def merge_candidate(api, repository, branch, reviewer, root, number, *, expected=None, publication_output=None):
    pr = live_pr(api, number, branch)
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    require(pr["state"] == "open" and not pr["draft"] and pr["base"]["ref"] == branch
            and pr["base"]["repo"]["full_name"].casefold() == repository.casefold(), "PR indisponible.")
    require(re.fullmatch(SHA, head) and re.fullmatch(SHA, base), "Révisions invalides.")
    require(expected is None or (head, base) == expected, "La version demandée a changé.")
    route = owner_route(api, repository, pr)
    require(route in (None, "owner"), "Périmètre du projet ou révisions à vérifier.")
    owner = route == "owner"
    authorization = {}
    if owner:
        checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        require(checkout == base, "Le code de fusion ne correspond pas à la base examinée.")
    else:
        status, reason = evaluate(api, root, pr, reviewer, authorization_snapshot=authorization)
        require(status == "success", reason)
    merge_state = merge_ready(api, repository, branch, pr, head, base, owner=owner)

    latest = live_pr(api, number, branch)
    require(revision(latest) == revision(pr) and latest["mergeable"] is True
            and latest["mergeable_state"] == merge_state, "La PR a changé.")
    refs = []
    if not owner:
        rechecked = {}
        status, reason = evaluate(api, root, latest, reviewer, cross_refs=refs, authorization_snapshot=rechecked)
        require(status == "success", reason)
        require(rechecked == authorization, "Preuve du verdict modifiée pendant la vérification.")
    require(merge_ready(api, repository, branch, latest, head, base, owner=owner) == merge_state,
            "Les contrôles ont changé.")

    def confirm_owner():
        # GitHub binds the PUT to the head, not mutable PR metadata. Recheck the
        # title history and classification after the last protection/ruleset read.
        current = live_pr(api, number, branch)
        require(revision(current) == revision(pr) and current["mergeable"] is True
                and current["mergeable_state"] == merge_state and owner_route(api, repository, current) == "owner",
                "Identité, titre, révisions ou périmètre du projet modifiés.")
        require(revision(live_pr(api, number, branch)) == revision(current),
                "La PR a changé pendant la vérification finale du périmètre.")

    def confirm_legal():
        # Protection discovery performs network reads. Bind the legal evidence
        # again after those reads, at the protected write boundary.
        current = live_pr(api, number, branch)
        require(revision(current) == revision(pr) and current.get("mergeable") is True
                and current.get("mergeable_state") == merge_state, "La PR a changé avant la fusion.")
        if authorization:
            require(authorization_current(api, root, current, reviewer, authorization, refs),
                    "La preuve du verdict ou son attribution a changé.")
        else:
            require(verdict(all_comments(api, number), reviewer, head, base, refs) == "accepter",
                    "Décision retirée.")
            require(api.request(f"issues/{lease_number(current.get('body'))}")["state"] == "open",
                    "Attribution fermée.")
        require(merge_ready(api, repository, branch, current, head, base) == merge_state,
                "Les contrôles ont changé avant la fusion.")
        require(revision(live_pr(api, number, branch)) == revision(current),
                "La PR a changé pendant la vérification finale de la preuve.")

    if not owner:
        require(api.request(f"issues/{lease_number(latest.get('body'))}")["state"] == "open", "Attribution fermée.")
        if authorization:
            require(authorization_current(api, root, latest, reviewer, authorization, refs),
                    "Décision ou contexte retiré.")
        else:
            require(verdict(all_comments(api, number), reviewer, head, base, refs) == "accepter", "Décision retirée.")
    require(base_tip(api, branch) == base, "La branche de base a avancé.")
    # GitHub's ordinary merge operation enforces the expected head and applicable rules.
    # A strict up-to-date branch rule also enforces freshness of the base on the server.
    result = api.request(f"pulls/{number}/merge", {"sha": head, "merge_method": "merge"}, method="PUT",
                         before_merge=confirm_owner if owner else confirm_legal)
    if result.get("merged") is not True or not re.fullmatch(SHA, result.get("sha") or ""):
        raise RuntimeError("GitHub n’a pas confirmé la fusion demandée.")
    commit = api.request("git/commits/" + result["sha"])
    if [parent["sha"] for parent in commit["parents"]] != [base, head]:
        raise RuntimeError(f"Fusion #{number} enregistrée mais parents différents des commits examinés.")
    # Only legal contributions require the downstream manuscript and assignment refresh.
    if not owner and publication_output is not None:
        with open(publication_output, "a", encoding="utf-8") as output:
            print(f"pr={number}", file=output)
    return result["sha"]


def ordinary_blob(api, commit, path):
    tree_sha = api.request(f"git/commits/{commit}")["tree"]["sha"]
    parts = path.split("/")
    for i, name in enumerate(parts):
        tree = api.request(f"git/trees/{tree_sha}")
        require(tree.get("truncated") is False, "Arbre Git incomplet.")
        matches = [entry for entry in tree["tree"] if entry["path"] == name]
        if not matches:
            return None
        require(len(matches) == 1, "Chemin ambigu.")
        entry = matches[0]
        require(re.fullmatch(SHA, entry["sha"]), "Identifiant d’objet Git invalide.")
        if i == len(parts) - 1:
            require(entry["type"] == "blob" and entry["mode"] == "100644", "Fiche non ordinaire.")
            return entry["sha"]
        require(entry["type"] == "tree" and entry["mode"] == "040000", "Répertoire Git invalide.")
        tree_sha = entry["sha"]


def reviewed_diff(api, pr, base, *, behind_only=False):
    head = pr["head"]["sha"]
    comparison = api.request(f"compare/{base}...{head}?per_page=1")
    ancestor = comparison["merge_base_commit"]["sha"]
    require(re.fullmatch(SHA, ancestor), "Ancêtre commun invalide.")
    if behind_only and ancestor == base:
        return ancestor, None
    files = comparison.get("files", [])
    live_files = api.request(f"pulls/{pr['number']}/files?per_page=2")
    require(pr.get("changed_files") == 1 and len(files) == len(live_files) == 1,
            "Différentiel complet de la fiche indisponible.")
    path, status, blob = (files[0].get(key) for key in ("filename", "status", "sha"))
    require(path and PATH.fullmatch(path) and status in ("added", "modified") and re.fullmatch(SHA, blob or "")
            and (path, status, blob) == tuple(live_files[0].get(key) for key in ("filename", "status", "sha"))
            and ordinary_blob(api, head, path) == blob, "Le différentiel ne correspond pas à la fiche.")
    original = ordinary_blob(api, ancestor, path)
    require((original is None) == (status == "added"), "État antérieur de la fiche incohérent.")
    return ancestor, (path, status, blob, original)


def verified_refresh(api, number, branch, old_head, base, before):
    # GitHub applies update-branch asynchronously. A delayed update never carries an approval.
    for delay in (0, 2, 4, 8, 12, 18):
        if delay:
            time.sleep(delay)
        pr = live_pr(api, number, branch)
        require(pr["state"] == "open" and not pr["draft"] and pr["base"]["ref"] == branch,
                "La PR a changé pendant l’actualisation.")
        head = pr["head"]["sha"]
        if pr["base"]["sha"] != base:
            return head, False
        if head == old_head:
            continue
        parents = api.request(f"git/commits/{head}")["parents"]
        if sorted(parent["sha"] for parent in parents) != sorted([old_head, base]):
            return head, False
        try:
            ancestor, after = reviewed_diff(api, pr, base)
        except Invalid as error:
            print(f"PR #{number} · revue complète requise · {error}")
            return head, False
        current = live_pr(api, number, branch)
        return head, (revision(current) == revision(pr) and ancestor == base and after == before)
    return None, False


def has_notice(items, marker):
    return any(item["user"]["login"] == BOT and item["body"].splitlines()[-1:] == [marker] for item in items)


def sync_notice(api, number, marker, message):
    if not has_notice(all_comments(api, number), marker):
        api.request(f"issues/{number}/comments", {"body": f"Actualisation de la contribution. {message}\n\n{marker}"})


def write_sync_recheck(api, repository, branch, number, head, base, output):
    """Export only a verified, still-current pair to the separate dispatch-only job."""
    if output is None:
        return False
    require(re.fullmatch(SHA, head) and re.fullmatch(SHA, base), "Révisions de reprise invalides.")
    current = live_pr(api, number, branch)
    if (current["state"] != "open" or current["draft"] or current["base"]["ref"] != branch
            or (current["head"]["sha"], current["base"]["sha"]) != (head, base)
            or current["base"]["repo"]["full_name"].casefold() != repository.casefold()
            or revision(live_pr(api, number, branch)) != revision(current)):
        return False
    # These are routing hints, never a favorable status. review.yml checks its
    # trusted checkout and the live pair again before reading the legal proof.
    with open(output, "a", encoding="utf-8") as destination:
        print(f"synced_pr={pr_number(number)}\nsynced_head={head}\nsynced_base={base}", file=destination)
    return True


def refresh_candidate(api, repository, branch, reviewer, root, number, expected_head, base, *, recheck_output=None):
    marker = f"<!-- actualisation-fork:{expected_head} -->"
    pr = live_pr(api, number, branch)
    source = pr["head"].get("repo") or {}
    target = pr["base"].get("repo") or {}
    if (pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != branch or pr["base"]["sha"] != base
            or pr["head"]["sha"] != expected_head or pr["mergeable"] is not True
            or target.get("full_name", "").casefold() != repository.casefold() or not source.get("full_name")):
        return False
    fork = source["full_name"].casefold() != repository.casefold()
    if not fork and pr["head"]["ref"] in (branch, "agent-ledger", "review-ledger"):
        return False
    ancestor, before = reviewed_diff(api, pr, base, behind_only=True)
    if ancestor == base:
        return False
    for fresh in review_pages(repository, number, api, branch):
        if (fresh["state"] != "OPEN" or fresh["isDraft"] or fresh["baseRefName"] != branch
                or fresh["headRefOid"] != expected_head or fresh.get("liveBaseRefOid") != base
                or fresh["mergeable"] != "MERGEABLE"
                or fresh["reviewDecision"] == "CHANGES_REQUESTED"
                or any(r["state"] == "CHANGES_REQUESTED" for r in fresh["latestOpinionatedReviews"]["nodes"])):
            return False

    def still_accepted():
        latest = live_pr(api, number, branch)
        if revision(latest) != revision(pr):
            return False
        refs = []
        authorization = {}
        if evaluate(api, root, latest, reviewer, for_merge=False, cross_refs=refs,
                    authorization_snapshot=authorization)[0] != "success":
            return False
        latest = live_pr(api, number, branch)
        items = list(all_comments(api, number))
        return (revision(latest) == revision(pr) and latest.get("mergeable") is True
                and latest["head"]["ref"] == pr["head"]["ref"]
                and latest.get("maintainer_can_modify") == pr.get("maintainer_can_modify")
                and (authorization_current(api, root, latest, reviewer, authorization, refs) if authorization else
                     verdict(items, reviewer, expected_head, base, refs) == "accepter")
                and not has_notice(items, marker)
                and api.request(f"issues/{lease_number(pr.get('body'))}")["state"] == "open"
                and base_tip(api, branch) == base)

    if not still_accepted():
        return False
    notice = (f"Le robot ne peut pas actualiser ce fork. Merci de fusionner `{branch}` "
              f"dans la branche de cette PR et de pousser le résultat. La nouvelle tête sera revue.")
    if fork and pr.get("maintainer_can_modify") is not True:
        sync_notice(api, number, marker, notice)
        print(f"PR #{number} · actualisation attendue du contributeur (fork en lecture seule).")
        return False
    try:
        api.request(f"pulls/{number}/update-branch", {"expected_head_sha": expected_head}, method="PUT")
    except HTTPError as error:
        if not fork or error.code != 403:
            raise
        detail = error.read(4096).decode("utf-8", errors="replace").lower()
        headers = {key.lower(): value for key, value in (error.headers or {}).items()}
        if ("rate limit" in detail or "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"
                or not any(reason in detail for reason in ("write access", "resource not accessible", "permission"))):
            raise
        if still_accepted():
            sync_notice(api, number, marker, notice)
        return False

    try:
        head, verified = verified_refresh(api, number, branch, expected_head, base, before)
        if verified:
            print(f"PR #{number} · parents Git de {head} confirmés : {expected_head} et {base}. "
                  f"Le différentiel complet et le blob {before[2]} sont identiques. Preuve du verdict à revalider.")
            if write_sync_recheck(api, repository, branch, number, head, base, recheck_output):
                print(f"PR #{number} · cible exacte {head} sur {base} exportée pour le job de contrôle.")
        elif head:
            print(f"PR #{number} · filiation, base ou différentiel non confirmés pour {head}. Revue complète requise.")
        else:
            print(f"PR #{number} · actualisation encore en cours. Nouvelle tête à revoir intégralement.")
    except Invalid as error:
        print(f"PR #{number} · preuve d’actualisation incomplète, revue intégrale nécessaire · {error}")
    # The dispatch-only job explicitly wakes the gate: GITHUB_TOKEN branch
    # updates need not emit a PR signal. Unverified updates export no target.
    return True


def run_target(api, repository, branch, reviewer, root, number, head, base, *, publication_output=None):
    """Treat a dispatch as a routing hint. Only the current live pair can act."""
    number = pr_number(number)
    require(re.fullmatch(SHA, head) and re.fullmatch(SHA, base), "Révisions de fusion invalides.")
    try:
        try:
            sha = merge_candidate(api, repository, branch, reviewer, root, number, expected=(head, base),
                                  publication_output=publication_output)
        except StaleBranch as error:
            print(f"PR #{number} · {error}")
            # evaluate confirms a current acceptance before reporting stale ancestry.
            if refresh_candidate(api, repository, branch, reviewer, root, number, head, base,
                                 recheck_output=publication_output):
                print(f"PR #{number} · actualisation demandée, preuve du verdict à revalider.")
            return None
    except Invalid as error:
        print(f"PR #{number} en attente · {error}")
        return None
    except HTTPError as error:
        if error.code not in (405, 409, 422):
            raise
        try:
            detail = " ".join(json.loads(error.read(4096)).get("message", "").split())[:400]
        except (ValueError, OSError, AttributeError):
            detail = ""
        print(f"PR #{number} différée par GitHub · HTTP {error.code} {detail}".rstrip())
        return None
    print(f"PR #{number} fusionnée · {sha}")
    return number


def run(api, repository, branch, reviewer, root, queue):
    """The legacy queue entry point considers only its first row."""
    row = next(iter(queue), None)
    if row and not row["isDraft"] and checked_gate(row, row["headRefOid"]):
        return run_target(api, repository, branch, reviewer, root, row["number"], row["headRefOid"], base_tip(api, branch))
    return None


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    default = os.environ["DEFAULT_BRANCH"]
    account = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    api = ProtectedMergeAPI(repo, os.environ["GH_TOKEN"], default)
    api.usage.report_at_exit()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    require(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and os.environ["GITHUB_REF"] == f"refs/heads/{default}", "Déclencheur de fusion invalide.")
    target = event["inputs"]
    merged = run_target(api, repo, default, account, Path.cwd(), target["pr"], target["head"], target["base"],
                        publication_output=os.environ["GITHUB_OUTPUT"])
    if merged is not None:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"merged_pr={merged}", file=output)
