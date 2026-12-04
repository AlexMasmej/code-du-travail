"""Trusted PR gate: read contributions as blobs, bind Codex's verdict to both commits."""
import base64
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen

from dispatch import digest
from validate_contribution import Invalid, PATH, load_json, read, require, validate


SHA = r"[a-f0-9]{40}"
DECISION = re.compile(rf"/orchestrateur (accepter|corriger|hors-mandat) ({SHA}) ({SHA})")
CHECK = "orchestrateur/revue"
MAX_BYTES = 512 * 1024
WEBSITE_STATUS = "Maintenance du site. Revue juridique sans objet."
WEBSITE_PATH = re.compile(
    r"dist/(?:index\.html|app\.js|style\.css|favicon\.ico|suivi/(?:index\.html|suivi\.(?:js|css))|"
    r"assets/[\w-]+(?:\.[\w-]+)*\.(?:css|js|svg|png|webp|jpg|jpeg|ico|mp4))"
)


class GitHub:
    def __init__(self, repo, token):
        self.url = f"https://api.github.com/repos/{repo}/"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-du-travail-orchestrateur"}

    def request(self, endpoint, payload=None, *, method=None):
        body = json.dumps(payload).encode() if payload is not None else None
        req = Request(self.url + endpoint, headers=self.headers, data=body, method=method)
        with urlopen(req, timeout=30) as response:
            return json.load(response)

    def status(self, sha, base, state, message):
        run_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        self.request(f"statuses/{sha}", {"state": state, "context": CHECK, "description": message[:140],
                                         "target_url": f"{run_url}#base-{base}"})

    def blob(self, sha):
        require(re.fullmatch(SHA, sha), "Blob Git invalide.")
        return decode(self.request(f"git/blobs/{sha}"))


def decode(obj):
    require(obj["encoding"] == "base64", "Encodage Git inattendu.")
    return base64.b64decode(obj["content"]).decode("utf-8")


def owner_website_change(api, repository, author, head_repo, head, base, changed_files):
    if (author.casefold() != repository.split("/")[0].casefold()
            or head_repo.casefold() != repository.casefold() or not changed_files):
        return False
    # GitHub's comparison binds both revisions and returns at most 300 changed paths.
    # An incomplete or ambiguous diff must go through the normal gate.
    files = api.request(f"compare/{base}...{head}?per_page=1")["files"]
    if not files or len(files) != changed_files or len(files) >= 300:
        return False
    for change in files:
        if change["status"] not in ("added", "modified", "removed", "renamed"):
            return False
        if not WEBSITE_PATH.fullmatch(change["filename"]):
            return False
        if change["status"] == "renamed" and not WEBSITE_PATH.fullmatch(change.get("previous_filename", "")):
            return False
    return True


def candidate_file(api, pr):
    require(pr["changed_files"] == 1, "La PR doit modifier exactement une fiche de mission.")
    files = api.request(f"pulls/{pr['number']}/files?per_page=2")
    require(len(files) == 1, "Liste de fichiers incohérente.")
    file = files[0]
    path = file["filename"]
    require(file["status"] in ("added", "modified") and PATH.fullmatch(path),
            "Seuls l'ajout ou la modification d'une fiche de mission sont admis.")
    tree_sha = api.request(f"git/commits/{pr['head']['sha']}")["tree"]["sha"]
    # Walk only the three path components. Truncation is never interpreted as evidence.
    parts = path.split("/")
    for i, part in enumerate(parts):
        tree = api.request(f"git/trees/{tree_sha}")
        require(not tree["truncated"], "Arbre Git tronqué.")
        entries = [entry for entry in tree["tree"] if entry["path"] == part]
        require(len(entries) == 1, "Fiche absente de l'arbre proposé.")
        entry = entries[0]
        if i < len(parts) - 1:
            require(entry["type"] == "tree", "Conteneur Git inattendu.")
            tree_sha = entry["sha"]
    require(entry["mode"] == "100644" and entry["type"] == "blob" and entry["sha"] == file["sha"],
            "La contribution doit être un fichier texte ordinaire.")
    require(0 < entry["size"] <= MAX_BYTES, "Fiche vide ou supérieure à 512 Kio.")
    return path, load_json(api.blob(entry["sha"]))


