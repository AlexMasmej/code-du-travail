"""Reconcile GitHub agent requests against a durable, compare-and-swap assignment ledger."""

import base64
import copy
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .cross_check import packets
else:
    from cross_check import packets

REPOSITORY = Path(__file__).resolve().parents[1]
REGISTRY_BRANCH = "agent-ledger"
REGISTRY_FILE = "queue/assignments.json"
MISSIONS = ("simplify", "red-team", "cross-check")
REQUEST_TITLE = re.compile(r"^\[agent\]\s+(next|simplify|red-team|cross-check)$", re.I)
ISSUE_LINK = re.compile(r"^Closes #([1-9][0-9]*)[ \t]*\r?$", re.I | re.M)
LEASE = timedelta(hours=48)
REMINDER_NOTICE = LEASE / 2
INACTIVE_CORRECTION = "correction demandée et délai de réponse écoulé"


def utc_string(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def unit_tasks(units, root, dossiers=None):
    """Reopen a review round only if the underlying draft or its draft findings changed."""
    tasks = []
    later_compression = []
    for unit in units:
        unit_id = unit["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", unit_id):
            raise ValueError(f"Invalid unit id {unit_id!r}")
        draft = root / "contributions" / "simplify" / f"{unit_id}.json"
        report = root / "contributions" / "red-team" / f"{unit_id}.json"
        if not draft.exists():
            tasks.append(("simplify", unit_id, "initial"))
            if not report.exists():
                tasks.append(("red-team", unit_id, "source"))
            continue
        document = json.loads(draft.read_text())
        if report.exists():
            addressed = set(document.get("addresses", []))
            remaining = [finding for i, finding in enumerate(json.loads(report.read_text())["findings"], 1)
                         if i not in addressed and finding["target"] == "draft" and finding["disposition"] == "constat"]
            if remaining:
                tasks.append(("simplify", unit_id, "findings-" + digest(remaining)))
        sections = document["sections"]
        draft_basis = digest(sections)
        tasks.append(("red-team", unit_id, "draft-" + draft_basis))
        size = sum(len(section["text"].split()) for section in sections)
        later_compression.append((size, unit_id, "shorten-" + draft_basis))
    # Once every unit has a draft, revisit the longest units for further reductions.
    if units and len(later_compression) == len(units):
        for _, unit_id, basis in sorted(later_compression, reverse=True):
            tasks.append(("simplify", unit_id, basis))
    if dossiers is None:
        dossiers = packets(units, root)
    for key in dossiers:
        if not (root / "contributions/cross-check" / f"{key}.json").is_file():
            tasks.append(("cross-check", key, "cross-" + key))
    return tasks


def match_prs(pulls, default_branch):
    links = {}
    for pr in pulls:
        matches = ISSUE_LINK.findall(pr.get("body") or "")
        if len(matches) == 1 and pr["base"]["ref"] == default_branch:
            links.setdefault(matches[0], []).append(pr)
    return links


# Keep a share of first-pass lots available to agents with web access only.
def web_task(task):
    mission, unit, basis = task
    return mission == "cross-check" or unit.startswith("lot-") and unit.endswith(("0", "4", "8")) and basis in ("initial", "source")


WEB_TICKET = re.compile(r"^Mission-Web: ([a-f0-9]{32})[ \t]*\r?$", re.M)


def web_reservation(ticket, mission, lookup):
    params = urllib.parse.urlencode({"ticket": ticket, "mission": mission, "format": "json",
                                     "action": "lookup" if lookup else "join"})
    try:
        with urllib.request.urlopen("https://codedutravail.tech/api/mission?" + params, timeout=15) as response:
            claim = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 409, 410):
            return None
        print(f"Réservation web indisponible (HTTP {exc.code}) ; nouvel essai au prochain passage.")
        return None
    except (urllib.error.URLError, TimeoutError):
        print("Réservation web indisponible ; nouvel essai au prochain passage.")
        return None
    return (claim["mission"], claim["unit"], claim["basis"])


