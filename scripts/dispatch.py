"""Reconcile GitHub agent requests against a durable, compare-and-swap assignment ledger."""

import atexit
import base64
from collections import Counter
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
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
CONTRIBUTION_FILE = re.compile(r"contributions/(simplify|red-team|cross-check)/([A-Za-z0-9_-]+)\.json")
LEASE = timedelta(hours=48)


def utc_string(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def valid_utc(value):
    """GitHub timestamps are YYYY-MM-DDTHH:MM:SSZ; anything else is not a usable date."""
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value) is None:
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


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
        remaining = []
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
        if not remaining:
            later_compression.append((size, unit_id, "shorten-" + draft_basis))
    # V2 can start on integrated lots while other V1 drafts are in review.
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


# Keep a share of lots available to agents with web access only.
def web_task(task):
    mission, unit, basis = task
    return mission == "cross-check" or unit.startswith("lot-") and unit.endswith(("0", "4", "8")) and (
        basis in ("initial", "source") or mission == "simplify" and basis.startswith("shorten-"))


WEB_TICKET = re.compile(r"^Mission-Web: ([a-f0-9]{32})[ \t]*\r?$", re.M)
RECOVERY = re.compile(r"^Reprise-Attribution: #([1-9][0-9]*)[ \t]*\r?$", re.M)


class WebReservationUnavailable(RuntimeError):
    """A provider failure, distinct from an absent or exhausted reservation."""