def lease_number(body):
    # GitHub's own closing keyword closes the assignment when the PR actually lands.
    issues = re.findall(r"(?im)^Closes #([1-9][0-9]*)[ \t]*\r?$", body or "")
    require(len(issues) == 1, "Ajouter une seule ligne « Closes #123 » avec le numéro d'attribution.")
    return issues[0]


def check_assignment(ledger, pr, data, now):
    number = lease_number(pr.get("body"))
    item = ledger["assignments"].get(number)
    require(item and item["owner"].casefold() == pr["user"]["login"].casefold(),
            "Attribution absente ou réservée à un autre compte.")
    require((item["unit"], item["mission"]) == (data["unit"], data["mission"]),
            "Cette attribution correspond à une autre mission ou à un autre lot.")
    opened = datetime.fromisoformat(pr["created_at"].replace("Z", "+00:00"))
    earliest = datetime.fromisoformat(item["assigned_at"].replace("Z", "+00:00"))
    latest = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
    require(earliest <= opened <= latest and opened <= now, "La PR doit être ouverte pendant l’attribution.")
    if item["status"] == "review":
        require(item["pr"] == pr["number"], "Une autre PR occupe cette attribution.")
    else:
        require(item["status"] == "active" and item.get("pr") in (None, pr["number"]),
                "Cette attribution a pris fin.")
    return number


def check_basis(item, data, root):
    unit = item["unit"]
    basis = item["basis"]
    if item["mission"] == "cross-check":
        # validate() has reconstructed this immutable, source-addressed packet from main.
        require(basis == "cross-" + unit, "Le dossier inter-lots ne correspond pas à la réservation.")
        return
    draft_path = root / "contributions/simplify" / f"{unit}.json"
    audit_path = root / "contributions/red-team" / f"{unit}.json"
    previous = read(audit_path)["findings"] if audit_path.exists() else []
    if item["mission"] == "red-team":
        target = "source"
        if basis.startswith("draft-"):
            require(draft_path.is_file() and basis == "draft-" + digest(read(draft_path)["sections"]),
                    "La réécriture auditée a changé. Fermer la demande et reprendre un lot.")
            target = "draft"
        else:
            require(basis == "source", "Tour de red team inconnu.")
        require(all(f["target"] == target for f in data["findings"][len(previous):]),
                "Les nouveaux constats doivent viser la version attribuée.")
    elif basis == "initial":
        require(not draft_path.exists(), "Une première réécriture existe déjà. Reprendre un lot.")
    else:
        require(draft_path.is_file(), "La réécriture de référence est introuvable.")
        draft = read(draft_path)
        addressed = set(draft.get("addresses", []))
        new_repairs = set(data.get("addresses", [])) - addressed
        if basis.startswith("shorten-"):
            require(basis == "shorten-" + digest(draft["sections"]), "La réécriture à raccourcir a changé.")
            require(not new_repairs, "Le tour de compression doit raccourcir le texte, sans déclarer de rectification.")
            # validate() already required a strict reduction versus this draft (including notes).
        else:
            actionable = [f for i, f in enumerate(previous, 1) if i not in addressed
                          and f["target"] == "draft" and f["disposition"] == "constat"]
            require(basis == "findings-" + digest(actionable) and new_repairs,
                    "La rectification doit viser un constat encore ouvert du tour attribué.")