def reconcile(ledger, issues, pulls, tasks, now, default_branch, file_matches, failed_review_expired, reserve=None):
    """A complete scan of outstanding requests also recovers coalesced workflow events."""
    records = ledger["assignments"]
    current = utc_string(now)
    open_issues = {str(issue["number"]): issue for issue in issues if "pull_request" not in issue}
    linked = match_prs(pulls, default_branch)
    task_versions = set(tasks)
    for issue, record in records.items():
        if record["status"] not in ("active", "review"):
            continue
        eligible = [
            pr for pr in linked.get(issue, [])
            if pr["user"]["login"].casefold() == record["owner"].casefold()
            and record["assigned_at"] <= pr["created_at"] <= record["expires_at"]
        ]
        # Once a PR is submitted, pin its number until it is merged or closed.
        if record["pr"] is not None:
            eligible = [pr for pr in eligible if pr["number"] == record["pr"]]
        pr = min(eligible, key=lambda item: item["number"], default=None)
        if pr and pr.get("merged_at") and file_matches(pr, record):
            record.update(status="done", pr=pr["number"], finished_at=current)
        elif (record["basis"].startswith(("draft-", "shorten-", "findings-", "cross-")) and
              (record["mission"], record["unit"], record["basis"]) not in task_versions):
            record.update(status="released", reason="texte ou constats modifiés depuis l'attribution",
                          finished_at=current)
        elif issue not in open_issues:
            record.update(status="released", reason="demande fermée", finished_at=current)
        elif pr and pr["state"] == "open":
            head = pr["head"]["sha"]
            if record.get("checked_head") != head:
                record.pop("next_status_check", None)
                record.update(checked_head=head, file_matches=file_matches(pr, record))
            if not record["file_matches"] and record["pr"] is None:
                if current >= record["expires_at"]:
                    record.update(status="released", reason="fiche attendue absente de la PR", finished_at=current)
                else:
                    record.update(status="active", pr=None)
            else:
                # Review time is unlimited until a failing verdict is left unanswered.
                record.update(status="review", pr=pr["number"])
                # Automated requests and preview comments also touch updated_at. Only the
                # decision, contributor's response and delivered notice count as lease activity.
                if pr["created_at"] <= utc_string(now - REMINDER_NOTICE) and record.get("next_status_check", "") <= current:
                    if failed_review_expired(pr, now):
                        record.update(status="released", reason=INACTIVE_CORRECTION,
                                      finished_at=current)
                    else:
                        record["next_status_check"] = utc_string(now + timedelta(hours=6))
        elif record["pr"] is not None or pr:
            record.update(status="released", reason="PR fermée ou lien retiré", finished_at=current)
        elif current >= record["expires_at"]:
            record.update(status="released", reason="délai de remise écoulé", finished_at=current)

    occupied = {(r["mission"], r["unit"]) for r in records.values() if r["status"] in ("active", "review")}
    completed = {(r["mission"], r["unit"], r["basis"]) for r in records.values() if r["status"] == "done"}
    available = {mission: [] for mission in MISSIONS}
    for task in tasks:
        if task[:2] not in occupied and task not in completed:
            available[task[0]].append(task)
    load = {m: sum(r["status"] != "released" and r["mission"] == m for r in records.values()) for m in MISSIONS}
    used_tickets = {r["web_ticket"] for r in records.values() if "web_ticket" in r}
    for number, issue in sorted(open_issues.items(), key=lambda pair: int(pair[0])):
        if number in records:
            continue
        request = REQUEST_TITLE.fullmatch(issue["title"].strip())
        if not request:
            continue
        requested = request.group(1).lower()
        options = [m for m in MISSIONS if available[m] and requested in (m, "next")]
        if not options:
            continue
        ticket_match = WEB_TICKET.search(issue.get("body") or "")
        ticket = ticket_match.group(1) if ticket_match else None
        if ticket and ticket in used_tickets:
            continue
        native = {m: [t for t in available[m] if not web_task(t)] for m in options}
        eligible = [m for m in options if native[m]]
        preferred_cross = (requested == "next" and "cross-check" in options and reserve and
                           all(load["cross-check"] <= load[m] for m in eligible))
        shared_choice = None
        if preferred_cross and not ticket and eligible:
            # Use the same reservation store as the public link before claiming a web packet.
            reservation = uuid.uuid5(uuid.NAMESPACE_URL, f"https://github.com/AlexMasmej/code-du-travail/issues/{number}").hex
            choice = reserve(reservation, "cross-check", False)
            if choice in available["cross-check"]:
                ticket = reservation
                shared_choice = choice
        if shared_choice:
            mission, unit, basis = shared_choice
        elif ticket or not eligible:
            if not reserve:
                continue
            # Ordinary GitHub agents can also use the web pool once their queue is empty.
            ticket = ticket or uuid.uuid5(uuid.NAMESPACE_URL, f"https://github.com/AlexMasmej/code-du-travail/issues/{number}").hex
            choice = reserve(ticket, requested, bool(ticket_match))
            if not choice or choice[0] not in options or choice not in available[choice[0]] or not web_task(choice):
                continue
            mission, unit, basis = choice
        else:
            mission = min(eligible, key=lambda m: load[m])
            _, unit, basis = native[mission][0]
        # Repair and shortening may both be eligible for an already covered unit.
        available[mission] = [task for task in available[mission] if task[1] != unit]
        load[mission] += 1
        records[number] = dict(owner=issue["user"]["login"], unit=unit, mission=mission, basis=basis,
                               status="active", pr=None, assigned_at=current, expires_at=utc_string(now + LEASE))
        if ticket:
            records[number]["web_ticket"] = ticket
            used_tickets.add(ticket)


