"""Merge an accepted contribution through GitHub's protected PR merge endpoint."""
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from orchestrator_gate import (CHECK, CORRECTED_REVIEW, DECISION, FIRST_REVIEW, OWNER_APPROVED, GitHub, GitHubRateLimit,
                               SHA, StaleBranch, admin_title, all_comments, authorization_current, base_tip,
                               bound_gate_run, evaluate, github_time, lease_number, live_pr, pr_number,
                               project_admin_route, revision, verdict)
from review_sweep import BOT, login
from validate_contribution import Invalid, PATH, require


# A second exact run can replace the successful status while its notify
# job is finishing. Give it time to complete before the one full recheck.
GATE_COMPLETION_DELAY = 25
TARGET_REST_FLOOR = 100
SYNC_DELAY = 30 * 60
SYNC_MAX_ATTEMPTS = 5  # 30 minutes, then 1, 2, 4 and at most 8 hours.
SYNC_RETENTION = 14 * 24 * 60 * 60
SYNC_RECORD_LIMIT = 512
SYNC_METADATA = re.compile(r"<!-- actualisation-reprise:(\{[^\n]{1,1024}\}) -->")
ACTIONS_BOT_ID = 41898282


def valid_sync_record(record, head=None):
    fields = {"head", "attempts", "attempted_at", "retry_at", "reason", "consent", "capability"}
    require(isinstance(record, dict) and set(record) == fields
            and re.fullmatch(SHA, record.get("head") or "")
            and (head is None or record["head"] == head)
            and type(record.get("attempts")) is int and 0 <= record["attempts"] <= SYNC_MAX_ATTEMPTS
            and type(record.get("attempted_at")) is int and type(record.get("retry_at")) is int
            and 0 <= record["attempted_at"] <= record["retry_at"] <= 9999999999
            and record.get("reason") in {"legacy", "consent", "attempt", "permission"}
            and (record.get("consent") is None or type(record["consent"]) is bool)
            and isinstance(record.get("capability"), str)
            and re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", record["capability"]),
            "État de reprise du fork invalide ; aucune nouvelle actualisation autorisée.")
    delay = record["retry_at"] - record["attempted_at"]
    if record["reason"] in {"attempt", "permission"}:
        require(record["attempts"] >= 1 and record["consent"] is True
                and delay == SYNC_DELAY * 2 ** (record["attempts"] - 1),
                "Délai de reprise du fork incohérent.")
    elif record["reason"] == "consent":
        require(record["attempts"] == 0 and record["consent"] is False and delay == 0,
                "État d’autorisation du fork incohérent.")
    else:
        require(record["attempts"] == 0 and record["consent"] is None and delay == SYNC_DELAY
                and record["capability"] == "", "Ancienne consigne de reprise incohérente.")
    return record