def verdict(comments, reviewer, head, base, cross_refs=()):
    decision = None
    for comment in comments:
        if comment["user"]["login"].casefold() != reviewer.casefold():
            continue
        lines = comment["body"].strip().splitlines()
        if not lines:
            continue
        match = DECISION.fullmatch(lines[0])
        if match and match.groups()[1:] == (head, base):
            # A malformed new decision cannot fall back to a previous pass.
            valid = len(" ".join(lines[1:]).strip()) >= 40
            if cross_refs and match[1] == "accepter":
                body = "\n".join(lines[1:])
                source_lines = [line for line in lines[1:] if line.startswith("Issue selon les sources : ")]
                cited = set(re.findall(r"\bLEGIARTI[0-9]+\b", " ".join(source_lines)))
                valid = valid and set(cross_refs) <= cited and all(
                    re.search(r"^" + label + r" : (?=.{16,}$)\S", body, re.M)
                    for label in ("Cas indépendant", "Issue selon les sources", "Issue selon la proposition"))
            decision = match[1] if valid else "corriger"
    return decision


def all_comments(api, number):
    page = 1
    while True:
        batch = api.request(f"issues/{number}/comments?per_page=100&page={page}")
        yield from batch  # GitHub returns issue comments in ascending ID order.
        if len(batch) < 100:
            break
        page += 1


def get_ledger(api):
    item = api.request("contents/queue/assignments.json?ref=agent-ledger")
    return load_json(decode(item) if item.get("encoding") == "base64" else api.blob(item["sha"]))


def base_tip(api, branch):
    sha = api.request("git/ref/heads/" + quote(branch, safe=""))["object"]["sha"]
    require(re.fullmatch(SHA, sha), "Révision de base invalide.")
    return sha


def live_pr(api, number, branch):
    pr = api.request(f"pulls/{number}")
    if pr["base"]["ref"] == branch:
        # GitHub can keep returning the opening base SHA after the branch advances.
        pr["base"]["sha"] = base_tip(api, branch)
    return pr


def evaluate(api, root, pr, reviewer, *, for_merge=True, cross_refs=None):
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    tree_base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    require(tree_base == base, "La branche de base a avancé. Relancer le contrôle.")
    path, data = candidate_file(api, pr)
    summary = validate(root, path, data)
    ledger = get_ledger(api)
    issue_number = check_assignment(ledger, pr, data, datetime.now(timezone.utc))
    require(api.request(f"issues/{issue_number}")["state"] == "open", "L’attribution est fermée.")
    check_basis(ledger["assignments"][issue_number], data, root)
    if for_merge:
        compare = api.request(f"compare/{base}...{head}?per_page=1")
        require(compare["merge_base_commit"]["sha"] == base, "Actualiser la branche de la PR depuis main.")
    print(f"Dossier conforme. {summary}")
    refs = [row["article_id"] for row in data["sources"]] if data["mission"] == "cross-check" else []
    if cross_refs is not None:
        cross_refs.extend(refs)
    decision = verdict(all_comments(api, pr["number"]), reviewer, head, base, refs)
    if decision == "accepter":
        return "success", "Dossier conforme. Équivalence ou constat vérifié par l’orchestrateur."
    if decision in ("corriger", "hors-mandat"):
        return "failure", f"Décision de l’orchestrateur : {decision}. Voir sa revue sur la PR."
    return "pending", "Dossier conforme. Revue sémantique de Codex attendue pour ces deux commits."


def pr_number(value):
    require(re.fullmatch(r"[1-9][0-9]*", str(value)), "Numéro de PR incorrect.")
    return int(value)