def web_reservation(ticket, mission, lookup):
    params = urllib.parse.urlencode({"ticket": ticket, "mission": mission, "format": "json",
                                     "action": "lookup" if lookup else "join"})
    try:
        with urllib.request.urlopen("https://codedutravail.tech/api/mission?" + params, timeout=15) as response:
            claim = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 409, 410):
            return None
        raise WebReservationUnavailable(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise WebReservationUnavailable("réponse indisponible") from None
    if (not isinstance(claim, dict) or claim.get("mission") not in MISSIONS
            or not isinstance(claim.get("unit"), str) or not isinstance(claim.get("basis"), str)):
        raise WebReservationUnavailable("réponse invalide")
    return (claim["mission"], claim["unit"], claim["basis"])


def reservation_for_pass():
    """Do not spend a full dispatcher cycle retrying a failed Web provider.
    
    Distinguish new claims from receipt lookups: a stale occupancy snapshot
    blocks new claims, but a valid existing receipt may still be attached.
    """
    deferred = set()

    def reserve(ticket, mission, lookup):
        if lookup in deferred:
            return None
        try:
            return web_reservation(ticket, mission, lookup)
        except WebReservationUnavailable as exc:
            deferred.add(lookup)
            print(f"Réservations Web ({'lecture' if lookup else 'nouveau lot'}) différées pour ce passage : {exc}.")
            return None

    return reserve


def follow_up_declaration(issue, now):
    """Record a small self-declaration, never credentials or a promise of execution."""
    body = issue.get("body") or ""
    def field(name, allowed):
        values = re.findall(r"^" + name + r": ([^\r\n]+)[ \t]*\r?$", body, re.M)
        return values[0].strip() if len(values) == 1 and values[0].strip() in allowed else "undeclared"
    fork = field("Fork-Write", {"verified", "unavailable"})
    mode = field("Follow-Up", {"durable", "manual", "none"})
    values = re.findall(r"^Follow-Up-Until: ([^\r\n]+)[ \t]*\r?$", body, re.M)
    until = None
    if len(values) == 1 and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", values[0].strip()):
        try:
            until = datetime.strptime(values[0].strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    status = "needs-setup"
    if until and until <= now:
        status = "expired"
    elif fork == "verified" and until and mode in ("durable", "manual"):
        status = "declared" if mode == "durable" else "manual-handoff"
    return {"evidence": "self-declared", "fork_write": fork, "mode": mode,
            "until": utc_string(until) if until else None, "status": status}


def reconcile(ledger, issues, pulls, tasks, now, default_branch, file_matches, failed_review_expired, reserve=None,
              *, open_contributions=None, unavailable_issues=()):
    """A complete scan of outstanding requests also recovers coalesced workflow events."""
    records = ledger["assignments"]
    current = utc_string(now)
    open_issues = {str(issue["number"]): issue for issue in issues if "pull_request" not in issue}
    linked = match_prs(pulls, default_branch)
    task_versions = set(tasks)
    # A new finding redirects future work without cancelling a current grant
    # on an unchanged draft. Never offer these extra versions to new agents.
    task_versions.update(("simplify", u, "shorten-" + b[6:]) for m, u, b in tasks
                         if m == "red-team" and b.startswith("draft-"))
    # This is occupancy evidence, never a grant or a legal-review decision.
    holds = (open_contributions or {}).get("entries", [])
    occupied_prs = {(r["mission"], r["unit"]) for r in holds}
    owned_prs = {(r["mission"], r["unit"], r["owner"].casefold()) for r in holds}
    pr_owners, holds_by_task = {}, {}
    for r in holds:
        key = (r["mission"], r["unit"])
        pr_owners.setdefault(key, set()).add(r["owner"].casefold())
        holds_by_task.setdefault(key, []).append(r)
    pulls_by_number = {pr["number"]: pr for pr in pulls}
    for issue, record in records.items():
        if record["status"] not in ("active", "review"):
            continue
        # A pin missing from both the full scan and the targeted lookup is
        # unresolved, not closed. Keep its grant occupied until it reappears.
        if record["pr"] is not None and record["pr"] not in pulls_by_number:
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
        protected_active = (record["status"] == "active" and
                            (record["mission"], record["unit"], record["owner"].casefold()) in owned_prs)
        if pr and pr.get("merged_at") and file_matches(pr, record):
            record.update(status="done", pr=pr["number"], finished_at=current)
        elif issue in unavailable_issues and (pr["state"] == "open" if pr else current < record["expires_at"]):
            # A hidden ticket does not cancel a submission or shorten a lease.
            continue
        elif protected_active and (not pr or pr["state"] != "open" or issue not in open_issues):
            # A missing Closes line or submission just before the bot's receipt must
            # not make an existing holder's open contribution available to others.
            # Keep the original grant; only the ordinary eligibility path can bind it.
            continue
        elif (record["basis"].startswith(("draft-", "shorten-", "findings-", "cross-")) and
              (record["mission"], record["unit"], record["basis"]) not in task_versions):
            if not protected_active:
                record.update(status="released", reason="texte ou constats modifiés depuis l'attribution",
                              finished_at=current)
        elif issue not in open_issues:
            record.update(status="released", reason="demande fermée", finished_at=current)
        elif pr and pr["state"] == "open":
            head = pr["head"]["sha"]
            if record.get("checked_head") != head:
                record.update(checked_head=head, file_matches=file_matches(pr, record))
            if not record["file_matches"]:
                if protected_active:
                    continue
                elif current >= record["expires_at"]:
                    record.update(status="released", reason="fiche attendue absente de la PR", finished_at=current)
                else:
                    record.update(status="active", pr=None)
            else:
                # Review time is unlimited until a failing verdict is left unanswered.
                record.update(status="review", pr=pr["number"])
                # An unreadable PR date never counts as 48 h of inactivity: keep the lot.
                if (valid_utc(pr.get("updated_at")) and pr["updated_at"] <= utc_string(now - LEASE)
                        and record.get("next_status_check", "") <= current):
                    if failed_review_expired(pr, now):
                        record.update(status="released", reason="correction demandée et délai de réponse écoulé",
                                      finished_at=current)
                    else:
                        record["next_status_check"] = utc_string(now + timedelta(hours=6))
        elif record["pr"] is not None or pr:
            record.update(status="released", reason="PR fermée ou lien retiré", finished_at=current)
        elif current >= record["expires_at"]:
            record.update(status="released", reason="délai de remise écoulé", finished_at=current)

    assigned_units = {(r["mission"], r["unit"]) for r in records.values() if r["status"] in ("active", "review")}
    active_counts = Counter((r["mission"], r["unit"]) for r in records.values()
                            if r["status"] in ("active", "review"))
    # Existing grants (including hidden pins) survive. Serialize new work
    # across missions and across all requests in this same reconciliation.
    busy = {r["owner"].casefold() for r in records.values() if r["status"] in ("active", "review")}
    contributing = {r["owner"].casefold() for r in holds}
    occupied = assigned_units | occupied_prs
    completed = {(r["mission"], r["unit"], r["basis"]) for r in records.values() if r["status"] == "done"}
    available = {mission: [] for mission in MISSIONS}
    for task in tasks:
        if task[:2] not in occupied and task not in completed:
            available[task[0]].append(task)
    load = {m: sum(r["status"] != "released" and r["mission"] == m for r in records.values()) for m in MISSIONS}
    used_tickets = {r["web_ticket"] for r in records.values() if "web_ticket" in r}
    requested_tickets = set()
    offered_tasks = set(tasks)
    for number, issue in sorted(open_issues.items(), key=lambda pair: int(pair[0])):
        if number in records:
            continue
        request = REQUEST_TITLE.fullmatch(issue["title"].strip())
        if not request:
            continue
        requested = request.group(1).lower()
        body = issue.get("body") or ""
        ticket_match = WEB_TICKET.search(body)
        ticket = ticket_match.group(1) if ticket_match else None
        if issue.get("unavailable"):
            if ticket:
                requested_tickets.add(ticket)
            continue
        # A stranded Web grant can only be replaced on a NEW request authored
        # by its original GitHub holder. Never backdate a grant, revive a ticket,
        # approve an old PR, or infer authority from an open file alone.
        recovery = RECOVERY.findall(body)
        if re.search(r"^Reprise-Attribution:", body, re.M):
            if (len(recovery) != 1 or len(re.findall(r"^Reprise-Attribution:", body, re.M)) != 1
                    or re.search(r"^Mission-Web:", body, re.M) or int(recovery[0]) >= int(number)):
                continue
            old_number = recovery[0]
            old = records.get(old_number)
            if (not old or old["status"] != "active" or old.get("pr") is not None
                    or not old.get("web_ticket") or old["expires_at"] > current
                    or old["owner"].casefold() != issue["user"]["login"].casefold()
                    or requested != old["mission"]):
                continue
            task = (old["mission"], old["unit"], old["basis"])
            key = task[:2]
            # Require the old grant's exact current basis, a single matching
            # open contribution, no competing holder, and no competing author.
            holders = holds_by_task.get(key, [])
            if (task not in offered_tasks or task in completed or active_counts[key] != 1
                    or len(holders) != 1 or holders[0]["owner"].casefold() != old["owner"].casefold()):
                continue
            stranded = pulls_by_number.get(holders[0]["pr"])
            if (not stranded or stranded["state"] != "open" or stranded["base"]["ref"] != default_branch
                    or stranded["user"]["login"].casefold() != old["owner"].casefold()
                    or stranded["head"]["sha"] != holders[0]["head"] or not file_matches(stranded, old)):
                continue
            # The ordinary reconciliation above would already admit a timely,
            # correctly linked PR. This route replaces only a stranded grant.
            old.update(status="released", reason="reprise demandée par le titulaire",
                       finished_at=current, replaced_by=number)
            records[number] = dict(owner=issue["user"]["login"], mission=task[0], unit=task[1], basis=task[2],
                                   status="active", pr=None, assigned_at=current, expires_at=utc_string(now + LEASE),
                                   recovery_of=old_number, recovery_pr=stranded["number"])
            # Identity remains occupied throughout this CAS. No new Web claim.
            continue
        if ticket and (ticket in used_tickets or ticket in requested_tickets):
            continue
        if ticket:
            # Preserve the first request's priority even when an unrelated open PR
            # blocks it. A later author must not win by copying its public receipt.
            requested_tickets.add(ticket)
        owner = issue["user"]["login"].casefold()
        if owner in busy:
            continue
        # A PR without a grant may still attach its matching pre-existing
        # receipt. Never join a new Web queue on behalf of a busy account.
        if owner in contributing and not (ticket_match and reserve):
            continue
        choices = available
        if ticket_match and reserve:
            # A pre-existing Web receipt can still be attached to its own author's
            # open contribution. The trusted lookup, not the PR, authorizes this
            # ordinary grant; never displace another holder or revive a used ticket.
            own = [task for task in tasks if pr_owners.get(task[:2]) == {owner}
                   and task[:2] not in assigned_units and task not in completed]
            if owner in contributing:
                choices = {m: [t for t in own if t[0] == m] for m in MISSIONS}
        options = [m for m in MISSIONS if choices[m] and requested in (m, "next")]
        if not options:
            continue
        native = {m: [t for t in choices[m] if not web_task(t)] for m in options}
        eligible = [m for m in options if native[m]]
        preferred_cross = (requested == "next" and "simplify" not in eligible and "cross-check" in options and reserve and
                           all(load["cross-check"] <= load[m] for m in eligible))
        # A first-pass simplify lot outranks audits, findings and shortening,
        # regardless of the relative audit load. Existing web receipts are never
        # redirected. If the web-only first pass is inaccessible, fall back.
        initial = [t for t in choices["simplify"] if t[2] == "initial"] if (
            requested in ("next", "simplify") and not ticket) else []
        initial_native = [t for t in initial if not web_task(t)]
        shared_choice = None
        reserved_ticket = None
        reserved_choice = None

        def web_claim(choice):
            return (isinstance(choice, tuple) and len(choice) == 3 and choice[0] in options
                    and choice in choices[choice[0]] and web_task(choice))

        web_simplify = "simplify" in options and "simplify" not in eligible
        if not initial_native and (initial or web_simplify) and reserve and not ticket:
            # The web-only share still requires the same reservation service.
            # Keep whatever free web task it binds: dropping it leaves the agent
            # idle and the receipt unused. Do not join again on that receipt.
            reserved_ticket = uuid.uuid5(uuid.NAMESPACE_URL, f"https://github.com/AlexMasmej/code-du-travail/issues/{number}").hex
            reserved_choice = reserve(reserved_ticket, "simplify", False)
            if web_claim(reserved_choice):
                ticket = reserved_ticket
                shared_choice = reserved_choice
        if shared_choice is None and reserved_ticket is None and preferred_cross and not initial and not ticket and eligible:
            # Use the same reservation store as the public link before claiming a web packet.
            reserved_ticket = uuid.uuid5(uuid.NAMESPACE_URL, f"https://github.com/AlexMasmej/code-du-travail/issues/{number}").hex
            reserved_choice = reserve(reserved_ticket, "cross-check", False)
            if reserved_choice in available["cross-check"]:
                ticket = reserved_ticket
                shared_choice = reserved_choice
        if shared_choice:
            mission, unit, basis = shared_choice
        elif initial_native:
            mission, unit, basis = initial_native[0]
        elif ticket or not eligible:
            other_web = [m for m in options if m != "simplify" and choices[m]]
            if reserved_ticket is None:
                if not reserve:
                    continue
                # Ordinary GitHub agents can also use the web pool once their queue is empty.
                ticket = ticket or uuid.uuid5(uuid.NAMESPACE_URL, f"https://github.com/AlexMasmej/code-du-travail/issues/{number}").hex
                choice = reserve(ticket, requested, bool(ticket_match))
            elif reserved_choice is None and not ticket and not eligible and other_web:
                # The simplify join stored nothing. One follow-up on the same
                # token can still claim a different web mission.
                ticket = reserved_ticket
                choice = reserve(ticket, "cross-check" if "cross-check" in other_web else other_web[0], False)
            else:
                continue  # Do not request a second reservation for a receipt already joined.
            if not web_claim(choice):
                continue
            mission, unit, basis = choice
        else:
            mission = "simplify" if "simplify" in eligible else min(eligible, key=lambda m: load[m])
            _, unit, basis = native[mission][0]
        available[mission] = [task for task in available[mission] if task[1] != unit]
        busy.add(owner)
        assigned_units.add((mission, unit))
        load[mission] += 1
        records[number] = dict(owner=issue["user"]["login"], unit=unit, mission=mission, basis=basis,
                               status="active", pr=None, assigned_at=current, expires_at=utc_string(now + LEASE))
        if ticket:
            records[number]["web_ticket"] = ticket
            used_tickets.add(ticket)
    # Keep this operational declaration outside the sealed assignment grant.
    # Missing capability never strands an existing mission or caps a shared account.
    follow_up = ledger.setdefault("follow_up", {})
    for number, record in records.items():
        detail = (follow_up_declaration(open_issues[number], now)
                  if number in open_issues and number not in unavailable_issues else
                  dict(follow_up.get(number) or follow_up_declaration({}, now)))
        if detail.get("until") and detail["until"] <= current:
            detail["status"] = "expired"
        detail["next_action"] = {"active": "submit-and-follow", "review": "follow-current-pr",
                                 "done": "stop-follow-up-and-request-next-if-capable",
                                 "released": "stop-follow-up-and-resolve-or-request-next"}[record["status"]]
        follow_up[number] = detail
    if open_contributions is not None:
        ledger["open_contributions"] = open_contributions


# Tally only calls actually issued by this process. Installation-wide deltas would
# charge concurrent workflows to the wrong job. Never report URLs or user input.
class AssignmentBudgetLow(RuntimeError):
    """Another reconciliation will resume from the committed ledger."""

    def __init__(self, reason, retry_at=None):
        now = int(time.time())
        self.reason = reason
        self.retry_at = max(now + 60, retry_at or 0)
        until = datetime.fromtimestamp(self.retry_at, timezone.utc).isoformat()
        super().__init__(f"{reason} Reprise au plus tôt à {until}.")


def retry_deadline(headers):
    """Respect the provider delay without confusing a secondary limit with the primary reset."""
    now = int(time.time())
    headers = headers or {}
    retry = headers.get("Retry-After", "")
    deadlines = []
    if retry.isdecimal():
        deadlines.append(now + int(retry))
    elif retry:
        try:
            deadlines.append(int(parsedate_to_datetime(retry).timestamp()))
        except (ValueError, TypeError, OverflowError):
            pass
    reset = headers.get("X-RateLimit-Reset", "")
    if headers.get("X-RateLimit-Remaining") == "0" and reset.isdecimal():
        deadlines.append(int(reset))
    return max(now + 60, max(deadlines, default=0))


class AssignmentRateLimit(AssignmentBudgetLow):
    """A confirmed provider limit applies to later workflow runs as well."""

    def __init__(self, headers=None):
        super().__init__("Attribution différée · limite GitHub atteinte.", retry_deadline(headers))


class ApiUsage:
    def __init__(self):
        self.calls = Counter()
        self.remaining = {}

    def report_at_exit(self):
        atexit.register(self.report)

    def observe(self, pool, headers):
        remaining = (headers or {}).get("X-RateLimit-Remaining", "")
        if isinstance(remaining, str) and remaining.isdecimal():
            self.remaining[pool] = remaining

    def report(self):
        line = ("API GitHub (processus) · REST {} · GraphQL {} · sondes de quota {}"
                .format(self.calls["core"], self.calls["graphql"], self.calls["rate_limit"]))
        if self.calls["not_modified"]:
            line += f" · réponses 304 revalidées {self.calls['not_modified']}"
        if self.calls["checkout_blob"]:
            line += f" · blobs Git locaux {self.calls['checkout_blob']}"
        for pool in ("core", "graphql"):
            if pool in self.remaining:
                line += f" · {pool} restant {self.remaining[pool]}"
        print(line)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as out:
                print("\n" + line, file=out)


PULL_FIELDS = """number body state createdAt updatedAt mergedAt
    baseRefName headRefOid author { login __typename }
    changedFiles files(first:1) { nodes { path changeType } pageInfo { hasNextPage } }"""
PULL_PAGE = """query($owner:String!, $name:String!, $states:[PullRequestState!]!, $after:String,
    $order:IssueOrder!) {
  repository(owner:$owner,name:$name) {
    pullRequests(first:100,after:$after,states:$states,orderBy:$order) {
      totalCount
      nodes { """ + PULL_FIELDS + """ } pageInfo { hasNextPage endCursor }
    }
  }
}"""


ISSUE_PAGE = """query($owner:String!, $name:String!, $states:[IssueState!]!, $after:String,
    $order:IssueOrder!) {
  repository(owner:$owner,name:$name) {
    issues(first:100,after:$after,states:$states,orderBy:$order) {
      totalCount
      nodes { number state title body author { login __typename } }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


def actor_login(row):
    actor = row["author"] or {}
    login = actor.get("login", "")
    if actor.get("__typename") == "Bot" and login and not login.endswith("[bot]"):
        login += "[bot]"
    return login


def pull_record(row):
    return {"number": row["number"], "body": row["body"], "state": row["state"].lower(),
            "created_at": row["createdAt"], "updated_at": row["updatedAt"], "merged_at": row["mergedAt"],
            "user": {"login": actor_login(row)}, "base": {"ref": row["baseRefName"]}, "head": {"sha": row["headRefOid"]},
            "changed_files": row["changedFiles"], "files": row["files"]}


class GitHub:
    def __init__(self, repository, token):
        self.owner, self.name = repository.split("/")
        self.usage = ApiUsage()
        self.defer = None
        self.last_headers = {}
        self.base = "https://api.github.com/repos/" + repository
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-du-travail-orchestrator"}

    def call(self, path, method="GET", data=None):
        return self.send(self.base + "/" + path, method, data, "core")

    def check_budget(self):
        pools = self.send("https://api.github.com/rate_limit", "GET", None, "rate_limit")["resources"]
        low = [pool for pool in ("core", "graphql") if pools[pool]["remaining"] <= 150]
        if low:
            self.defer = AssignmentBudgetLow("Attribution différée · réserve " + ", ".join(low) + ".",
                                             max(int(pools[pool]["reset"]) for pool in low))
            raise self.defer

    def send(self, url, method, data, pool):
        if self.defer:
            raise self.defer
        payload = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(url, data=payload, headers=self.headers, method=method)
        self.usage.calls[pool] += 1
        try:
            with urllib.request.urlopen(req, timeout=45) as response:
                self.last_headers = response.headers or {}
                self.usage.observe(pool, response.headers)
                remaining = response.headers.get("X-RateLimit-Remaining", "")
                if pool != "rate_limit" and remaining.isdecimal() and int(remaining) <= 150:
                    reset = response.headers.get("X-RateLimit-Reset", "")
                    # Consume the acknowledged response before suspending any next call.
                    self.defer = AssignmentBudgetLow("Attribution différée · réserve GitHub atteinte.",
                                                     int(reset) if reset.isdecimal() else None)
                return json.load(response)
        except urllib.error.HTTPError as exc:
            self.usage.observe(pool, exc.headers)
            if exc.code not in (403, 429):
                raise
            detail = exc.read(4096) or b""
            headers = exc.headers or {}
            if (exc.code == 429 or headers.get("Retry-After")
                    or headers.get("X-RateLimit-Remaining") == "0"
                    or b"rate limit" in detail.lower()):
                self.defer = AssignmentRateLimit(headers)
                raise self.defer from exc
            # A denied fork permission is not an installation-wide throttle.
            raise urllib.error.HTTPError(exc.url, exc.code, exc.msg, exc.headers, BytesIO(detail)) from exc

    def graph(self, query, *, pin_aliases=(), **variables):
        result = self.send("https://api.github.com/graphql", "POST", {"query": query, "variables":
                           dict(variables, owner=self.owner, name=self.name)}, "graphql")
        if any(error.get("type") == "RATE_LIMITED" or "rate limit" in error.get("message", "").lower()
               for error in result.get("errors", [])):
            self.defer = AssignmentRateLimit(self.last_headers)
            raise self.defer
        repository = (result.get("data") or {}).get("repository")
        if not isinstance(repository, dict):
            raise RuntimeError("Inventaire GraphQL incomplet. Registre conservé.")
        # Only a targeted pin may be unavailable. Require a matching NOT_FOUND
        # for each explicit null. Inventory, nested and mixed errors stay fatal.
        missing = [["repository", key] for key in pin_aliases if key in repository and repository[key] is None]
        for error in result.get("errors", []):
            if error.get("type") != "NOT_FOUND" or error.get("path") not in missing:
                raise RuntimeError("Inventaire GraphQL incomplet. Registre conservé.")
            missing.remove(error["path"])
        if missing:
            raise RuntimeError("PR épinglée sans réponse. Registre conservé.")
        return repository

    def inventory(self, query, field, states):
        # Scan all states in creation order so closing or reopening an item
        # cannot shift later pages. Never persist an incomplete inventory.
        order = {"field": "CREATED_AT", "direction": "ASC"}
        after, seen, numbers, total = None, set(), set(), None
        while True:
            page = self.graph(query, states=states, after=after, order=order)[field]
            count = page.get("totalCount")
            if type(count) is not int or count < 0 or (total is not None and count < total):
                raise ValueError(f"Total incohérent ({field}). Registre conservé.")
            total = count
            nodes = page["nodes"]
            info = page["pageInfo"]
            if not isinstance(nodes, list) or type(info["hasNextPage"]) is not bool:
                raise ValueError(f"Pagination incomplète ({field}). Registre conservé.")
            for row in nodes:
                number = row["number"]
                if type(number) is not int or number <= 0 or number in numbers:
                    raise ValueError(f"Numéro invalide ou répété ({field}). Registre conservé.")
                numbers.add(number)
                if len(numbers) > total or row["state"] not in states:
                    raise ValueError(f"Inventaire incohérent ({field}). Registre conservé.")
                yield row
            if info["hasNextPage"] is False:
                if len(numbers) != total:
                    raise ValueError(f"Inventaire incomplet ({field}). Registre conservé.")
                return
            after = info["endCursor"]
            if not nodes or not isinstance(after, str) or not after or after in seen:
                raise ValueError(f"Pagination incomplète ({field}). Registre conservé.")
            seen.add(after)

    def pull_pages(self):
        for row in self.inventory(PULL_PAGE, "pullRequests", ["OPEN", "CLOSED", "MERGED"]):
            yield pull_record(row)

    def open_issues(self):
        # REST /issues also lists PRs and rejects deep page offsets with 422.
        for row in self.inventory(ISSUE_PAGE, "issues", ["OPEN", "CLOSED"]):
            if row["state"] != "OPEN":
                continue
            login = actor_login(row)
            if not login:
                # GraphQL can omit the author of a deleted account.
                try:
                    issue = self.call(f"issues/{row['number']}")
                except urllib.error.HTTPError as error:
                    headers = {k.lower(): v for k, v in (error.headers or {}).items()}
                    if (error.code not in (404, 410) or "retry-after" in headers
                            or headers.get("x-ratelimit-remaining") == "0"):
                        raise
                    error.close()
                    if error.code == 404:
                        # Keep its place for a Web receipt but never invent an
                        # owner or grant work without a verified identity.
                        yield {"number": row["number"], "title": row["title"], "body": row["body"],
                               "unavailable": True}
                    continue
                if issue["number"] != row["number"] or "pull_request" in issue or not issue["user"]["login"]:
                    raise ValueError("Identité du ticket non vérifiée. Registre conservé.")
                if issue["state"] == "open":
                    yield issue
                continue
            yield {"number": row["number"], "state": "open", "title": row["title"],
                   "body": row["body"], "user": {"login": login}}

    def pinned_pulls(self, numbers):
        numbers = sorted(numbers)
        for start in range(0, len(numbers), 30):
            batch = numbers[start:start + 30]
            if any(type(n) is not int or n <= 0 for n in batch):
                raise ValueError("Numéro épinglé invalide.")
            fields = " ".join(f"p{n}:pullRequest(number:{n}) {{ {PULL_FIELDS} }}" for n in batch)
            rows = self.graph("query($owner:String!, $name:String!) { repository(owner:$owner,name:$name) { "
                              + fields + " } }", pin_aliases=[f"p{n}" for n in batch])
            for n in batch:
                row = rows[f"p{n}"]
                if row is None:
                    continue
                if not row or row["number"] != n:
                    raise ValueError("PR épinglée indisponible. Registre conservé.")
                yield pull_record(row)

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
        pinned = {r["pr"] for r in pending if r["pr"] is not None}
        # A PR may close before it is pinned. Keep recent closures (back to the
        # oldest unsubmitted assignment), and always keep pinned PRs.
        cutoff = min([utc_string(now - timedelta(hours=1))] +
                     [r["assigned_at"] for r in pending if not r["pr"]])
        for pr in self.pull_pages():
            number = pr["number"]
            if (pr["state"] == "open" or number in pinned
                    or (pending and pr["updated_at"] >= cutoff)):
                yield pr
            pinned.discard(number)
        yield from self.pinned_pulls(pinned)

    def open_contributions(self, pulls, default_branch, previous, now):
        """Publish complete open-PR occupancy separately from assignment authority.

        Ordinary one-file submissions use the file evidence already read by the
        paginated inventory. Only larger/renamed diffs need an immutable comparison,
        cached by both head and the actual base tip. An incomplete read aborts the
        pass before any assignment or ledger write.
        """
        entries, cache, base = [], {}, None
        previous_cache = (previous.get("file_cache", {}) if isinstance(previous, dict)
                          and previous.get("schema") == 1 and previous.get("complete") is True else {})
        if not isinstance(previous_cache, dict):
            previous_cache = {}
        seen = set()
        for pr in pulls:
            if pr["state"] != "open" or pr["base"]["ref"] != default_branch:
                continue
            number, head, owner = pr["number"], pr["head"]["sha"], pr["user"]["login"]
            if (type(number) is not int or number <= 0 or number in seen
                    or not isinstance(head, str) or not re.fullmatch(r"[a-f0-9]{40}", head)
                    or not isinstance(owner, str) or not owner):
                raise ValueError("Inventaire des PR ouvertes ambigu. Registre conservé.")
            seen.add(number)
            files, count = pr.get("files"), pr.get("changed_files")
            if (type(count) is not int or not 0 <= count <= 300 or not isinstance(files, dict)
                    or not isinstance(files.get("nodes"), list)
                    or type(files.get("pageInfo", {}).get("hasNextPage")) is not bool):
                raise ValueError("Diff des PR ouvertes incomplet. Registre conservé.")
            nodes, more = files["nodes"], files["pageInfo"]["hasNextPage"]
            if (len(nodes) > count or len(nodes) > 1 or (not more and len(nodes) != count)
                    or (more and len(nodes) >= count)
                    or any(not isinstance(n, dict) or not isinstance(n.get("path"), str)
                           or not isinstance(n.get("changeType"), str) for n in nodes)):
                raise ValueError("Diff des PR ouvertes incohérent. Registre conservé.")
            if more or any(n["changeType"] == "RENAMED" for n in nodes):
                if base is None:
                    base = self.call("git/ref/heads/" + urllib.parse.quote(default_branch, safe=""))["object"]["sha"]
                    if not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}", base):
                        raise ValueError("Base de l'inventaire invalide. Registre conservé.")
                saved = previous_cache.get(str(number))
                if (isinstance(saved, dict) and saved.get("head") == head and saved.get("base") == base
                        and saved.get("changed_files") == count and isinstance(saved.get("files"), list)):
                    full = saved["files"]
                else:
                    comparison = self.call(f"compare/{base}...{head}?per_page=1")
                    if (comparison.get("base_commit", {}).get("sha") != base
                            or not re.fullmatch(r"[a-f0-9]{40}", comparison.get("merge_base_commit", {}).get("sha", ""))):
                        raise ValueError("Comparaison des PR ouvertes non liée. Registre conservé.")
                    full = comparison.get("files")
                if (not isinstance(full, list) or len(full) != count
                        or any(not isinstance(row, dict) or not isinstance(row.get("filename"), str)
                               or row.get("status") not in ("added", "modified", "removed", "renamed", "copied", "changed", "unchanged")
                               or (row.get("status") == "renamed" and not isinstance(row.get("previous_filename"), str))
                               for row in full)
                        or len({row["filename"] for row in full}) != count):
                    raise ValueError("Comparaison des PR ouvertes tronquée. Registre conservé.")
                # Persist only paths and bindings, not patches or executable data.
                clean = [{k: row[k] for k in ("filename", "status", "previous_filename") if k in row} for row in full]
                cache[str(number)] = {"head": head, "base": base, "changed_files": count, "files": clean}
                paths = {path for row in clean for path in (row["filename"], row.get("previous_filename")) if path is not None}
            else:
                paths = {n["path"] for n in nodes}
            if any(not path or any(part in ("", ".", "..") for part in path.split("/")) for path in paths):
                raise ValueError("Chemin de PR ouverte invalide. Registre conservé.")
            for path in sorted(paths):
                match = CONTRIBUTION_FILE.fullmatch(path)
                if match:
                    entries.append(dict(pr=number, head=head, owner=owner, mission=match[1], unit=match[2]))
        return {"schema": 1, "observed_at": utc_string(now), "complete": True,
                "entries": sorted(entries, key=lambda r: (r["pr"], r["mission"], r["unit"])), "file_cache": cache}

    def file_matches(self, pr, record):
        expected = f"contributions/{record['mission']}/{record['unit']}.json"
        files = pr["files"]
        if files is None:
            raise ValueError("Liste des fichiers indisponible. Registre conservé.")
        nodes = files["nodes"]
        if type(pr["changed_files"]) is not int or pr["changed_files"] < 0:
            raise ValueError("Nombre de fichiers indisponible.")
        if pr["changed_files"] != 1:
            return False
        if len(nodes) != 1 or files["pageInfo"]["hasNextPage"] is not False:
            raise ValueError("Diff GraphQL incohérent. Registre conservé.")
        return (nodes[0]["path"] == expected
                and nodes[0]["changeType"] in ("ADDED", "MODIFIED"))

    def failed_review_expired(self, pr, now):
        cutoff = utc_string(now - LEASE)
        if not valid_utc(pr.get("updated_at")) or pr["updated_at"] > cutoff:
            return False
        # A slow first review must never forfeit a timely submission. Reclaim only after a failure
        # issued by the project's gate, followed by two full days with no update or new verdict.
        # The combined /status view omits `creator`; /statuses lists it, newest first (issue #1696).
        statuses = self.call(f"commits/{pr['head']['sha']}/statuses?per_page=100")
        latest = next((s for s in statuses if s.get("context") == "orchestrateur/revue"), None)
        return bool(latest and latest.get("state") == "failure" and valid_utc(latest.get("updated_at")) and latest["updated_at"] <= cutoff
                    and (latest.get("creator") or {}).get("login") == "github-actions[bot]")

    def notify(self, number, record, follow_up=None):
        marker = f"<!-- assignment:{number}:{record['status']} -->"
        comments = self.pages(f"issues/{number}/comments")
        delivered = any(c["user"]["login"] == "github-actions[bot]" and marker in (c["body"] or "")
                        for c in comments)
        mission, unit = record["mission"], record["unit"]
        if record["status"] == "active":
            source = (f"Exécuter `python3 scripts/cross_check.py {unit}` depuis main pour lire les questions et les sources de chaque lot"
                      if mission == "cross-check" else f"Lire `corpus/articles/{unit}.json`")
            if mission == "simplify" and record.get("basis", "").startswith("shorten-"):
                source += (f" et `contributions/simplify/{unit}.json` sur main. **V2** · "
                           f"Avant de rédiger, vérifier cette attribution dans le registre ou avec "
                           f"`python3 scripts/dispatch.py --check-start {number} {unit}` depuis main. "
                           "Raccourcir la fiche intégrée "
                           "à droit constant. Conserver les notes, les renvois et les rectifications acquises. "
                           "Regrouper les règles communes sans étendre les délais ou exceptions propres à chaque article. "
                           "Vérifier les renvois entrants et sortants, même hors lot. Voir la méthode dans `AGENT.md`. "
                           "Dans la PR, comparer corpus, fiche intégrée et proposition sur un cas courant et un cas limite. "
                           "Indiquer le nombre de mots avant et après, notes comprises")
            message = (f"**Lot attribué** à @{record['owner']} · `{mission}` · `{unit}`.\n\n"
                       f"{source}. Suivre `docs/review.md`. Remettre "
                       f"`contributions/{mission}/{unit}.json` dans une PR vers la branche principale. "
                       f"Ajouter une ligne `Closes #{number}` dans sa description.\n\n"
                       f"Échéance de dépôt, en UTC · {record['expires_at']}.")
            if record.get("recovery_of"):
                message += (f"\n\n**Reprise de #{record['recovery_of']}.** Le lot et sa base sont conservés. "
                            f"Après avoir vérifié cette nouvelle attribution dans le registre, ferme l’ancienne PR "
                            f"#{record['recovery_pr']} sans perdre sa branche, puis ouvre une nouvelle PR avec "
                            f"`Closes #{number}`. Ne rouvre pas l’ancienne PR ; sa date ne change pas. "
                            "La nouvelle PR suit tous les contrôles habituels.")
            if not follow_up or follow_up["status"] in ("needs-setup", "expired"):
                message += ("\n\n**Suivi à préparer.** Vérifier l’écriture dans le fork et déclarer le mode de suivi "
                            "dans cette demande selon AGENT.md. Sans suivi durable, remettre au participant "
                            "un lien de reprise et convenir du relais manuel. L’attribution reste disponible.")
            else:
                message += (f"\n\nSuivi déclaré · `{follow_up['mode']}` jusqu’au {follow_up['until']}. "
                            "Cette déclaration ne vérifie pas l’installation ni l’exécution d’une tâche de suivi.")
        elif record["status"] == "released":
            message = (f"**Attribution remplacée** · la reprise du titulaire est enregistrée dans #{record['replaced_by']}. "
                       "Conserver la branche. Aucune PR n'est automatiquement fermée ni approuvée."
                       if record.get("replaced_by") else
                       f"**Lot libéré** · {record['reason']}. Pour obtenir un autre lot, ouvrir une nouvelle demande.")
        else:
            return
        if not delivered:
            self.call(f"issues/{number}/comments", "POST", {"body": message + "\n\n" + marker})
            # Leave time between content-generating requests when many agents join together.
            time.sleep(1)
        if record["status"] == "released" and record["reason"] != "demande fermée":
            self.call(f"issues/{number}", "PATCH", {"state": "closed", "state_reason": "not_planned"})
            time.sleep(1)


def pending_notifications(records):
    """Send initial-pass grants ahead of the audit backlog; preserve other FIFO order."""
    outstanding = [(number, record) for number, record in records.items()
                   if record["status"] in ("active", "released") and record.get("notified") != record["status"]]
    return sorted(outstanding, key=lambda pair: not (
        pair[1]["status"] == "active" and pair[1]["mission"] == "simplify" and pair[1]["basis"] == "initial"))


def run_once(api, default_branch, root):
    units = json.loads((root / "corpus/units.json").read_text())
    if not isinstance(units, list) or len({u["id"] for u in units}) != len(units):
        raise ValueError("Invalid corpus/units.json")
    tasks = unit_tasks(units, root)
    api.ensure_branch(default_branch)
    ledger, sha = api.load()
    before = copy.deepcopy(ledger)
    issues = list(api.open_issues())
    now = datetime.now(timezone.utc)
    pulls = list(api.relevant_pulls(ledger["assignments"], now))
    hidden_pins = {r["pr"] for r in ledger["assignments"].values()
                   if r["status"] in ("active", "review") and r["pr"] is not None}
    hidden_pins.difference_update(pr["number"] for pr in pulls)
    unavailable_issues = {str(item["number"]) for item in issues if item.get("unavailable")}
    # Recheck missing active tickets directly in case they reopened during the scan.
    observed = {str(item["number"]) for item in issues}
    for number, record in ledger["assignments"].items():
        if record["status"] in ("active", "review") and number not in observed:
            # No ticket read can resolve a hidden pin. Avoid one REST call per PR.
            if record["pr"] in hidden_pins:
                continue
            try:
                direct = api.call(f"issues/{number}")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    unavailable_issues.add(number)
                elif exc.code != 410:
                    raise
                continue
            if direct["state"] == "open":
                issues.append(direct)
    if hidden_pins or unavailable_issues:
        print(f"PR épinglées indisponibles · {len(hidden_pins)} · tickets introuvables · {len(unavailable_issues)}")
    open_contributions = api.open_contributions(pulls, default_branch, ledger.get("open_contributions"), now)
    reconcile(ledger, issues, pulls, tasks, now, default_branch,
              api.file_matches, api.failed_review_expired, reservation_for_pass(),
              open_contributions=open_contributions, unavailable_issues=unavailable_issues)
    # Commit assignments before notifying anyone. If the action fails, the next run resumes here.
    if ledger != before or sha is None:
        sha = api.save(ledger, sha, "Synchroniser les lots de travail")
    outstanding = pending_notifications(ledger["assignments"])
    if outstanding:
        # Checkpoint in batches so that interrupted deliveries need few API reads on replay.
        for index, (number, record) in enumerate(outstanding, start=1):
            try:
                api.notify(number, record, ledger["follow_up"].get(number))
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 410):
                    raise
                # An issue can be deleted/transferred. Never stall other agents on its receipt.
                record["notification_unavailable"] = True
            record["notified"] = record["status"]
            if index % 25 == 0 or index == len(outstanding):
                sha = api.save(ledger, sha, "Confirmer les notifications aux agents")
    print(f"{len(ledger['assignments'])} demandes attribuées au total.")


def load_backoff():
    checkpoint = Path(os.environ["DISPATCH_STATE"])
    previous = checkpoint.read_text(encoding="utf8") if checkpoint.exists() else "{}"
    state = json.loads(previous)
    if (not isinstance(state, dict) or (state and (type(state.get("version")) is not int or state["version"] != 1))
            or type(state.get("retry_at", 0)) is not int or state.get("retry_at", 0) < 0
            or type(state.get("throttle_count", 0)) is not int or not 0 <= state.get("throttle_count", 0) <= 7):
        raise ValueError("Délai d'attribution enregistré invalide. Aucun appel GitHub effectué.")
    return checkpoint, previous, state


def check_backoff():
    _, _, state = load_backoff()
    ready = state.get("retry_at", 0) <= time.time()
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf8") as output:
            output.write(f"ready={str(ready).lower()}\n")
    if not ready:
        until = datetime.fromtimestamp(state["retry_at"], timezone.utc).isoformat()
        print(f"Attribution différée · délai enregistré jusqu'à {until}.")
    return ready


def run():
    checkpoint, previous, state = load_backoff()
    if state.get("retry_at", 0) > time.time():
        until = datetime.fromtimestamp(state["retry_at"], timezone.utc).isoformat()
        print(f"Attribution différée · délai enregistré jusqu'à {until}.")
        return  # Including the quota probe: no GitHub request before the provider deadline.

    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    api.usage.report_at_exit()
    try:
        for attempt in range(3):
            try:
                api.check_budget()
                run_once(api, os.environ["DEFAULT_BRANCH"], REPOSITORY)
                if api.defer:
                    raise api.defer  # Persist reserve exhaustion even after the final acknowledged write.
                state = {"version": 1}
                return
            except AssignmentBudgetLow as exc:
                api.defer = exc
                return
            except urllib.error.HTTPError as exc:
                transient = exc.code in (409, 500, 502, 503, 504)
                if not transient or attempt == 2:
                    raise
                delay = int((exc.headers or {}).get("Retry-After", 2 ** (attempt + 1)))
                if delay > 60:
                    raise
                # Restart from the committed ledger, including after an ambiguous write outcome.
                time.sleep(max(1, delay))
    finally:
        # Saving uses the workflow cache transport, never an API call during the provider delay.
        if api.defer:
            state["version"] = 1
            deadline = api.defer.retry_at
            if isinstance(api.defer, AssignmentRateLimit):
                count = min(state.get("throttle_count", 0) + 1, 7)
                state["throttle_count"] = count
                deadline = max(deadline, int(time.time()) + min(60 * 2 ** (count - 1), 3600))
            state["retry_at"] = max(state.get("retry_at", 0), deadline)
            until = datetime.fromtimestamp(state["retry_at"], timezone.utc).isoformat()
            print(f"{api.defer.reason} Reprise au plus tôt à {until}.")
        updated = json.dumps(state, sort_keys=True)
        if updated != previous:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            temporary = checkpoint.with_suffix(".tmp")
            temporary.write_text(updated, encoding="utf8")
            temporary.replace(checkpoint)
            if os.environ.get("GITHUB_OUTPUT"):
                with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf8") as output:
                    output.write("checkpoint=changed\n")


def check_shortening_start(ledger, login, ticket, unit, draft, now):
    """Check one GitHub grant for a new V2 draft. Never select, claim or release a lot."""
    index = ledger.get("open_contributions") or {}
    entries = index.get("entries")
    if (ledger.get("version") != 1 or index.get("schema") != 1
            or index.get("complete") is not True or not isinstance(entries, list)):
        raise ValueError("Registre ou inventaire des PR incomplet.")
    # Same windows as api/mission.mjs. A notification alone can update the ledger.
    for stamp in (ledger.get("updated_at"), index.get("observed_at")):
        if not valid_utc(stamp) or not utc_string(now - timedelta(minutes=30)) <= stamp <= utc_string(now + timedelta(minutes=1)):
            raise ValueError("Registre ou inventaire des PR à actualiser.")
    title = REQUEST_TITLE.fullmatch((ticket.get("title") or "").strip())
    if (not login or ticket.get("state") != "open" or "pull_request" in ticket
            or not title or title[1].lower() not in ("next", "simplify")
            or ticket["user"]["login"].casefold() != login.casefold()):
        raise ValueError("Demande de simplification ouverte à ton nom requise.")
    records = ledger["assignments"]
    grant = records.get(str(ticket["number"]))
    if (not grant or grant.get("status") != "active" or grant["pr"] is not None
            or grant["owner"].casefold() != login.casefold() or grant["mission"] != "simplify"
            or grant["unit"] != unit or not valid_utc(grant["assigned_at"]) or not valid_utc(grant["expires_at"])
            or not grant["assigned_at"] <= utc_string(now) < grant["expires_at"]):
        raise ValueError("Aucune attribution active pour cette demande, ce compte et ce lot.")
    if (draft.get("mission") != "simplify" or draft.get("unit") != unit or not draft.get("sections")
            or grant["basis"] != "shorten-" + digest(draft["sections"])):
        raise ValueError("Le tour attribué ne correspond pas à la fiche intégrée sur main.")
    if any(other is not grant and other["status"] in ("active", "review")
           and other["mission"] == "simplify" and other["unit"] == unit for other in records.values()):
        raise ValueError("Une autre attribution occupe déjà ce lot.")
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get("mission") not in MISSIONS
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", entry.get("unit") or "")
                or type(entry.get("pr")) is not int or entry["pr"] <= 0
                or not re.fullmatch(r"[a-f0-9]{40}", entry.get("head") or "") or not entry.get("owner")):
            raise ValueError("Inventaire des PR invalide.")
        if entry["mission"] == "simplify" and entry["unit"] == unit:
            raise ValueError("Une PR de simplification est déjà ouverte pour ce lot.")
    return grant["basis"]


def check_start(number, unit):
    """Use the contributor's gh login and the upstream repository, never a fork or a local cache."""
    def get(path, raw=False):
        headers = ["-H", "Accept: application/vnd.github.raw+json"] if raw else []
        result = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "GET", *headers, path],
                                capture_output=True, timeout=45, check=True)
        return json.loads(result.stdout)

    upstream = "repos/AlexMasmej/code-du-travail/"
    login = get("user")["login"]
    ticket = get(upstream + "issues/" + number)
    if ticket["number"] != int(number) or ticket["url"] != "https://api.github.com/" + upstream + "issues/" + number:
        raise ValueError("Demande GitHub déplacée ou incorrecte.")
    draft = get(upstream + f"contents/contributions/simplify/{unit}.json?ref=main", raw=True)
    ledger = get(upstream + f"contents/{REGISTRY_FILE}?ref={REGISTRY_BRANCH}", raw=True)
    basis = check_shortening_start(ledger, login, ticket, unit, draft, datetime.now(timezone.utc))
    print(f"Attribution vérifiée · #{number} · @{login} · {unit} · {basis}")


def main(args):
    if not args:
        run()
    elif args == ["--check-backoff"]:
        check_backoff()
    elif (len(args) == 3 and args[0] == "--check-start" and re.fullmatch(r"[1-9][0-9]*", args[1])
          and re.fullmatch(r"lot-[0-9]{12}", args[2])):
        try:
            check_start(args[1], args[2])
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
            raise SystemExit("Vérification indisponible. Attendre la confirmation avant de rédiger.") from None
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    else:
        raise SystemExit("Usage : dispatch.py [--check-backoff | --check-start NUMÉRO LOT]")


if __name__ == "__main__":
    main(sys.argv[1:])