class GitHub:
    def __init__(self, repository, token):
        self.base = "https://api.github.com/repos/" + repository
        self.reviewer = (os.environ.get("ORCHESTRATOR_REVIEWER") or repository.split("/")[0]).casefold()
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-du-travail-orchestrator"}

    def call(self, path, method="GET", data=None):
        payload = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(self.base + "/" + path, data=payload, headers=self.headers, method=method)
        with urllib.request.urlopen(req, timeout=45) as response:
            return json.load(response)

    def pages(self, path):
        sep = "&" if "?" in path else "?"
        page = 1
        while True:
            batch = self.call(f"{path}{sep}per_page=100&page={page}")
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    def ensure_branch(self, default_branch):
        try:
            self.call(f"git/ref/heads/{REGISTRY_BRANCH}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            base = self.call("git/ref/heads/" + urllib.parse.quote(default_branch, safe=""))
            self.call("git/refs", "POST", {"ref": f"refs/heads/{REGISTRY_BRANCH}", "sha": base["object"]["sha"]})

    def load(self):
        try:
            obj = self.call(f"contents/{REGISTRY_FILE}?ref={REGISTRY_BRANCH}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            return {"version": 1, "assignments": {}}, None
        sha = obj["sha"]
        if obj["encoding"] == "none":
            obj = self.call("git/blobs/" + sha)
        data = json.loads(base64.b64decode(obj["content"]))
        if data["version"] != 1:
            raise ValueError("Unknown ledger format")
        return data, sha

    def save(self, ledger, sha, message):
        ledger["updated_at"] = utc_string(datetime.now(timezone.utc))
        content = json.dumps(ledger, ensure_ascii=False, indent=2).encode() + b"\n"
        payload = {"branch": REGISTRY_BRANCH, "message": message, "content": base64.b64encode(content).decode()}
        if sha:
            payload["sha"] = sha
        return self.call(f"contents/{REGISTRY_FILE}", "PUT", payload)["content"]["sha"]

    def relevant_pulls(self, records, now):
        pending = [r for r in records.values() if r["status"] in ("active", "review")]
        if not pending:
            return
        pinned = {r["pr"] for r in pending if r["pr"] is not None}
        for pr in self.pages("pulls?state=open"):
            pinned.discard(pr["number"])
            yield pr
        # A closed PR can arrive between two sweeps before its number is pinned. Scan back to
        # the oldest unsubmitted assignment, without replaying the history of long-running reviews.
        cutoff = min([utc_string(now - timedelta(hours=1))] + [r["assigned_at"] for r in pending if not r["pr"]])
        for pr in self.pages("pulls?state=closed&sort=updated&direction=desc"):
            if pr["updated_at"] < cutoff:
                break
            pinned.discard(pr["number"])
            yield pr
        for number in sorted(pinned):
            yield self.call(f"pulls/{number}")

    def file_matches(self, pr, record):
        expected = f"contributions/{record['mission']}/{record['unit']}.json"
        files = self.call(f"pulls/{pr['number']}/files?per_page=2")
        return len(files) == 1 and files[0]["filename"] == expected and files[0]["status"] in ("added", "modified")

    def failed_review_expired(self, pr, now):
        # Read the current pair directly; unrelated CI failures cannot expire a legal review.
        number = pr["number"]
        fresh = self.call(f"pulls/{number}")
        head = fresh["head"]["sha"]
        if fresh["state"] != "open" or head != pr["head"]["sha"] or fresh["base"]["ref"] != pr["base"]["ref"]:
            return False
        branch = "git/ref/heads/" + urllib.parse.quote(fresh["base"]["ref"], safe="")
        base = self.call(branch)["object"]["sha"]
        discussion = f"issues/{number}/comments"
        comments = list(self.pages(discussion))
        by_owner = fresh["user"]["login"].casefold()
        last_reply = ""
        correction = None
        for comment in comments:
            login = comment["user"]["login"].casefold()
            if login == by_owner:
                last_reply = max(last_reply, comment["updated_at"])
            if login != self.reviewer:
                continue
            lines = (comment.get("body") or "").strip().splitlines()
            if not lines:
                continue
            if lines[0] in (f"/orchestrateur {decision} {head} {base}"
                            for decision in ("corriger", "hors-mandat", "accepter")):
                correction = (comment if lines[0] == f"/orchestrateur corriger {head} {base}"
                              and len(" ".join(lines[1:]).strip()) >= 40 else None)
        if correction is None:
            return False
        activity = max(correction["updated_at"], last_reply)
        if activity > utc_string(now - REMINDER_NOTICE):
            return False
        marker = f"<!-- correction-lease:{head}:{base}:{correction['id']}:{activity} -->"
        warned = next((comment for comment in comments if comment["user"]["login"] == "github-actions[bot]"
                       and marker in (comment.get("body") or "").splitlines()), None)
        # Do not release or remind based on an outdated listing during a synchronize or a base change.
        latest = self.call(f"pulls/{number}")
        if (latest["state"] != "open" or latest["head"]["sha"] != head
                or latest["base"]["ref"] != fresh["base"]["ref"]
                or latest["updated_at"] != fresh["updated_at"] or self.call(branch)["object"]["sha"] != base):
            return False
        if warned:
            return (activity <= utc_string(now - LEASE)
                    and warned["created_at"] <= utc_string(now - REMINDER_NOTICE))
        expires = utc_string(max(now + REMINDER_NOTICE, datetime.fromisoformat(activity.replace("Z", "+00:00")) + LEASE))
        message = (f"@{fresh['user']['login']}, le lot vous reste attribué pendant la correction. "
                   "Poussez la fiche corrigée sur cette branche pour déclencher sa relecture, "
                   "ou répondez ici si la correction est en cours. Sans activité, le lot pourra être libéré "
                   f"à partir du {expires} (UTC).\n\n{marker}")
        self.call(discussion, "POST", {"body": message})
        return False

    def notify(self, number, record):
        marker = f"<!-- assignment:{number}:{record['status']} -->"
        comments = self.pages(f"issues/{number}/comments")
        delivered = any(c["user"]["login"] == "github-actions[bot]" and marker in (c["body"] or "")
                        for c in comments)
        mission, unit = record["mission"], record["unit"]
        if record["status"] == "active":
            source = (f"Exécuter `python3 scripts/cross_check.py {unit}` depuis main pour lire les questions et les sources de chaque lot"
                      if mission == "cross-check" else f"Lire `corpus/articles/{unit}.json`")
            message = (f"**Lot attribué** à @{record['owner']} · `{mission}` · `{unit}`.\n\n"
                       f"{source}. Suivre `docs/review.md`. Remettre "
                       f"`contributions/{mission}/{unit}.json` dans une PR vers la branche principale. "
                       f"Ajouter une ligne `Closes #{number}` dans sa description.\n\n"
                       f"Échéance de dépôt, en UTC · {record['expires_at']}.")
        elif record["status"] == "released":
            message = (f"**Lot libéré** · {record['reason']}. "
                       "Pour obtenir un autre lot, ouvrir une nouvelle demande.")
        else:
            return
        if not delivered:
            self.call(f"issues/{number}/comments", "POST", {"body": message + "\n\n" + marker})
            # Leave time between content-generating requests when many agents join together.
            time.sleep(1)
        if record["status"] == "released" and record["reason"] != "demande fermée":
            self.call(f"issues/{number}", "PATCH", {"state": "closed", "state_reason": "not_planned"})
            time.sleep(1)


def run_once(api, default_branch, root):
    units = json.loads((root / "corpus/units.json").read_text())
    if not isinstance(units, list) or len({u["id"] for u in units}) != len(units):
        raise ValueError("Invalid corpus/units.json")
    tasks = unit_tasks(units, root)
    api.ensure_branch(default_branch)
    ledger, sha = api.load()
    before = copy.deepcopy(ledger)
    issues = list(api.pages("issues?state=open&sort=created&direction=asc"))
    # Issues can move between pages when other contributors close their leases mid-scan.
    observed = {str(item["number"]) for item in issues}
    for number, record in ledger["assignments"].items():
        if record["status"] in ("active", "review") and number not in observed:
            try:
                direct = api.call(f"issues/{number}")
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 410):
                    raise
                continue
            if direct["state"] == "open":
                issues.append(direct)
    now = datetime.now(timezone.utc)
    reconcile(ledger, issues, api.relevant_pulls(ledger["assignments"], now), tasks, now, default_branch,
              api.file_matches, api.failed_review_expired, web_reservation)
    # The scan and web lookups can take time. Confirm each newly expired correction
    # again before committing its release and any reassignment in a single ledger write.
    for number, record in ledger["assignments"].items():
        prior = before["assignments"].get(number)
        if (record["status"] == "released" and record.get("reason") == INACTIVE_CORRECTION
                and prior and prior["status"] != "released"):
            expected = {"number": record["pr"], "head": {"sha": record["checked_head"]},
                        "base": {"ref": default_branch}}
            if not api.failed_review_expired(expected, datetime.now(timezone.utc)):
                print("L’activité de la PR a changé. Attribution conservée jusqu’au prochain passage.")
                return
    # Commit assignments before notifying anyone. If the action fails, the next run resumes here.
    if ledger != before or sha is None:
        sha = api.save(ledger, sha, "Synchroniser les lots de travail")
    outstanding = [(number, r) for number, r in ledger["assignments"].items()
                   if r["status"] in ("active", "released") and r.get("notified") != r["status"]]
    if outstanding:
        # Checkpoint in batches so that interrupted deliveries need few API reads on replay.
        for index, (number, record) in enumerate(outstanding, start=1):
            try:
                api.notify(number, record)
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 410):
                    raise
                # An issue can be deleted/transferred. Never stall other agents on its receipt.
                record["notification_unavailable"] = True
            record["notified"] = record["status"]
            if index % 25 == 0 or index == len(outstanding):
                sha = api.save(ledger, sha, "Confirmer les notifications aux agents")
    print(f"{len(ledger['assignments'])} demandes attribuées au total.")


def run():
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    for attempt in range(3):
        try:
            run_once(api, os.environ["DEFAULT_BRANCH"], REPOSITORY)
            return
        except urllib.error.HTTPError as exc:
            transient = exc.code in (409, 429, 500, 502, 503, 504) or exc.headers.get("Retry-After")
            if not transient or attempt == 2:
                raise
            delay = int(exc.headers.get("Retry-After", 2 ** (attempt + 1)))
            if delay > 60:
                raise
            # Restart from the committed ledger, including after an ambiguous write outcome.
            time.sleep(max(1, delay))


if __name__ == "__main__":
    run()