def signal_pr(api, event):
    run = event["workflow_run"]
    if run["event"] != "pull_request" or run["name"] != "Signal de contribution":
        return None
    head_repo = run.get("head_repository") or {}
    if not head_repo.get("id") or not head_repo.get("owner") or not run.get("head_branch"):
        return None
    base_repo = event["repository"]
    numbers = [pr_number(link["number"]) for link in run.get("pull_requests", [])]
    if numbers:
        candidates = [api.request(f"pulls/{number}") for number in numbers]
    else:
        # For external forks GitHub can omit workflow_run.pull_requests entirely.
        query = urlencode({"state": "open", "base": base_repo["default_branch"], "per_page": 100,
                           "head": head_repo["owner"]["login"] + ":" + run["head_branch"]})
        candidates = api.request("pulls?" + query)
    matches = [pr for pr in candidates if pr["state"] == "open"
               and pr["base"]["repo"]["id"] == base_repo["id"]
               and pr["base"]["ref"] == base_repo["default_branch"]
               and (pr["head"].get("repo") or {}).get("id") == head_repo["id"]
               and pr["head"]["ref"] == run["head_branch"]
               and run["head_sha"] in (pr["head"]["sha"], pr.get("merge_commit_sha"))]
    require(len(matches) <= 1, "Signal ambigu. La revue explicite par numéro reste disponible.")
    return pr_number(matches[0]["number"]) if matches else None


def resolve_pr(api, event_name, event, reviewer):
    if event_name == "workflow_run":
        return signal_pr(api, event)
    if event_name == "issues":
        number = get_ledger(api)["assignments"].get(str(event["issue"]["number"]), {}).get("pr")
        return pr_number(number) if number else None
    if event_name == "issue_comment":
        if (not event["issue"].get("pull_request") or
                event["comment"]["user"]["login"].casefold() != reviewer.casefold()):
            return None
        return pr_number(event["issue"]["number"])
    if event_name == "workflow_dispatch":
        return pr_number(event["inputs"]["pr"])
    raise Invalid("Événement de revue inconnu.")


def revision(pr):
    return (pr["number"], pr["head"]["sha"], pr["base"]["sha"], pr["base"]["ref"],
            pr.get("body"), pr["state"], pr.get("draft"))


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repo = os.environ["GITHUB_REPOSITORY"]
    reviewer = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    api = GitHub(repo, os.environ["GH_TOKEN"])
    if "--resolve" in sys.argv:
        number = resolve_pr(api, os.environ["GITHUB_EVENT_NAME"], event, reviewer)
        if number is not None:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"number={pr_number(number)}", file=output)
        return
    number = pr_number(os.environ["PR_NUMBER"])
    branch = event["repository"]["default_branch"]
    pr = live_pr(api, number, branch)
    if pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != branch:
        return
    head = pr["head"]["sha"]
    # A delayed run must identify its own checkout, including when the current tip differs.
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    api.status(head, base, "pending", "Vérification de la mission et de la décision de revue.")
    try:
        require(pr["base"]["sha"] == base, "La branche de base a avancé. Relancer le contrôle.")
        source = pr["head"].get("repo") or {}
        if owner_website_change(api, repo, pr["user"]["login"], source.get("full_name", ""),
                                head, base, pr["changed_files"]):
            state, message = "success", WEBSITE_STATUS
        else:
            refs = []
            state, message = evaluate(api, Path.cwd(), pr, reviewer, for_merge=False, cross_refs=refs)
            if state == "success":
                # Withdrawals and edits during a long legal/structural check must fail closed.
                require(verdict(all_comments(api, number), reviewer, head, base, refs) == "accepter",
                        "La décision de revue a changé.")
                assignment = lease_number(pr.get("body"))
                require(api.request(f"issues/{assignment}")["state"] == "open", "L’attribution a été fermée.")
        latest = live_pr(api, number, branch)
        require(revision(latest) == revision(pr), "La PR a changé pendant la revue. Relancer le contrôle.")
    except Invalid as exc:
        state, message = "failure", " ".join(str(exc).split())
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        state, message = "error", f"Contrôle indisponible ({type(exc).__name__}). Relancer après vérification."
        print(f"Échec de lecture : {type(exc).__name__} ({getattr(exc, 'code', '')}).")
    print(f"Contrôle {state} : {message}")
    api.status(head, base, state, message)
    if state in ("failure", "error"):
        sys.exit(1)


if __name__ == "__main__":
    main()
