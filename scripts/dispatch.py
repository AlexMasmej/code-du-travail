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
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
REGISTRY_BRANCH = "agent-ledger"
REGISTRY_FILE = "queue/assignments.json"
MISSIONS = ("simplify", "red-team")
REQUEST_TITLE = re.compile(r"^\[agent\]\s+(next|simplify|red-team)$", re.I)
ISSUE_LINK = re.compile(r"^Closes #(\d+)[ \t]*\r?$", re.I | re.M)
LEASE = timedelta(hours=48)


def utc_string(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def unit_tasks(units, root):
    """Reopen a review round only if the underlying draft or its draft findings changed."""
    tasks = []
    later_compression = []
    for unit in units:
        unit_id = unit["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", unit_id):
            raise ValueError(f"Invalid unit id {unit_id!r}")
        draft = root / "contributions" / "simplify" / f"{unit_id}.json"
        report = root / "contributions" / "red-team" / f"{unit_id}.json"
        findings = []
        if report.exists():
            findings = [f for f in json.loads(report.read_text())["findings"] if f["target"] == "draft" and f["disposition"] == "constat"]
        if not draft.exists():
            tasks.append(("simplify", unit_id, "initial"))
        elif findings:
            tasks.append(("simplify", unit_id, "findings-" + digest(findings)))
        if draft.exists():
            sections = json.loads(draft.read_text())["sections"]
            draft_basis = digest(sections)
            tasks.append(("red-team", unit_id, "draft-" + draft_basis))
            size = sum(len(section["text"].split()) for section in sections)
            later_compression.append((size, unit_id, "shorten-" + draft_basis))
        elif not report.exists():
            tasks.append(("red-team", unit_id, "source"))
    # Once every unit has a draft, revisit the longest units for further reductions.
    if units and len(later_compression) == len(units):
        for _, unit_id, basis in sorted(later_compression, reverse=True):
            tasks.append(("simplify", unit_id, basis))
    return tasks


def match_prs(pulls, default_branch):
    links = {}
    for pr in pulls:
        matches = ISSUE_LINK.findall(pr.get("body") or "")
        if len(matches) == 1 and pr["base"]["ref"] == default_branch:
            links.setdefault(matches[0], []).append(pr)
    return links


def reconcile(ledger, issues, pulls, tasks, now, default_branch, merged_file_matches):
    """A complete scan of outstanding requests also recovers coalesced workflow events."""
    records = ledger["assignments"]
    current = utc_string(now)
    open_issues = {str(issue["number"]): issue for issue in issues if "pull_request" not in issue}
    linked = match_prs(pulls, default_branch)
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
        if pr and pr.get("merged_at") and merged_file_matches(pr, record):
            record.update(status="done", pr=pr["number"], finished_at=current)
        elif issue not in open_issues:
            record.update(status="released", reason="demande fermée", finished_at=current)
        elif pr and pr["state"] == "open":
            # The deadline is for opening the PR. Time spent in review never forfeits a lease.
            record.update(status="review", pr=pr["number"])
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
        mission = min(options, key=lambda m: load[m])
        # The corpus manifest determines stable priority; hands join or leave independently.
        _, unit, basis = available[mission].pop(0)
        # Repair and shortening may both be eligible for an already covered unit.
        available[mission] = [task for task in available[mission] if task[1] != unit]
        load[mission] += 1
        records[number] = dict(owner=issue["user"]["login"], unit=unit, mission=mission, basis=basis,
                               status="active", pr=None, assigned_at=current, expires_at=utc_string(now + LEASE))


class GitHub:
    def __init__(self, repository, token):
        self.base = "https://api.github.com/repos/" + repository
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

    def recent_pulls(self, since):
        if since:
            for pr in self.pages("pulls?state=all&sort=created&direction=desc"):
                if pr["created_at"] < since:
                    break
                yield pr

    def merged_file_matches(self, pr, record):
        expected = f"contributions/{record['mission']}/{record['unit']}.json"
        files = self.call(f"pulls/{pr['number']}/files?per_page=2")
        return len(files) == 1 and files[0]["filename"] == expected and files[0]["status"] in ("added", "modified")

    def notify(self, number, record):
        marker = f"<!-- assignment:{number}:{record['status']} -->"
        comments = self.pages(f"issues/{number}/comments")
        delivered = any(c["user"]["login"] == "github-actions[bot]" and marker in (c["body"] or "")
                        for c in comments)
        mission, unit = record["mission"], record["unit"]
        if record["status"] == "active":
            message = (f"**Lot attribué** à @{record['owner']} · `{mission}` · `{unit}`.\n\n"
                       f"Lire `corpus/articles/{unit}.json` et `docs/review.md`. Remettre "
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


def run():
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    default_branch = os.environ["DEFAULT_BRANCH"]
    units = json.loads((REPOSITORY / "corpus/units.json").read_text())
    if not isinstance(units, list) or len({u["id"] for u in units}) != len(units):
        raise ValueError("Invalid corpus/units.json")
    tasks = unit_tasks(units, REPOSITORY)
    api.ensure_branch(default_branch)
    ledger, sha = api.load()
    before = copy.deepcopy(ledger)
    issues = list(api.pages("issues?state=open&sort=created&direction=asc"))
    since = min((r["assigned_at"] for r in ledger["assignments"].values()
                 if r["status"] in ("active", "review")), default=None)
    reconcile(ledger, issues, api.recent_pulls(since), tasks, datetime.now(timezone.utc), default_branch,
              api.merged_file_matches)
    # Commit assignments before notifying anyone. If the action fails, the next run resumes here.
    if ledger != before or sha is None:
        sha = api.save(ledger, sha, "Synchroniser les lots de travail")
    outstanding = [(number, r) for number, r in ledger["assignments"].items()
                   if r["status"] in ("active", "released") and r.get("notified") != r["status"]]
    if outstanding:
        # Checkpoint in batches so that interrupted deliveries need few API reads on replay.
        for index, (number, record) in enumerate(outstanding, start=1):
            api.notify(number, record)
            record["notified"] = record["status"]
            if index % 25 == 0 or index == len(outstanding):
                sha = api.save(ledger, sha, "Confirmer les notifications aux agents")
    print(f"{len(ledger['assignments'])} demandes attribuées au total.")


if __name__ == "__main__":
    run()