def sync_notice_record(item, head):
    body = item.get("body") or ""
    matches = SYNC_METADATA.findall(body)
    if "<!-- actualisation-reprise:" in body:
        require(len(matches) == 1 and body.count("<!-- actualisation-reprise:") == 1,
                "Métadonnées de reprise du fork illisibles.")
        try:
            return valid_sync_record(json.loads(matches[0]), head)
        except (ValueError, TypeError) as error:
            raise Invalid("Métadonnées de reprise du fork illisibles.") from error
    # Old notices are a cooldown hint, never a permanent refusal. Missing or
    # timezone-free dates cannot safely bootstrap a retry after cache loss.
    created = item.get("created_at")
    require(isinstance(created, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", created),
            "Date UTC de l’ancienne consigne indisponible ; reprise différée.")
    try:
        attempted = int(datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp())
    except (ValueError, OverflowError) as error:
        raise Invalid("Date de l’ancienne consigne invalide.") from error
    return valid_sync_record(dict(head=head, attempts=0, attempted_at=attempted,
                                  retry_at=attempted + SYNC_DELAY, reason="legacy", consent=None, capability=""))


def sync_retry_record(state, number, head, comments):
    marker = f"<!-- actualisation-fork:{head} -->"
    records = []
    prior = state.setdefault("sync", {}).get(str(number))
    if prior is not None:
        valid_sync_record(prior)
        if prior["head"] == head:
            records.append(prior)
    for item in comments:
        if has_notice([item], marker):
            records.append(sync_notice_record(item, head))
    if not records:
        return None
    # The durable bot notice recovers the latest permission failure if the
    # cache is evicted. Main advancing never resets this per-head deadline.
    record = max(records, key=lambda row: (row["attempted_at"], row["retry_at"]))
    state["sync"][str(number)] = dict(record)
    return record


def retry_time(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def branch_update_refusal(detail):
    """Tell a missing workflow scope from an ordinary permission denial.

    A rate-limit body is not classified here; the caller still treats it as shared
    quota. Anything else stays an error so an unexpected 403 cannot become a skip.
    """
    text = " ".join((detail or "").lower().split())
    if "workflow" in text and "scope" in text:
        return "workflow"
    if any(phrase in text for phrase in ("write access", "resource not accessible", "permission")):
        return "permission"
    return None


def sync_deferred(api, repository, branch, state, number, head, capability):
    prior = (state or {}).get("sync", {}).get(str(number))
    if prior is None:
        return False
    valid_sync_record(prior)
    if prior["head"] != head:
        return False
    if prior["consent"] is False:
        # Consent can change without a new commit. One live metadata read is
        # enough to keep waiting; granting consent still enters every legal check.
        current = api.request(f"pulls/{number}")
        source = (current.get("head") or {}).get("repo") or {}
        target = (current.get("base") or {}).get("repo") or {}
        if (current.get("state") == "open" and current.get("draft") is False
                and (current.get("head") or {}).get("sha") == head
                and (current.get("base") or {}).get("ref") == branch
                and target.get("full_name", "").casefold() == repository.casefold()
                and source.get("full_name") and source["full_name"].casefold() != repository.casefold()
                and current.get("maintainer_can_modify") is False):
            print(f"PR #{number} · actualisation attendue : autorisation du contributeur toujours absente.")
            return True
        return False
    if ((prior["reason"] != "legacy" and capability and prior["capability"] != capability)
            or prior["retry_at"] <= int(time.time())):
        return False
    print(f"PR #{number} · actualisation différée jusqu’au {retry_time(prior['retry_at'])} "
          f"({prior['reason']}).")
    return True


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


def trusted_review_run(api, repository, branch, base, url):
    prefix = re.escape(f"https://github.com/{repository}/actions/runs/")
    match = re.fullmatch(prefix + rf"([1-9][0-9]*)#base-{base}", url or "", re.IGNORECASE)
    if not match:
        return None
    run = api.request(f"actions/runs/{match[1]}")
    if ((run.get("repository") or {}).get("full_name", "").casefold() == repository.casefold()
            and run.get("path") == ".github/workflows/review.yml" and run.get("head_branch") == branch
            and run.get("head_sha") == base):
        return run
    return None


def trusted_run(api, repository, branch, base, url, *, conclusion="success"):
    run = trusted_review_run(api, repository, branch, base, url)
    return bool(run and run.get("status") == "completed" and run.get("conclusion") == conclusion)


class CompletingGate(Invalid):
    """A bound check is finishing; no merge write has been attempted."""


def exact_gate_completing(run, repository, number, head, base, url):
    if not run or run.get("status") not in {"queued", "in_progress"} or run.get("conclusion") is not None:
        return False
    origin, source = run.get("repository") or {}, run.get("head_repository") or {}
    identifier = run.get("id")
    return (type(identifier) is int and identifier > 0
            and url.casefold() == f"https://github.com/{repository}/actions/runs/{identifier}#base-{base}".casefold()
            and run.get("event") == "workflow_dispatch"
            and run.get("display_title") == f"revue #{number} {head} {base}"
            and type(origin.get("id")) is int and origin["id"] > 0
            and type(source.get("id")) is int and source["id"] == origin["id"]
            and source.get("full_name", "").casefold() == repository.casefold())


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


class ForkSyncAPI(GitHub):
    """One optional credential, bound to one repository, PR and expected head."""

    def __init__(self, repository, token, number, head):
        super().__init__(repository, token)
        self.endpoint = f"pulls/{pr_number(number)}/update-branch"
        require(re.fullmatch(SHA, head or ""), "Tête d’actualisation invalide.")
        self.expected_head = head

    def _send(self, url, payload, method, endpoint):
        # Guard the final transport too: inherited GraphQL, status and quota
        # helpers must never turn this credential into a general-purpose client.
        require(endpoint == self.endpoint and url == self.url + self.endpoint and method == "PUT"
                and isinstance(payload, dict) and set(payload) == {"expected_head_sha"}
                and payload["expected_head_sha"] == self.expected_head,
                "Le jeton d’actualisation ne peut servir qu’à la requête exacte update-branch autorisée.")
        return super()._send(url, payload, method, endpoint)


class ProtectedMergeAPI(GitHub):
    """Limit writes to protected merges, branch updates with an expected SHA, and sync notices."""

    def __init__(self, repository, token, branch, *, fork_sync_token=""):
        super().__init__(repository, token)
        self.branch = branch
        self.repository = repository
        self._fork_sync_token = fork_sync_token
        self._read_retry_used = False

    def request(self, endpoint, payload=None, *, method=None, before_merge=None, notice_pr=None, before_notice=None,
                fork_sync=False, before_sync=None):
        require(type(fork_sync) is bool and (not fork_sync or
                (method == "PUT" and re.fullmatch(r"pulls/[1-9][0-9]*/update-branch", endpoint)
                 and callable(before_sync))), "Sélection du jeton d’actualisation invalide.")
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
                if fork_sync and self._fork_sync_token:
                    # All fresh reads and legal checks still use this primary
                    # client. The alternate identity gets only the exact PUT.
                    require(before_sync(), "La PR, son consentement ou sa décision a changé avant l’actualisation.")
                    updater = ForkSyncAPI(self.repository, self._fork_sync_token,
                                          int(endpoint.split("/")[1]), payload["expected_head_sha"])
                    try:
                        return updater.request(endpoint, payload, method=method)
                    finally:
                        # Count the write without confusing two identities'
                        # remaining quota. Never retry with another credential.
                        self.usage.calls.update(updater.usage.calls)
            elif method == "PATCH" and re.fullmatch(r"issues/comments/[1-9][0-9]*", endpoint):
                require(type(notice_pr) is int and notice_pr > 0 and callable(before_notice)
                        and isinstance(payload, dict) and set(payload) == {"body"}
                        and isinstance(payload["body"], str) and len(payload["body"]) <= 2048
                        and payload["body"].startswith("Actualisation de la contribution."),
                        "Modification étrangère à une consigne de reprise.")
                marker = re.search(rf"<!-- actualisation-fork:({SHA}) -->\Z", payload["body"])
                require(marker is not None and len(SYNC_METADATA.findall(payload["body"])) == 1,
                        "Identité de la consigne de reprise absente.")
                sync_notice_record(payload, marker[1])
                current = super().request(endpoint)
                actor = current.get("user") or {}
                require(current.get("id") == int(endpoint.rsplit("/", 1)[1])
                        and current.get("issue_url") == self.url + f"issues/{notice_pr}"
                        and actor.get("login") == BOT and actor.get("id") == ACTIONS_BOT_ID
                        and actor.get("type") == "Bot" and has_notice([current], marker[0]),
                        "La consigne n’appartient pas au robot de cette PR et de cette tête.")
                require(before_notice(), "La PR ou sa décision a changé avant la mise à jour de la consigne.")
            else:
                require(method in (None, "POST") and re.fullmatch(r"issues/[1-9][0-9]*/comments", endpoint)
                        and isinstance(payload, dict) and set(payload) == {"body"}
                        and payload["body"].startswith("Actualisation de la contribution.")
                        and re.search(rf"<!-- actualisation-fork:{SHA} -->\Z", payload["body"]),
                        "Écriture étrangère à la fusion ou à l’actualisation.")
        # Never replay a write, or start a second retry sequence in this worker.
        if payload is not None or method not in (None, "GET") or self._read_retry_used:
            return super().request(endpoint, payload, method=method)
        # #11323: two consecutive 503s reading the verdict stalled a clean
        # acceptance. Allow one further GET of that same comments page only.
        comments = re.fullmatch(r"issues/[1-9][0-9]*/comments\?per_page=100&page=[1-9][0-9]*", endpoint)
        for delay in ((1, 4) if comments else (1,)):
            try:
                return super().request(endpoint, payload, method=method)
            except HTTPError as error:
                headers = {key.lower(): value for key, value in (error.headers or {}).items()}
                remaining = headers.get("x-ratelimit-remaining", self.usage.remaining.get("core", ""))
                if (error.code not in (500, 502, 503, 504) or "retry-after" in headers
                        or (remaining.isdecimal() and int(remaining) <= self.reserve)):
                    raise
                if delay == 4 and (not remaining.isdecimal() or int(remaining) <= TARGET_REST_FLOOR):
                    raise
                self._read_retry_used = True
                print(f"Lecture GitHub {endpoint} interrompue (HTTP {error.code}), reprise après {delay} s.")
                error.close()
                time.sleep(delay)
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
        run = trusted_review_run(api, repository, branch, base, url)
        if exact_gate_completing(run, repository, pr["number"], head, base, url):
            raise CompletingGate(f"Le contrôle exact {run['id']} termine encore son exécution.")
        require(run and run.get("status") == "completed" and run.get("conclusion") == "success",
                "Exécution du contrôle juridique non confirmée.")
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
    if (publication_output is not None and expected is not None and head == expected[0] and base != expected[1]
            and pr["draft"] is False and pr.get("number") == number
            and type(pr.get("changed_files")) is int and pr["changed_files"] == 1):
        # A can merge while B waits in the serialized workflow queue. Relay
        # B's original routing hint once to the inspector, which rereads B
        # and deduplicates work on the current pair. Never export a synced
        # pair, favorable gate or merge result on this path.
        files = api.request(f"pulls/{number}/files?per_page=2")
        if (isinstance(files, list) and len(files) == 1 and isinstance(files[0], dict)
                and files[0].get("status") in ("added", "modified") and PATH.fullmatch(files[0].get("filename") or "")):
            with open(publication_output, "a", encoding="utf-8") as destination:
                print("stale_merge=true", file=destination)
            print(f"PR #{number} · base passée de {expected[1]} à {base}, cible à réinspecter.")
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

    merge_started_at = None

    def confirm_legal():
        nonlocal merge_started_at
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
        if os.getenv("REVIEW_EVENTS_FILE"):
            merge_started_at = datetime.now(timezone.utc).isoformat()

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
    try:
        result = api.request(f"pulls/{number}/merge", {"sha": head, "merge_method": "merge"}, method="PUT",
                             before_merge=confirm_owner if owner else confirm_legal)
    finally:
        if merge_started_at is not None:
            from orchestrator_gate import record_review_event
            record_review_event("merge_started", number, head, base, at=merge_started_at,
                   provenance="worker.protected_merge.started")
    if result.get("merged") is not True or not re.fullmatch(SHA, result.get("sha") or ""):
        raise RuntimeError("GitHub n’a pas confirmé la fusion demandée.")
    commit = api.request("git/commits/" + result["sha"])
    if [parent["sha"] for parent in commit["parents"]] != [base, head]:
        raise RuntimeError(f"Fusion #{number} enregistrée mais parents différents des commits examinés.")
    # Only legal contributions refresh assignments. The workflow publishes the
    # edition after every confirmed merge, including changes to its generator.
    if not owner and os.getenv("REVIEW_EVENTS_FILE"):
        from orchestrator_gate import record_review_event
        record_review_event("merged", number, head, base, provenance="worker.parents_verified",
               merge_sha=result["sha"], parents=[base, head])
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
    return any((item.get("user") or {}).get("login") == BOT
               and (item.get("body") or "").startswith("Actualisation de la contribution.")
               and item["body"].splitlines()[-1:] == [marker] for item in items)


def sync_notice(api, number, marker, message, *, retry=None, before_update=None):
    notices = [item for item in all_comments(api, number) if has_notice([item], marker)]
    metadata = "" if retry is None else "\n\n<!-- actualisation-reprise:" + json.dumps(
        valid_sync_record(retry), sort_keys=True, separators=(",", ":")) + " -->"
    body = f"Actualisation de la contribution. {message}{metadata}\n\n{marker}"
    if notices:
        if retry is None:
            return
        # Reuse the already-read bot comment from this PR; never accept a
        # caller-supplied comment ID. The API guard verifies it again before PATCH.
        item = notices[-1]
        if item["body"] != body:
            identifier = item.get("id")
            require(type(identifier) is int and identifier > 0, "Consigne de reprise sans identifiant vérifiable.")
            api.request(f"issues/comments/{identifier}", {"body": body}, method="PATCH",
                        notice_pr=number, before_notice=before_update)
    else:
        if before_update is not None:
            require(before_update(), "La PR ou sa décision a changé avant la consigne de reprise.")
        api.request(f"issues/{number}/comments", {"body": body})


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


def refresh_candidate(api, repository, branch, reviewer, root, number, expected_head, base, *, recheck_output=None,
                      retry_state=None, capability=""):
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

    comments = []

    def still_accepted():
        latest = live_pr(api, number, branch)
        if revision(latest) != revision(pr):
            return False
        refs = []
        authorization = {}
        status, reason = evaluate(api, root, latest, reviewer, for_merge=False, cross_refs=refs,
                                  authorization_snapshot=authorization)
        if status != "success":
            print(f"PR #{number} · actualisation suspendue · {reason}")
            return False
        latest = live_pr(api, number, branch)
        items = list(all_comments(api, number))
        comments[:] = items
        return (revision(latest) == revision(pr) and latest.get("mergeable") is True
                and latest["head"]["ref"] == pr["head"]["ref"]
                and latest.get("maintainer_can_modify") == pr.get("maintainer_can_modify")
                and (authorization_current(api, root, latest, reviewer, authorization, refs) if authorization else
                     verdict(items, reviewer, expected_head, base, refs) == "accepter")
                and api.request(f"issues/{lease_number(pr.get('body'))}")["state"] == "open"
                and base_tip(api, branch) == base)

    if not still_accepted():
        return False
    require(isinstance(capability, str) and re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", capability),
            "Version de capacité d’actualisation invalide.")
    state = {} if retry_state is None else retry_state
    now = int(time.time())
    prior = sync_retry_record(state, number, expected_head, comments)
    instruction = (f"Le contributeur peut aussi fusionner `{branch}` dans la même branche et pousser "
                   "sans forcer. La nouvelle tête sera revue.")
    if fork and pr.get("maintainer_can_modify") is not True:
        if prior is None or prior["reason"] != "consent" or prior["capability"] != capability:
            prior = dict(head=expected_head, attempts=0, attempted_at=now, retry_at=now,
                         reason="consent", consent=False, capability=capability)
        state["sync"][str(number)] = prior
        sync_notice(api, number, marker,
                    "Le fork n’autorise pas les modifications par les mainteneurs. " + instruction,
                    retry=prior, before_update=still_accepted)
        print(f"PR #{number} · actualisation attendue : autorisation du contributeur absente.")
        return False
    # A newly granted consent or an explicit maintainer capability generation
    # permits one new attempt. An unrelated main commit does not.
    recovered = prior is not None and (prior["consent"] is False or
                (prior["reason"] != "legacy" and capability and prior["capability"] != capability))
    if prior is not None and not recovered and prior["retry_at"] > now:
        print(f"PR #{number} · actualisation différée jusqu’au {retry_time(prior['retry_at'])} "
              f"({prior['reason']}).")
        return False
    attempts = min((0 if prior is None or recovered else prior["attempts"]) + 1, SYNC_MAX_ATTEMPTS)
    retry = dict(head=expected_head, attempts=attempts, attempted_at=now,
                 retry_at=now + SYNC_DELAY * 2 ** (attempts - 1), reason="attempt",
                 consent=not fork or pr.get("maintainer_can_modify") is True, capability=capability)
    state["sync"][str(number)] = retry
    try:
        api.request(f"pulls/{number}/update-branch", {"expected_head_sha": expected_head}, method="PUT",
                    fork_sync=fork, before_sync=still_accepted)
    except HTTPError as error:
        if error.code != 403:
            raise
        try:
            detail = error.read(4096).decode("utf-8", errors="replace")
        except (OSError, AttributeError):
            detail = ""
        lowered = detail.lower()
        headers = {key.lower(): value for key, value in (error.headers or {}).items()}
        if ("rate limit" in lowered or "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"):
            raise
        refusal = branch_update_refusal(detail)
        # A same-repo permission denial is not a fork-access cooldown. A missing
        # workflow scope is, on either kind of PR: defer this head and let the
        # queue continue. Never retry the write with the other token.
        if refusal is None or (refusal == "permission" and not fork):
            raise
        retry["reason"] = "permission"
        when = retry_time(retry["retry_at"])
        if refusal == "workflow":
            identity = "FORK_SYNC_TOKEN" if fork and getattr(api, "_fork_sync_token", "") else "GH_TOKEN"
            notice = ("GitHub refuse l’actualisation de la branche : le jeton n’a pas le périmètre "
                      f"workflow (HTTP 403, {identity}). Prochaine tentative au plus tôt le {when}. " + instruction)
            # Logged only after the notice write succeeds. A failed write raises
            # and is never reported as a durable deferral.
            sync_notice(api, number, marker, notice, retry=retry, before_update=still_accepted)
            print(f"PR #{number} · actualisation refusée (HTTP 403, périmètre workflow manquant, {identity}) ; "
                  f"reprise au plus tôt le {when}.")
        else:
            notice = ("GitHub refuse l’actualisation du fork à l’identité d’actualisation (HTTP 403). "
                      f"Prochaine tentative au plus tôt le {when}. " + instruction)
            sync_notice(api, number, marker, notice, retry=retry, before_update=still_accepted)
            print(f"PR #{number} · accès au fork refusé (HTTP 403) ; reprise au plus tôt le {when}.")
        return False

    if os.getenv("REVIEW_EVENTS_FILE"):
        from orchestrator_gate import record_review_event
        record_review_event("sync_requested", number, expected_head, base, provenance="worker.update_branch.acknowledged")
    try:
        head, verified = verified_refresh(api, number, branch, expected_head, base, before)
        if verified:
            if os.getenv("REVIEW_EVENTS_FILE"):
                record_review_event("synchronized", number, head, base, provenance="worker.parents_and_diff_verified",
                       previous_head=expected_head, contribution_blob=before[2])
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


def run_target(api, repository, branch, reviewer, root, number, head, base, *, publication_output=None,
               retry_state=None, capability=""):
    """Treat a dispatch as a routing hint. Only the current live pair can act."""
    number = pr_number(number)
    require(re.fullmatch(SHA, head) and re.fullmatch(SHA, base), "Révisions de fusion invalides.")
    # A known blocked head cannot become up to date without changing that head.
    # Deferring it is not an authorization decision and avoids repeating the
    # full legal/API work during the retry interval, even when main advances.
    if sync_deferred(api, repository, branch, retry_state, number, head, capability):
        return None
    try:
        try:
            try:
                sha = merge_candidate(api, repository, branch, reviewer, root, number, expected=(head, base),
                                      publication_output=publication_output)
            except CompletingGate as error:
                # A duplicate exact gate can replace a completed status while its final job
                # still runs. Wait once, then restart every live/proof/protection check with
                # the same client and quota/retry budgets. This exception is pre-write only.
                print(f"PR #{number} · {error} Une seule reprise complète après {GATE_COMPLETION_DELAY} s.")
                time.sleep(GATE_COMPLETION_DELAY)
                sha = merge_candidate(api, repository, branch, reviewer, root, number, expected=(head, base),
                                      publication_output=publication_output)
        except StaleBranch as error:
            print(f"PR #{number} · {error}")
            # evaluate confirms a current acceptance before reporting stale ancestry.
            if refresh_candidate(api, repository, branch, reviewer, root, number, head, base,
                                 recheck_output=publication_output, retry_state=retry_state, capability=capability):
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


def load_merge_checkpoint(checkpoint):
    """Read fork-sync hints. A corrupt file fails before any GitHub call."""
    checkpoint = Path(checkpoint)
    previous = checkpoint.read_text(encoding="utf-8") if checkpoint.exists() else "{}"
    try:
        state = json.loads(previous)
    except (ValueError, TypeError) as error:
        raise Invalid("Checkpoint de reprise illisible ; aucun appel GitHub effectué.") from error
    if state == {}:
        state = {"version": 1, "retry_at": 0, "sync": {}}
    require(isinstance(state, dict) and set(state) == {"version", "retry_at", "sync"}
            and type(state["version"]) is int and state["version"] == 1
            and type(state["retry_at"]) is int and 0 <= state["retry_at"] <= 9999999999
            and isinstance(state["sync"], dict) and len(state["sync"]) <= SYNC_RECORD_LIMIT,
            "Checkpoint de reprise invalide ; aucun appel GitHub effectué.")
    for number, record in state["sync"].items():
        require(re.fullmatch(r"[1-9][0-9]*", number), "Numéro de PR invalide dans le checkpoint de reprise.")
        valid_sync_record(record)
    return state, previous


def save_merge_checkpoint(checkpoint, state, previous, output, now):
    recent = [(number, row) for number, row in state["sync"].items()
              if row["retry_at"] > now or row["attempted_at"] >= now - SYNC_RETENTION]
    state["sync"] = dict(sorted(recent, key=lambda item: item[1]["attempted_at"], reverse=True)[:SYNC_RECORD_LIMIT])
    updated = json.dumps(state, sort_keys=True, separators=(",", ":"))
    if updated == previous:
        return False
    checkpoint = Path(checkpoint)
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    temporary = checkpoint.with_suffix(".tmp")
    temporary.write_text(updated, encoding="utf-8")
    temporary.replace(checkpoint)
    if output is not None:
        with open(output, "a", encoding="utf-8") as handle:
            print("checkpoint=changed", file=handle)
    return True


def checkpointed_target(api, repository, branch, reviewer, root, target, checkpoint, *, publication_output=None,
                        capability=""):
    """Persist scheduling hints; none of them authorize a branch update or merge."""
    state, previous = load_merge_checkpoint(checkpoint)
    now = int(time.time())
    if state["retry_at"] > now:
        print(f"Fusion différée jusqu’au {retry_time(state['retry_at'])} ; aucun appel GitHub effectué.")
        return None
    try:
        # Admit the one-target operation above the documented critical floor.
        # Do not latch that soft floor after an acknowledged merge: its parent
        # confirmation and publication output must still complete. Actual
        # provider throttles remain enforced by GitHub._send throughout.
        prior_reserve = api.reserve
        api.reserve = TARGET_REST_FLOOR
        try:
            api.quota_preflight()
            if api._reserve_stop:
                raise api._reserve_stop
        finally:
            api.reserve = prior_reserve
        merged = run_target(api, repository, branch, reviewer, root, target["pr"], target["head"], target["base"],
                            publication_output=publication_output, retry_state=state, capability=capability)
        if merged is not None:
            state["sync"].pop(str(merged), None)
            # An already confirmed merge must still reach publication if only
            # checkpoint persistence subsequently fails.
            if publication_output is not None:
                with open(publication_output, "a", encoding="utf-8") as output:
                    print(f"merged_pr={merged}", file=output)
        return merged
    except GitHubRateLimit as error:
        state["retry_at"] = max(state["retry_at"], error.retry_at)
        raise
    finally:
        save_merge_checkpoint(checkpoint, state, previous, publication_output, now)


PAIR_MARKER = "<!-- integration-prevue:"
QUEUE_PAGE_LIMIT = 4
QUEUE_DRY_LIMIT = 3
QUEUE_DRY_PAUSE = 15 * 60
QUEUE_SCAN_LIMIT = 6
QUEUE_SCAN_PAUSE = 10 * 60
QUEUE_SETTLE_LIMIT = 8
UPDATE_BRANCH_STATUS = "Actualiser la branche de la PR depuis main."
QUEUE_KEYS = {"version", "cursor", "resume_at", "dry_runs", "last_mutation_at", "scan_runs", "pending", "skips"}
GATE_ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
GATE_RETRY = {"cancelled", "failure", "timed_out", "startup_failure"}
QUEUE_QUERY = """query($owner:String!,$name:String!,$branch:String!,$after:String){
  repository(owner:$owner,name:$name){
    pullRequests(states:OPEN,baseRefName:$branch,first:10,after:$after,orderBy:{field:UPDATED_AT,direction:ASC}){
      pageInfo{hasNextPage endCursor}
      edges{cursor node{
        number isDraft headRefOid changedFiles
        files(first:2){nodes{path}}
        comments(last:20){pageInfo{hasPreviousPage} nodes{author{login} body createdAt updatedAt}}
        commits(last:1){nodes{commit{oid status{context(name:"orchestrateur/revue"){state description createdAt creator{login __typename}}}}}}
      }}
    }
    defaultBranchRef{target{oid}}
  }
}"""


def load_queue_state(path):
    path = Path(path)
    if not path.exists():
        return {"version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0, "last_mutation_at": 0,
                "scan_runs": 0, "pending": None, "skips": {}}, ""
    raw = path.read_text(encoding="utf-8")
    try:
        state = json.loads(raw)
    except (ValueError, TypeError):
        print("Curseur de file illisible ; reprise depuis le début, sans appel de fusion.")
        state = None
    if not isinstance(state, dict) or set(state) != QUEUE_KEYS or state.get("version") != 1:
        state = {"version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0, "last_mutation_at": 0,
                 "scan_runs": 0, "pending": None, "skips": {}}
        raw = ""
    if state["cursor"] is not None and (not isinstance(state["cursor"], str) or not state["cursor"] or len(state["cursor"]) > 512):
        state["cursor"] = None
    for name in ("resume_at", "dry_runs", "last_mutation_at", "scan_runs"):
        if type(state[name]) is not int or state[name] < 0:
            state[name] = 0
    pending = state["pending"]
    if pending is not None and not (isinstance(pending, dict) and type(pending.get("pr")) is int and pending["pr"] > 0
                                    and re.fullmatch(SHA, pending.get("head") or "") and re.fullmatch(SHA, pending.get("base") or "")
                                    and type(pending.get("attempts")) is int and 0 <= pending["attempts"] <= 2):
        state["pending"] = None
    skips = state["skips"] if isinstance(state["skips"], dict) else {}
    state["skips"] = {number: row for number, row in skips.items()
                      if re.fullmatch(r"[1-9][0-9]*", number) and isinstance(row, dict)
                      and re.fullmatch(SHA, row.get("head") or "") and type(row.get("until")) is int}
    return state, raw


def save_queue_state(path, state, previous, output):
    updated = json.dumps(state, sort_keys=True, separators=(",", ":"))
    if updated == previous:
        return False
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(updated, encoding="utf-8")
    temporary.replace(path)
    if output is not None:
        with open(output, "a", encoding="utf-8") as handle:
            print("cursor=changed", file=handle)
    return True


def write_queue_result(output, result):
    if output is None:
        return
    with open(output, "a", encoding="utf-8") as handle:
        print(f"continue={'true' if result.get('continue') else 'false'}", file=handle)
        gate = result.get("gate")
        if gate:
            print(f"gate_pr={gate[0]}\ngate_head={gate[1]}\ngate_base={gate[2]}", file=handle)
        merged = result.get("merged")
        if merged:
            print(f"merged_pr={merged[0]}\nmerged_head={merged[1]}\nmerged_base={merged[2]}", file=handle)


def gate_green(api, head, base):
    rows = api.request(f"commits/{head}/statuses?per_page=100")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if row.get("context") != CHECK:
            continue
        actor = row.get("creator") or {}
        return (row.get("state") == "success" and (row.get("target_url") or "").endswith("#base-" + base)
                and str(row.get("description") or "").startswith("Dossier conforme.")
                and (actor.get("type"), actor.get("login")) == ("Bot", "github-actions[bot]"))
    return False


def gate_activity(api, branch, number, head, base):
    payload = api.request("actions/workflows/review.yml/runs?per_page=30")
    title = f"revue #{number} {head} {base}"
    runs = [run for run in (payload or {}).get("workflow_runs") or []
            if run.get("display_title") == title and run.get("head_sha") == base and run.get("head_branch") == branch
            and run.get("path") == ".github/workflows/review.yml"]
    if any(run.get("status") in GATE_ACTIVE for run in runs):
        return "active"
    if any(run.get("status") == "completed" and run.get("conclusion") == "success" for run in runs):
        return "success"
    if any(run.get("status") == "completed" and run.get("conclusion") in GATE_RETRY for run in runs):
        return "failed"
    return "none"


def wants_gate(activity, attempts):
    if activity in ("active", "success"):
        return False
    if activity == "failed":
        return attempts < 2
    return attempts < 1


def queue_page(api, repository, branch, after):
    owner, name = repository.split("/")
    response = api.graphql(QUEUE_QUERY, {"owner": owner, "name": name, "branch": branch, "after": after})
    require(isinstance(response, dict) and not response.get("errors"), "Lecture de la file impossible.")
    repository = response["data"]["repository"]
    connection = repository["pullRequests"]
    page, edges = connection["pageInfo"], connection["edges"]
    require(isinstance(edges, list) and len(edges) <= 10 and type(page.get("hasNextPage")) is bool,
            "Page de file invalide.")
    tip = ((repository.get("defaultBranchRef") or {}).get("target") or {}).get("oid")
    if not isinstance(tip, str) or not re.fullmatch(SHA, tip):
        tip = None
    return edges, page, tip


def commit_gate(node):
    """The trusted status already returned with the page, or None when it is absent."""
    commits = node.get("commits") or {}
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
        return None
    commit = nodes[0].get("commit") or {}
    if not isinstance(commit, dict) or commit.get("oid") != node.get("headRefOid"):
        return None
    status = commit.get("status") or {}
    gate = status.get("context") if isinstance(status, dict) else None
    if not isinstance(gate, dict) or login(gate.get("creator")) != BOT:
        return None
    return gate


def defer_pending_review(node):
    """A published semantic wait is not a transferable acceptance.

    The exact gate text is the one review.yml writes. Any other pending state
    still goes through evaluate, which remains the only merge authority.
    """
    gate = commit_gate(node)
    return bool(gate and gate.get("state") == "PENDING"
                and (gate.get("description") or "") in (FIRST_REVIEW, CORRECTED_REVIEW))


def newer_same_head_acceptance(node, reviewer):
    """True when an accepter for this head is newer than the pending status.

    Dates come from the page already loaded. A missing date does not guess,
    and does not fetch the rest of the conversation.
    """
    gate = commit_gate(node)
    published = github_time((gate or {}).get("createdAt"))
    head = node.get("headRefOid") or ""
    if published is None or not re.fullmatch(SHA, head):
        return False
    for item in ((node.get("comments") or {}).get("nodes")) or []:
        if ((item.get("author") or {}).get("login") or "").casefold() != reviewer.casefold():
            continue
        body = (item.get("body") or "").strip()
        line = body.splitlines()[0] if body else ""
        match = DECISION.fullmatch(line)
        if not match or match[1] != "accepter" or match[2] != head:
            continue
        stamps = [stamp for stamp in (github_time(item.get("createdAt")), github_time(item.get("updatedAt")))
                  if stamp is not None]
        if stamps and max(stamps) > published:
            return True
    return False


def exact_reverify(api, branch, number, head, base, attempts):
    """Hand one stale pending status back to review.yml. Do not evaluate or merge.

    At most two dispatches for the same pair. An in-progress exact run is waited
    on. A finished run that left the pending status in place is set aside so the
    file can read the next PR, without a second legal pass here.
    """
    if not re.fullmatch(SHA, head) or not re.fullmatch(SHA, base) or type(number) is not int or number <= 0:
        return {"action": "gone"}
    activity = gate_activity(api, branch, number, head, base)
    pending = {"pr": number, "head": head, "base": base, "attempts": attempts, "reverify": True}
    if activity == "active":
        print(f"PR #{number} · recontrôle exact déjà en cours pour {head} sur {base}.", flush=True)
        return {"action": "wait", "pending": pending}
    if activity == "success":
        if gate_green(api, head, base):
            print(f"PR #{number} · contrôle exact déjà vert pour {head} sur {base}.", flush=True)
            return {"action": "gone"}
        print(f"PR #{number} · contrôle exact terminé sans nouveau statut pour {head}.", flush=True)
        return {"action": "hold", "head": head, "hours": 6}
    if attempts < 2:
        pending["attempts"] = attempts + 1
        print(f"PR #{number} · acceptation plus récente que le statut pending ; "
              f"contrôle exact {head} sur {base} ({activity}, tentative {pending['attempts']}).", flush=True)
        return {"action": "gate", "pending": pending, "gate": (number, head, base)}
    print(f"PR #{number} · recontrôle exact épuisé ({activity}) ; poursuite de la file.", flush=True)
    return {"action": "hold", "head": head, "hours": 6}


def favorable_gate(node):
    """Prefer a head whose current trusted status can already be acted on.

    This only orders the passage. evaluate and the protected merge still decide.
    """
    gate = commit_gate(node)
    if not gate:
        return False
    description = gate.get("description") or ""
    if gate.get("state") == "SUCCESS" and description.startswith("Dossier conforme."):
        return True
    return gate.get("state") == "FAILURE" and description == UPDATE_BRANCH_STATUS


def page_kind(node, reviewer, skips, now):
    number, head = node.get("number"), node.get("headRefOid") or ""
    if node.get("isDraft") is True or type(number) is not int or number <= 0 or not re.fullmatch(SHA, head):
        return "ignore"
    remembered = skips.get(str(number))
    if remembered and remembered.get("head") == head and remembered.get("until", 0) > now:
        return "ignore"
    files = ((node.get("files") or {}).get("nodes")) or []
    if node.get("changedFiles") != 1 or len(files) != 1 or not PATH.fullmatch(files[0].get("path") or ""):
        return "ignore"
    comments = ((node.get("comments") or {}).get("nodes")) or []
    if any(PAIR_MARKER in (item.get("body") or "") for item in comments):
        return "skip"
    verdict = None
    for item in comments:
        if ((item.get("author") or {}).get("login") or "").casefold() != reviewer.casefold():
            continue
        body = (item.get("body") or "").strip()
        line = body.splitlines()[0] if body else ""
        if line.startswith("/orchestrateur"):
            verdict = "accepter" if line.startswith("/orchestrateur accepter ") else "other"
    if verdict == "other":
        return "skip"
    if verdict != "accepter" and not ((node.get("comments") or {}).get("pageInfo") or {}).get("hasPreviousPage"):
        return "ignore"
    return "candidate"


def settle_pair(api, repository, branch, reviewer, root, number, capability, sync_state, attempts,
                *, recent_dispatch=None):
    """One accepted PR: sync, ask for the exact gate, or merge. Never posts a verdict."""
    try:
        pr = live_pr(api, number, branch)
    except HTTPError as error:
        # A pinned PR can disappear between the page and this read. Never
        # swallow an unavailable main ref, shared throttle or later write.
        headers = {k.lower(): v for k, v in (error.headers or {}).items()}
        if api._reserve_stop is not None:
            raise api._reserve_stop from error
        if (error.code != 404 or error.url != f"https://api.github.com/repos/{repository}/pulls/{number}"
                or "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"):
            raise
        error.close()
        print(f"PR #{number} · lecture indisponible (404), reprise à son retour dans la file.")
        return {"action": "gone"}
    if pr["state"] != "open" or pr["draft"] or pr.get("changed_files") != 1 or pr["base"]["ref"] != branch:
        return {"action": "gone"}
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    comments = [item for item in all_comments(api, number) if item.get("user")]
    if any(PAIR_MARKER in (item.get("body") or "") for item in comments):
        return {"action": "hold", "head": head, "hours": 6}
    from verdict_proof import selected_verdict
    selected = selected_verdict(comments, reviewer)
    if not selected or selected[3] != "accepter":
        return {"action": "hold", "head": head, "hours": 6}
    if sync_deferred(api, repository, branch, sync_state, number, head, capability):
        return {"action": "hold", "head": head, "until": sync_state["sync"][str(number)]["retry_at"]}
    try:
        status, _reason = evaluate(api, root, pr, reviewer, for_merge=False)
    except Invalid as error:
        print(f"PR #{number} · dossier non repris · {error}")
        return {"action": "hold", "head": head, "hours": 6}
    if status != "success":
        print(f"PR #{number} · acceptation non transférable ({status}).")
        return {"action": "hold", "head": head, "hours": 6}
    try:
        merged = run_target(api, repository, branch, reviewer, root, number, head, base,
                            retry_state=sync_state, capability=capability)
    except (HTTPError, URLError) as error:
        print(f"PR #{number} · fusion interrompue · {getattr(error, 'code', type(error).__name__)}")
        # A failed response need not mean the protected write failed.
        return {"action": "postpone", "head": head, "hours": 1}
    if merged:
        print(f"PR #{number} intégrée par la file.")
        return {"action": "merged", "merged": (number, head, base)}
    # A workflow-scope or permission refusal records its own deadline. Do not
    # camp on that head or ask for a gate; the passage can read the next PR.
    if sync_deferred(api, repository, branch, sync_state, number, head, capability):
        return {"action": "hold", "head": head, "until": sync_state["sync"][str(number)]["retry_at"]}
    current = live_pr(api, number, branch)
    new_head, new_base = current["head"]["sha"], current["base"]["sha"]
    if current["state"] != "open" or current["draft"] or current["base"]["ref"] != branch:
        return {"action": "gone"}
    if new_head != head:
        parents = [item.get("sha") for item in (api.request(f"git/commits/{new_head}").get("parents") or [])]
        proven = sorted(parents) == sorted([head, new_base]) and len(parents) == 2 and base_tip(api, branch) == new_base
        pending = {"pr": number, "head": new_head, "base": new_base, "attempts": 1 if proven else attempts}
        if not proven:
            print(f"PR #{number} · synchronisation non prouvée ; pas de recontrôle.")
            return {"action": "wait", "pending": pending}
        print(f"PR #{number} · tête {new_head} synchronisée, contrôle exact à demander.")
        return {"action": "gate", "pending": pending, "gate": (number, new_head, new_base)}
    if gate_green(api, new_head, new_base):
        if attempts >= 2:
            print(f"PR #{number} · contrôle vert mais fusion différée ; pause d’une heure.")
            return {"action": "hold", "head": new_head, "hours": 1}
        return {"action": "wait", "pending": {"pr": number, "head": new_head, "base": new_base, "attempts": attempts + 1}}
    activity = gate_activity(api, branch, number, new_head, new_base)
    pending = {"pr": number, "head": new_head, "base": new_base, "attempts": attempts}
    if wants_gate(activity, attempts):
        pending["attempts"] = attempts + 1
        print(f"PR #{number} · contrôle {new_head} sur {new_base} à relancer ({activity}, tentative {pending['attempts']}).")
        return {"action": "gate", "pending": pending, "gate": (number, new_head, new_base)}
    if activity == "active" or (activity == "none" and recent_dispatch == (new_head, new_base)):
        print(f"PR #{number} · contrôle en cours ou tout juste demandé ; la file attend.")
        return {"action": "wait", "pending": pending}
    # A missing run, terminal failure or successful workflow without a
    # favorable status cannot occupy the sole pending slot indefinitely.
    # The protected worker may have attempted a write. End this passage
    # before trying another PR, without changing the verdict or grant.
    delay = 3600 if activity == "failed" else 300
    print(f"PR #{number} · contrôle {activity} sans statut favorable, reprise au plus tôt dans {delay} s.")
    return {"action": "postpone", "head": new_head, "until": int(time.time()) + delay}


def remember_skip(state, number, head, until):
    state["skips"][str(number)] = {"head": head, "until": int(until)}
    if len(state["skips"]) > 200:
        oldest = sorted(state["skips"], key=lambda key: state["skips"][key]["until"])
        for key in oldest[:len(state["skips"]) - 200]:
            del state["skips"][key]


def apply_queue_result(state, result, now):
    """Record one PR. True means this passage found work to finish before reading further."""
    action = result["action"]
    state["pending"] = result.get("pending")
    if action in ("gate", "merged"):
        state["dry_runs"] = 0
        state["scan_runs"] = 0
        state["last_mutation_at"] = now
        state["resume_at"] = 0
        return True
    if action == "wait":
        state["dry_runs"] = 0
        state["scan_runs"] = 0
        return True
    if action == "gone":
        state["pending"] = None
        return False
    if action in ("hold", "postpone"):
        state["pending"] = None
        if result.get("head") and result.get("number"):
            remember_skip(state, result["number"], result["head"], result.get("until") or now + result.get("hours", 1) * 3600)
        return action == "postpone"
    return False


def run_queue(api, repository, branch, reviewer, root, cursor_path, sync_path, *, event_name, capability="", output=None):
    """Advance one accepted contribution. Scheduling state never authorizes a merge."""
    state, previous = load_queue_state(cursor_path)
    now = int(time.time())
    result = {"continue": False}
    if state["resume_at"] > now or (event_name == "schedule" and now - state["last_mutation_at"] < 90):
        print("File de fusion déjà en cours ou en pause ; aucun appel GitHub.")
        write_queue_result(output, result)
        return result
    if state["dry_runs"] >= QUEUE_DRY_LIMIT:
        state["dry_runs"] = 0
    sync_state = sync_previous = None
    try:
        sync_state, sync_previous = load_merge_checkpoint(sync_path)
        api.reserve = 150
        api.quota_preflight()
        acted = False
        if state["pending"]:
            pending = state["pending"]
            if pending.get("reverify") is True:
                outcome = exact_reverify(api, branch, pending["pr"], pending["head"], pending["base"],
                                         pending["attempts"])
            else:
                # GitHub's run listing may lag the dispatch. Waiting does
                # not update last_mutation_at, so the grace period expires.
                recent = ((pending["head"], pending["base"])
                          if 0 <= now - state["last_mutation_at"] < 90 else None)
                outcome = settle_pair(api, repository, branch, reviewer, root, pending["pr"], capability,
                                      sync_state, pending["attempts"], recent_dispatch=recent)
            outcome.setdefault("number", state["pending"]["pr"])
            acted = apply_queue_result(state, outcome, now)
            if acted:
                result["continue"] = True
                result["gate"] = outcome.get("gate")
                result["merged"] = outcome.get("merged")
            else:
                print(f"PR #{outcome['number']} non actionnable ; la file poursuit sans s’y arrêter.")
        if not acted:
            incoming = state["cursor"]
            cursor, pages, wrapped = incoming, 0, False
            steps, candidates, reverifies, settled, deferred = [], [], [], 0, 0
            branch_tip = None
            while pages < QUEUE_PAGE_LIMIT and not api._reserve_stop:
                edges, page, tip = queue_page(api, repository, branch, cursor)
                pages += 1
                if tip:
                    branch_tip = tip
                if not edges:
                    wrapped = not page["hasNextPage"]
                    cursor = None if wrapped else page.get("endCursor")
                    if isinstance(cursor, str) and cursor:
                        steps.append(("done", cursor))
                    break
                for edge in edges:
                    cursor = edge.get("cursor") or cursor
                    node = edge.get("node") or {}
                    kind = page_kind(node, reviewer, state["skips"], now)
                    if kind == "skip":
                        remember_skip(state, node["number"], node["headRefOid"], now + 6 * 3600)
                        steps.append(("done", cursor))
                        deferred += 1
                        continue
                    if kind == "candidate" and defer_pending_review(node):
                        if newer_same_head_acceptance(node, reviewer):
                            # The page already carries the comment and status dates.
                            # Do not spend a legal evaluation, and do not hide the PR.
                            steps.append(("reverify", len(reverifies), cursor))
                            reverifies.append(node)
                            continue
                        remember_skip(state, node["number"], node["headRefOid"], now + 6 * 3600)
                        steps.append(("done", cursor))
                        deferred += 1
                        print(f"PR #{node['number']} · acceptation non transférable "
                              "(revue sémantique encore en attente) ; poursuite de la file.")
                        continue
                    if kind == "candidate":
                        steps.append(("candidate", len(candidates), cursor))
                        candidates.append(node)
                        continue
                    steps.append(("done", cursor))
                else:
                    if not page["hasNextPage"] or not isinstance(page.get("endCursor"), str):
                        wrapped, cursor = True, None
                        break
                    cursor = page["endCursor"]
                    continue
            handled, handled_reverify = set(), set()
            ordered = sorted(range(len(candidates)), key=lambda index: (0 if favorable_gate(candidates[index]) else 1, index))
            favorable = [index for index in ordered if favorable_gate(candidates[index])]
            ordinary = [index for index in ordered if index not in favorable]

            def settle(indexes):
                nonlocal acted, settled
                for index in indexes:
                    if acted or settled >= QUEUE_SETTLE_LIMIT or api._reserve_stop:
                        break
                    node = candidates[index]
                    settled += 1
                    outcome = settle_pair(api, repository, branch, reviewer, root, node["number"], capability,
                                          sync_state, 0)
                    outcome.setdefault("number", node["number"])
                    handled.add(index)
                    if apply_queue_result(state, outcome, now):
                        acted = True
                        result["continue"] = True
                        result["gate"] = outcome.get("gate")
                        result["merged"] = outcome.get("merged")
                        print(f"PR #{node['number']} retenue pour ce passage.")
                    else:
                        print(f"PR #{node['number']} non actionnable ; la file poursuit sans s’y arrêter.")

            settle(favorable)
            if not acted and reverifies and not api._reserve_stop:
                node = reverifies[0]
                base = branch_tip or base_tip(api, branch)
                outcome = exact_reverify(api, branch, node["number"], node.get("headRefOid") or "", base, 0)
                outcome.setdefault("number", node["number"])
                handled_reverify.add(0)
                if apply_queue_result(state, outcome, now):
                    acted = True
                    result["continue"] = True
                    result["gate"] = outcome.get("gate")
                    result["merged"] = outcome.get("merged")
                    print(f"PR #{node['number']} retenue pour recontrôle exact.")
                else:
                    print(f"PR #{node['number']} non actionnable ; la file poursuit sans s’y arrêter.")
            if not acted:
                settle(ordinary)
            resume, unhandled = incoming, False
            for kind, *rest in steps:
                if kind == "done":
                    resume = rest[0]
                    continue
                index, edge_cursor = rest
                seen = handled_reverify if kind == "reverify" else handled
                if index in seen:
                    resume = edge_cursor
                    continue
                unhandled = True
                break
            else:
                if wrapped:
                    resume = None
            state["cursor"] = resume if isinstance(resume, str) and resume else None
            if acted:
                # One merge, sync or exact gate is enough for this passage. Chain the next.
                result["continue"] = True
            elif unhandled or ((deferred or candidates) and not wrapped):
                # Non-transferable PRs do not spend the dry-run pause. Keep reading.
                state["scan_runs"] = 0
                result["continue"] = True
            elif not wrapped:
                state["scan_runs"] += 1
                if state["scan_runs"] < QUEUE_SCAN_LIMIT:
                    result["continue"] = True
                else:
                    state["resume_at"] = now + QUEUE_SCAN_PAUSE
                    state["scan_runs"] = 0
                print("Aucun dossier accepté dans cette page.")
            elif deferred or candidates:
                state["scan_runs"] = 0
                state["resume_at"] = now + QUEUE_DRY_PAUSE
                result["continue"] = False
                print("File parcourue sans fusion ni contrôle à demander ; pause courte.")
            else:
                state["scan_runs"] = 0
                print("Fin de la file ouverte.")
            if api._reserve_stop is not None:
                state["resume_at"] = max(state["resume_at"], int(api._reserve_stop.retry_at))
            if state["resume_at"] > now:
                result["continue"] = False
    except GitHubRateLimit as error:
        print(str(error))
        state["resume_at"] = max(state["resume_at"], int(error.retry_at))
        result = {"continue": False}
    finally:
        if sync_state is not None:
            save_merge_checkpoint(sync_path, sync_state, sync_previous, output, now)
        save_queue_state(cursor_path, state, previous, output)
        write_queue_result(output, result)
    return result


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    default = os.environ["DEFAULT_BRANCH"]
    account = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    # Keep the optional secret out of child-process environments. Its isolated
    # client never replaces GH_TOKEN or the primary client's authorization.
    api = ProtectedMergeAPI(repo, os.environ["GH_TOKEN"], default,
                            fork_sync_token=os.environ.pop("FORK_SYNC_TOKEN", ""))
    api.usage.report_at_exit()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    event_name = os.environ["GITHUB_EVENT_NAME"]
    require(os.environ["GITHUB_REF"] == f"refs/heads/{default}", "Déclencheur de fusion invalide.")
    mode = (event.get("inputs") or {}).get("mode") or ""
    if event_name == "schedule" or mode == "queue":
        require(event_name in ("schedule", "workflow_dispatch"), "Déclencheur de file invalide.")
        run_queue(api, repo, default, account, Path.cwd(), os.environ["QUEUE_CHECKPOINT"], os.environ["MERGE_CHECKPOINT"],
                  event_name=event_name, capability=os.environ.get("FORK_SYNC_CAPABILITY_VERSION", ""),
                  output=os.environ.get("GITHUB_OUTPUT"))
    else:
        require(event_name == "workflow_dispatch", "Déclencheur de fusion invalide.")
        target = event["inputs"]
        checkpointed_target(api, repo, default, account, Path.cwd(), target, os.environ["MERGE_CHECKPOINT"],
                            publication_output=os.environ["GITHUB_OUTPUT"],
                            capability=os.environ.get("FORK_SYNC_CAPABILITY_VERSION", ""))
