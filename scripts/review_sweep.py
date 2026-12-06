"""Reconcile open PRs from trusted GitHub metadata. Only the reviewer can issue a verdict."""
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from validate_contribution import PATH as CONTRIBUTION_PATH

from orchestrator_gate import (
    ADMIN_CLASSIFICATION, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE, ADMIN_WAITING_TESTS, GitHub, GitHubRateLimit, SHA, WEBSITE_STATUS,
    ADMIN_WORKFLOW, CORRECTED_REVIEW, OWNER_APPROVED, admin_runs, admin_status, admin_title, all_comments, base_tip, bound_gate_run, corrected_head, live_pr,
    owner_website_change, pr_number, project_admin_route, verified_owner_pr,
)


# Queue records and targeted merge candidates have the same shape. These fields are only
# scheduling hints: the gate and the merge worker independently verify the live GitHub state.
FIELDS = """number title state baseRefName createdAt updatedAt isDraft headRefOid baseRefOid mergeStateStatus changedFiles
    files(first:1) { nodes { path changeType } pageInfo { hasNextPage } }
    author { login } headRepository { nameWithOwner }
    commits(last:1) { nodes { commit { oid status { context(name:"orchestrateur/revue") {
      state updatedAt description targetUrl creator { login __typename }
    } } } } }
    comments(last:12) { pageInfo { hasPreviousPage } nodes {
      body createdAt updatedAt author { login __typename }
    } }"""
PAGE = """query($owner:String!, $name:String!, $branch:String!, $after:String,
                $order:IssueOrder!, $limit:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequests(states:OPEN, baseRefName:$branch, first:$limit, after:$after, orderBy:$order) {
      pageInfo { hasNextPage }
      edges { cursor node { """ + FIELDS + """ } }
    }
  }
}"""
ONE = """query($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) { pullRequest(number:$number) { """ + FIELDS + """ } }
}"""
# Four candidates bound the total number of repairs per inspection, even on a cold start.
RECENT_LIMIT = 2
CURSOR_LIMIT = 2
DISPATCH_TTL = 30 * 60
SIGNAL_LIFETIME = timedelta(seconds=120)
SIGNAL_DELIVERY = timedelta(seconds=15)
HEARTBEAT_MAX_AGE = 5 * 60
QUOTA_RESERVE = 150
# Background reconciliation leaves this smaller band for admitting one already
# accepted exact pair. The existing worker still verifies proof and protection.
CRITICAL_RESERVE = 100
MARKER = "<!-- file-revue:{head}:{base} -->"
BOT = "github-actions[bot]"
NATIVE_REQUEST = "@codex review"
# GitHub's secondary rate limits apply to generated content. Prior passes are persisted as
# markers on the PR, so unattended work continues in arrival order on the following sweep.
MAX_REMINDERS = 24
REVIEW_OVERDUE = timedelta(hours=1)
WORKLIST_RETENTION = timedelta(hours=24)
WORKLIST_LIMIT = 200
REQUEST_MARKER = re.compile(r"<!-- file-revue:(" + SHA + r"):(" + SHA + r") -->")


REVIEWER_LEASE_BRANCH = "review-control"
REVIEWER_LEASE_PATH = "queue/reviewer-lease.json"
REVIEWER_LEASE_REPOSITORY = "AlexMasmej/code-du-travail"
REVIEWER_LEASE_MAX_TTL = 20 * 60
REVIEWER_LEASE_MIN_TTL = 3 * 60
REVIEWER_LEASE_CLOCK_SKEW = 30
REVIEWER_LEASE_PUBLISH_MARGIN = 2 * 60
REVIEWER_LEASE_CHECK_AGE = 30
REVIEWER_LEASE_MAX_GENERATION = 2**53 - 1


def reviewer_lease_time(value):
    """Strict UTC timestamps make the connector's clock explicit; never read a local clock."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise ValueError("Horodatage du bail invalide : UTC à la seconde requis.")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def reviewer_lease_identity(run_id, nonce):
    if (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", run_id)
            or not isinstance(nonce, str) or not re.fullmatch(r"[a-f0-9]{32}", nonce)):
        raise ValueError("Identité du passage ou nonce du bail invalide.")


def reviewer_lease_validate(state, now):
    """Malformed/unknown state fails closed; a missing file is never an available lease."""
    if (not isinstance(state, dict) or set(state) != {"schema", "generation", "holder", "updated_at"}
            or type(state["schema"]) is not int or state["schema"] != 1
            or type(state["generation"]) is not int
            or not 0 <= state["generation"] <= REVIEWER_LEASE_MAX_GENERATION):
        raise ValueError("Document de coordination invalide.")
    updated = reviewer_lease_time(state["updated_at"])
    if updated > now + timedelta(seconds=REVIEWER_LEASE_CLOCK_SKEW):
        raise ValueError("Horloge du bail trop avancée.")
    holder = state["holder"]
    if holder is not None:
        if (not isinstance(holder, dict) or set(holder) != {
                "run_id", "nonce", "acquired_at", "renewed_at", "expires_at"} or state["generation"] == 0):
            raise ValueError("Détenteur du bail invalide.")
        reviewer_lease_identity(holder["run_id"], holder["nonce"])
        acquired, renewed, expires = (reviewer_lease_time(holder[k]) for k in
                                      ("acquired_at", "renewed_at", "expires_at"))
        if (acquired > renewed or renewed != updated
                or not REVIEWER_LEASE_MIN_TTL <= (expires - renewed).total_seconds() <= REVIEWER_LEASE_MAX_TTL):
            raise ValueError("Chronologie ou durée du bail invalide.")


def reviewer_lease_transition(request):
    """Plan a CAS or check from data only. No I/O, verdict authority, or remote write.

    The adapter must use a fresh Contents read and confirm every write. A successful
    plan is not an acquired lease. GitHub comments have no server-side fencing.
    """
    if not isinstance(request, dict):
        raise ValueError("Requête de coordination invalide.")
    operation = request.get("operation")
    if not isinstance(operation, str):
        raise ValueError("Opération de coordination invalide.")
    now = reviewer_lease_time(request.get("now"))
    binding = {"repository": REVIEWER_LEASE_REPOSITORY,
               "branch": REVIEWER_LEASE_BRANCH, "path": REVIEWER_LEASE_PATH}
    stamp = lambda value: value.isoformat(timespec="seconds").replace("+00:00", "Z")
    def document(state):
        return json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if operation == "seed":
        if set(request) != {"operation", "now"}:
            raise ValueError("Amorçage du bail invalide.")
        state = {"schema": 1, "generation": 0, "holder": None, "updated_at": stamp(now)}
        return {**binding, "action": "seed", "state": state, "content": document(state), "can_publish": False}
    required = {"operation", "state", "sha", "run_id", "nonce", "now"}
    optional = {"ttl_seconds"} if operation in {"acquire", "renew"} else (
        {"expected_generation"} if operation == "check" else set())
    if (operation not in {"acquire", "renew", "release", "check"}
            or not required <= set(request) or set(request) - required - optional
            or not isinstance(request["sha"], str) or not re.fullmatch(SHA, request["sha"])):
        raise ValueError("Opération ou SHA de coordination invalide.")
    state, run_id, nonce = request["state"], request["run_id"], request["nonce"]
    reviewer_lease_identity(run_id, nonce)
    reviewer_lease_validate(state, now)
    generation, holder = state["generation"], state["holder"]
    own = holder is not None and holder["run_id"] == run_id and holder["nonce"] == nonce
    expires = reviewer_lease_time(holder["expires_at"]) if holder else None
    updated = reviewer_lease_time(state["updated_at"])
    def decline(reason, retry_at=None):
        result = {**binding, "action": "stop", "reason": reason,
                  "generation": generation, "can_publish": False}
        if retry_at is not None:
            result["retry_at"] = stamp(retry_at)
        return result
    ttl = request.get("ttl_seconds", REVIEWER_LEASE_MAX_TTL)
    if type(ttl) is not int or not REVIEWER_LEASE_MIN_TTL <= ttl <= REVIEWER_LEASE_MAX_TTL:
        raise ValueError("Durée du bail hors limites.")
    if operation == "acquire":
        if holder is not None:
            if now < expires + timedelta(seconds=REVIEWER_LEASE_CLOCK_SKEW):
                return decline("held", expires + timedelta(seconds=REVIEWER_LEASE_CLOCK_SKEW))
            if holder["nonce"] == nonce:
                return decline("fresh-nonce-required")
    else:
        if not own:
            return decline("not-holder")
        if now >= expires - timedelta(seconds=REVIEWER_LEASE_CLOCK_SKEW):
            return decline("expired-or-uncertain")
    if now < updated:
        return decline("clock-regressed")
    if operation == "check":
        expected = request.get("expected_generation")
        if type(expected) is not int or expected != generation:
            return decline("generation-changed")
        margin = REVIEWER_LEASE_PUBLISH_MARGIN + REVIEWER_LEASE_CLOCK_SKEW
        if ((now - updated).total_seconds() >= REVIEWER_LEASE_CHECK_AGE
                or (expires - now).total_seconds() <= margin):
            return decline("renew-required")
        return {**binding, "action": "checked", "can_publish": True, "generation": generation,
                "checked_at": stamp(now), "recheck_by": stamp(min(
                    updated + timedelta(seconds=REVIEWER_LEASE_CHECK_AGE),
                    expires - timedelta(seconds=margin)))}
    if generation == REVIEWER_LEASE_MAX_GENERATION:
        raise ValueError("Génération du bail épuisée.")
    next_holder = None if operation == "release" else {
        "run_id": run_id, "nonce": nonce,
        "acquired_at": holder["acquired_at"] if operation == "renew" else stamp(now),
        "renewed_at": stamp(now), "expires_at": stamp(now + timedelta(seconds=ttl))}
    next_state = {"schema": 1, "generation": generation + 1,
                  "holder": next_holder, "updated_at": stamp(now)}
    return {**binding, "action": "write", "expected_sha": request["sha"], "state": next_state,
            "content": document(next_state), "can_publish": False}


def reviewer_lease_json(raw):
    """Strict stdin/stdout adapter for a trusted connector; still performs no I/O."""
    if not isinstance(raw, str) or len(raw) > 16384:
        raise ValueError("Requête de coordination trop volumineuse.")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Clé JSON dupliquée dans le bail.")
            result[key] = value
        return result
    def constant(value):
        raise ValueError("Constante JSON non autorisée.")
    request = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    return json.dumps(reviewer_lease_transition(request), ensure_ascii=False, sort_keys=True)


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def login(actor):
    actor = actor or {}
    name = actor.get("login", "")
    if actor.get("__typename") == "Bot" and not name.endswith("[bot]"):
        return name + "[bot]"
    return name


def queue_page(api, repository, branch, after, order, limit):
    owner, name = repository.split("/")
    variables = {"owner": owner, "name": name, "branch": branch, "after": after, "order": order, "limit": limit}
    return api.graphql(PAGE, variables)["data"]["repository"]["pullRequests"]


def pull_requests(repository, branch):
    """Legacy iterator for the standalone refresh helper. The scheduled sweep is bounded."""
    owner, name = repository.split("/")
    variables = {"owner": owner, "name": name, "branch": branch, "after": None,
                 "limit": 25, "order": {"field": "CREATED_AT", "direction": "ASC"}}
    query = PAGE.replace("pageInfo { hasNextPage }", "pageInfo { hasNextPage endCursor }").replace(
        "edges { cursor node { " + FIELDS + " } }", "nodes { " + FIELDS + " }")
    while True:
        response = subprocess.check_output(["gh", "api", "graphql", "--input", "-"],
            input=json.dumps({"query": query, "variables": variables}), text=True)
        data = json.loads(response)
        if data.get("errors"):
            raise RuntimeError("GitHub n’a pas pu lire les demandes.")
        page = data["data"]["repository"]["pullRequests"]
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        variables["after"] = page["pageInfo"]["endCursor"]



def single_filing(pr):
    # Only rule OUT privileged classifications. GraphQL file metadata never
    # grants an owner route, supplies a verdict or authorizes a write.
    conn = pr.get("files") or {}
    nodes = conn.get("nodes") or []
    return (type(pr.get("changedFiles")) is int and pr["changedFiles"] == 1 and conn.get("pageInfo", {}).get("hasNextPage") is False
            and len(nodes) == 1 and isinstance(nodes[0], dict)
            and nodes[0].get("changeType") in ("ADDED", "MODIFIED")
            and bool(CONTRIBUTION_PATH.fullmatch(nodes[0].get("path") or "")))


FILING = """query($owner:String!, $name:String!, $branch:String!, $number:Int!) {
  repository(owner:$owner, name:$name) {
    databaseId ref(qualifiedName:$branch) {target {oid}}
    pullRequest(number:$number) {number state isDraft baseRefName headRefOid
      headRepository {databaseId}
      changedFiles files(first:1) {nodes {path changeType} pageInfo {hasNextPage}}
    }
  }
}"""


def filing_signal(api, repo, branch, event):
    # The event supplies identity hints only. Resolve scope, head and live base
    # in one read. Fork PRs may retain the base SHA from when they were opened.
    target = event.get("repository") or {}
    pr = event.get("pull_request") or {}
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    number = event.get("number")
    source_id = (head.get("repo") or {}).get("id")
    if (event.get("action") not in {"opened", "reopened", "synchronize", "ready_for_review", "edited"}
            or type(number) is not int or number <= 0 or number != pr.get("number")
            or type(source_id) is not int or source_id <= 0 or not re.fullmatch(SHA, head.get("sha") or "")
            or target.get("id") != 1483092486 or target.get("full_name") != repo
            or target.get("default_branch") != branch or base.get("ref") != branch
            or (base.get("repo") or {}).get("id") != target["id"] or pr.get("draft") is not False
            or (event.get("sender") or {}).get("id") == 41898282):
        return None
    owner, name = repo.split("/")
    response = api.graphql(FILING, {"owner": owner, "name": name, "number": number,
                                    "branch": "refs/heads/" + branch})
    if response.get("errors"):
        return None
    live = (response.get("data") or {}).get("repository") or {}
    row = live.get("pullRequest") or {}
    tip = ((live.get("ref") or {}).get("target") or {}).get("oid")
    if (live.get("databaseId") != target["id"] or not re.fullmatch(SHA, tip or "")
            or row.get("number") != number or row.get("headRefOid") != head["sha"]
            or (row.get("headRepository") or {}).get("databaseId") != source_id
            or row.get("state") != "OPEN" or row.get("isDraft") is not False
            or row.get("baseRefName") != branch or not single_filing(row)):
        return None
    return number, head["sha"], tip


def observation(pr, base):
    # Include the actual gate and visible comment bodies/edits, even if a commit
    # status changes without a corresponding PR updatedAt change.
    return hashlib.sha256(json.dumps([base, pr], sort_keys=True).encode()).hexdigest()


def candidates(api, repository, branch, state, base, *, recent_limit=RECENT_LIMIT, skip=()):
    """Prioritize recent changes and always advance an independent creation-order cursor."""
    seen = {str(number) for number in skip}
    recent = {}
    for priority in (True, False):
        if priority and not recent_limit:
            continue
        order = {"field": "UPDATED_AT" if priority else "CREATED_AT", "direction": "DESC" if priority else "ASC"}
        page = queue_page(api, repository, branch, None if priority else state.get("cursor"), order,
                          recent_limit if priority else CURSOR_LIMIT)
        for edge in page["edges"]:
            pr = edge["node"]
            number = str(pr_number(pr["number"]))
            revision = observation(pr, base)
            quiet = state.get("quiet", {}).get(number, {})
            unchanged = quiet.get("revision") == revision and quiet.get("until", 0) > time.time()
            if priority:
                if not unchanged and number not in seen and state.get("recent", {}).get(number) != revision:
                    yield pr
                    seen.add(number)
                recent[number] = revision
            else:
                if not unchanged and number not in seen:
                    yield pr
                # Do not skip a row that raised a quota exception inside the caller.
                state["cursor"] = edge["cursor"]
        if priority:
            state["recent"] = recent
        elif not page["pageInfo"]["hasNextPage"]:
            state["cursor"] = None


def dispatch(api, workflow, branch, inputs, *, legacy_repository=None):
    if legacy_repository:
        args = ["gh", "workflow", "run", workflow, "--repo", legacy_repository, "--ref", branch]
        for name, value in inputs.items():
            args.extend(["-f", f"{name}={value}"])
        subprocess.run(args, check=True)
        return
    api.request(f"actions/workflows/{workflow}/dispatches", {"ref": branch, "inputs": inputs})


def admitted(state, workflow, number, pair, now):
    prior = state.get("dispatches", {}).get(f"{workflow}:{number}")
    return bool(prior and prior["pair"] == pair and prior["expires"] > now)


def failed_gate_dispatch(runs, repository, branch, number, head, base, prior, now):
    """Release only a terminal failed dispatch of this exact leased pair."""
    requested = prior.get("requested_at", prior["expires"] - DISPATCH_TTL)
    if type(requested) not in (int, float) or not 0 <= requested <= now.timestamp():
        return None
    consumed = prior.get("failed_run", [0, 0])
    if (not isinstance(consumed, list) or len(consumed) != 2
            or any(type(value) is not int or value < 0 for value in consumed)):
        return None
    matches = {}
    for run in runs:
        if (not isinstance(run, dict) or run.get("path") != ".github/workflows/review.yml"
                or run.get("event") != "workflow_dispatch"
                or run.get("display_title") != f"revue #{number} {head} {base}"):
            continue
        try:
            repo, source = run["repository"], run["head_repository"]
            created = timestamp(run["created_at"])
            if (run["head_branch"] != branch or run["head_sha"] != base
                    or type(repo["id"]) is not int or repo["id"] <= 0
                    or repo["full_name"].casefold() != repository.casefold()
                    or type(source["id"]) is not int or source["id"] != repo["id"]
                    or source["full_name"].casefold() != repository.casefold()
                    or type(run["workflow_id"]) is not int or run["workflow_id"] <= 0
                    or type(run["id"]) is not int or run["id"] <= 0
                    or type(run["run_attempt"]) is not int or run["run_attempt"] <= 0
                    or not 0 <= created.timestamp() <= now.timestamp()):
                return None
            previous = matches.get(run["id"])
            if previous is None or run["run_attempt"] > previous[1]["run_attempt"]:
                matches[run["id"]] = created, run
            elif run["run_attempt"] == previous[1]["run_attempt"] and run != previous[1]:
                return None
        except (KeyError, TypeError, ValueError, AttributeError):
            # A malformed record claiming this pair cannot reveal an older
            # failed attempt as safe to retry.
            return None
    if not matches:
        return None
    # A consumed failure may have been rerun. Its latest active attempt still
    # prevents duplicates, even though its failure cannot release a new lease.
    if any(row[1].get("status") != "completed" for row in matches.values()):
        return None
    created, run = max(matches.values(), key=lambda row: (row[0], row[1]["id"]))
    if (created.timestamp() < requested or run["id"] <= consumed[0]
            or run.get("conclusion") not in (
            "failure", "cancelled", "timed_out", "startup_failure")):
        return None
    return [run["id"], run["run_attempt"]]


def recent(stamp, now, window=SIGNAL_LIFETIME):
    try:
        return timedelta(0) <= now - timestamp(stamp) < window
    except (TypeError, ValueError, AttributeError):
        return False


def direct_gate_pending(runs, repository, branch, pr, base, decided_at, now):
    """Detect a short overlap with the direct gate. This only delays a repair."""
    number, head = pr["number"], pr["headRefOid"]
    source = (pr.get("headRepository") or {}).get("nameWithOwner")
    signals, gates = [], []
    active = ("queued", "in_progress")
    for run in runs:
        try:
            repo = run["repository"]
            if (type(run["id"]) is not int or run["id"] <= 0 or
                    type(repo["id"]) is not int or repo["id"] <= 0 or
                    repo["full_name"].casefold() != repository.casefold() or
                    not recent(run["created_at"], now)):
                continue
            created = timestamp(run["created_at"])
            path = run["path"]
            if (path == ".github/workflows/review.yml" and run["event"] == "workflow_run"
                    and run["head_branch"] == branch and run["head_sha"] == base
                    and run["head_repository"]["id"] == repo["id"]
                    and run["head_repository"]["full_name"].casefold() == repository.casefold()
                    and run["display_title"] == f"revue #{number}"):
                gates.append((created, repo["id"], run))
            if (path != ".github/workflows/pr-signal.yml" or run["event"] != "pull_request"
                    or run["name"] != "Signal de contribution" or run["head_sha"] != head
                    or not source or run["head_repository"]["full_name"].casefold() != source.casefold()
                    or (decided_at is not None and decided_at >= created)):
                continue
            link, = run["pull_requests"]
            source_id = run["head_repository"]["id"]
            if (type(link["number"]) is int and link["number"] == number
                    and link["head"]["ref"] == run["head_branch"] and run["head_branch"]
                    and link["base"]["sha"] == base and link["base"]["ref"] == branch
                    and link["base"]["repo"]["id"] == repo["id"] and link["head"]["sha"] == head
                    and type(source_id) is int and source_id > 0 and link["head"]["repo"]["id"] == source_id):
                signals.append((created, repo["id"], run))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    if not signals:
        return False
    created, repo_id, signal = max(signals, key=lambda s: (s[0], s[2]["id"]))
    if signal.get("status") in active and signal.get("conclusion") is None:
        return True
    if (signal.get("status"), signal.get("conclusion")) != ("completed", "success"):
        return False
    # The direct gate runs on the default branch. Its title alone lacks the
    # PR head, so only consider it alongside the exact linked source signal.
    peers = [g for g in gates if g[1] == repo_id and g[0] >= created and g[2]["id"] > signal["id"]]
    if peers:
        peer = max(peers, key=lambda g: (g[0], g[2]["id"]))[2]
        return peer.get("status") in active and peer.get("conclusion") is None
    return recent(signal.get("updated_at"), now, SIGNAL_DELIVERY)


def recent_runs(api, now):
    # One bounded page serves both short direct-gate overlap and dispatch recovery.
    # A missing older run cannot release its lease; the ordinary TTL still applies.
    query = urlencode({"created": ">=" + (now - timedelta(seconds=DISPATCH_TTL)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "per_page": 50})
    try:
        rows = api.request(f"actions/runs?{query}")["workflow_runs"]
        if isinstance(rows, list):
            return rows
    except (KeyError, TypeError, ValueError, OSError):
        # Missing scheduling information cannot prevent a repair. The trusted
        # client's GitHubRateLimit still propagates to the shared backoff.
        pass
    return []


def dispatch_once(api, state, repository, workflow, branch, number, head, base, cause, now, *, conclusion="success", wait_gate=False, owner_title=None, decision_key=None):
    # An unconsumed dispatch can be replaced after the lease (e.g. an Actions cancellation).
    # A new head, base or verdict bypasses the old lease. A checkpoint never authorizes a gate or merge.
    key = f"{workflow}:{number}"
    dispatches = state.setdefault("dispatches", {})
    if owner_title is not None:
        decision_key = OWNER_APPROVED
    pair = [head, base, cause if decision_key is None else decision_key]
    if admitted(state, workflow, number, pair, now):
        return False
    if workflow == "merge-approved.yml":
        # Verify the linked gate is finished before competing for the serialized merge slot.
        from merge_approved import trusted_run
        if not trusted_run(api, repository, branch, base, cause, conclusion=conclusion):
            if not wait_gate:
                return False
            # The upstream gate's last job just sent this wake. It can still be completing.
            time.sleep(8)
            if not trusted_run(api, repository, branch, base, cause, conclusion=conclusion):
                return False
            current = api.request(f"pulls/{number}")
            if current["state"] == "closed":
                state.get("substantive_reviews", {}).pop(str(number), None)
            if (current["state"] != "open" or current["draft"] or current["head"]["sha"] != head or
                    current["base"]["ref"] != branch or base_tip(api, branch) != base
                    or (owner_title is not None and current.get("title") != owner_title)):
                return False
    dispatch(api, workflow, branch, {"pr": str(number), "head": head, "base": base})
    previous = dispatches.get(key, {})
    dispatches[key] = {"pair": pair, "expires": now + DISPATCH_TTL, "requested_at": now}
    if previous.get("pair") == pair and "failed_run" in previous:
        # A replacement dispatch has a new run ID. No later attempt of the
        # consumed failed run can release this replacement lease.
        dispatches[key]["failed_run"] = previous["failed_run"]
    return True


def comments(api, pr):
    connection = pr["comments"]
    if connection["pageInfo"]["hasPreviousPage"]:
        return [item for item in all_comments(api, pr["number"]) if item.get("user")]
    return [{"body": item["body"], "user": {"login": login(item["author"])},
             "created_at": item["createdAt"], "updated_at": item["updatedAt"]}
            for item in connection["nodes"]]


def native_requests(items, head):
    """A delivery receipt is not a substantive decision, even on its exact pair."""
    requests = []
    for item in items:
        lines = (item.get("body") or "").splitlines()
        marker = REQUEST_MARKER.fullmatch(lines[-1]) if lines else None
        if (lines and lines[0] == NATIVE_REQUEST and marker and marker[1] == head
                and item.get("user", {}).get("login") == BOT):
            requests.append((item, marker[2]))
    return requests


def review_state(items, reviewer, head, base):
    from verdict_proof import selected_verdict
    latest = selected_verdict(items, reviewer)
    decision, decided_at = None, None
    if latest and (latest[1:3] == (head, base) or latest[3] != "accepter" and not corrected_head(latest, head)):
        decision, decided_at = latest[3], timestamp(latest[0]["updated_at"])
    # A moving base must not produce another native comment for unchanged work.
    # The durable worklist still exposes the missing current-pair decision.
    return decision, decided_at, not decision and not native_requests(items, head)


def awaiting_substantive_review(pr, repository, history, prior):
    """Defer repeated gates for a first review or an already admitted correction.

    This is only a routing hint. A pending status cannot authorize a merge, and
    an actual verdict, new head, failed gate or explicit recheck leaves this path.
    """
    head = pr["headRefOid"]
    if (prior and not corrected_head(prior, head)) or not native_requests(history, head):
        return False
    nodes = pr["commits"]["nodes"]
    if not nodes or nodes[0]["commit"]["oid"] != head:
        return False
    gate = (nodes[0]["commit"].get("status") or {}).get("context") or {}
    actor = gate.get("creator") or {}
    if prior:
        # A returned correction needs the exact admission message. A later
        # verdict edit is new evidence even when it names the rejected head.
        if gate.get("description") != CORRECTED_REVIEW:
            return False
        try:
            if timestamp(prior[0]["updated_at"]) >= timestamp(gate.get("updatedAt")):
                return False
        except (AttributeError, TypeError, ValueError):
            return False
    return bool(gate.get("state") == "PENDING" and actor.get("__typename") == "Bot"
                and login(actor) == BOT
                and (gate.get("description") or "").startswith("Dossier conforme.")
                and re.fullmatch(r"https://github\.com/" + re.escape(repository)
                                 + r"/actions/runs/[1-9][0-9]*#base-" + SHA,
                                 gate.get("targetUrl") or ""))


def observe_review(state, repository, pr, base, history, prior, decision, now, repair):
    """Persist bounded routing evidence from reads already paid for by the sweep."""
    number, head = str(pr["number"]), pr["headRefOid"]
    rows = state.setdefault("substantive_reviews", {})
    previous = rows.get(number, {})
    requests = sorted(native_requests(history, head), key=lambda row: row[0]["created_at"])
    requested = requests[0][0]["created_at"] if requests else None
    waiting = (previous.get("waiting_since") if previous.get("head") == head else None)
    waiting = waiting or requested or (now.isoformat() if previous else pr.get("createdAt")) or now.isoformat()
    verdict_at = prior[0]["updated_at"] if prior else None
    if decision == "corriger":
        status = "awaiting_correction"
    elif prior and prior[3] == "accepter":
        status = "accepted_waiting_merge" if decision == "accepter" else "accepted_needs_refresh"
    elif now - timestamp(requested or waiting) >= REVIEW_OVERDUE:
        status = "review_overdue"
    else:
        status = "review_requested" if requested else "review_needed"
    source = (pr.get("headRepository") or {}).get("nameWithOwner")
    rows[number] = {"pr": int(number), "head": head, "base": base,
                    "author": login(pr.get("author")), "external": bool(source and source.casefold() != repository.casefold()),
                    "state": status, "waiting_since": waiting, "observed_at": now.isoformat(),
                    "requested_at": requested, "request_base": requests[0][1] if requests else None,
                    "request_matches_pair": any(pair == base for _, pair in requests),
                    "last_verdict_at": verdict_at, "last_verdict": None if not prior else {
                        "decision": prior[3], "head": prior[1], "base": prior[2],
                        "body_sha256": hashlib.sha256(prior[0]["body"].encode()).hexdigest()},
                    "gate_repair_required": bool(repair)}


def review_worklist(state, now):
    """Give external acceptances, first reviews and returned corrections a fair turn."""
    buckets = [[], [], [], [], [], []]
    for row in state.get("substantive_reviews", {}).values():
        if now - timestamp(row["observed_at"]) > WORKLIST_RETENTION:
            continue
        row = dict(row)
        row["waiting_seconds"] = max(0, int((now - timestamp(row["waiting_since"])).total_seconds()))
        if (row["state"] in ("review_requested", "review_needed")
                and now - timestamp(row["requested_at"] or row["waiting_since"]) >= REVIEW_OVERDUE):
            row["state"] = "review_overdue"
        accepted = row["state"].startswith("accepted_")
        index = (5 if row["state"] == "awaiting_correction" else
                 0 if row["external"] and accepted else
                 1 if row["external"] and not row["last_verdict"] else
                 2 if row["external"] else 3 if accepted else 4)
        buckets[index].append(row)
    for bucket in buckets:
        bucket.sort(key=lambda row: (row["waiting_since"], row["pr"]))
    ordered = []
    for index in range(max(map(len, buckets[:5]), default=0)):
        for bucket in buckets[:5]:
            if index < len(bucket):
                ordered.append(bucket[index])
    ordered.extend(buckets[5])
    return ordered[:WORKLIST_LIMIT], max(0, len(ordered) - WORKLIST_LIMIT)


def save_review_worklist(state, checkpoint, entries):
    now = datetime.now(timezone.utc)
    items, omitted = review_worklist(state, now)
    state["substantive_reviews"] = {str(row["pr"]): row for row in items}
    document = {"schema": 1, "generated_at": now.isoformat(), "main_sha": state.get("worklist_main_sha"),
                "routing_only": True, "read_before_act": True, "complete": False,
                "last_inspection_at": state.get("last_inspection_at"), "retry_at": state.get("retry_at"),
                "overdue_after_seconds": int(REVIEW_OVERDUE.total_seconds()),
                "observation_retention_seconds": int(WORKLIST_RETENTION.total_seconds()),
                "limit": WORKLIST_LIMIT, "omitted": omitted, "items": items}
    path = checkpoint.with_name("review-worklist.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    overdue = sum(row["state"] == "review_overdue" for row in items)
    accepted = sum(row["state"].startswith("accepted_") for row in items)
    entries.append(f"Travail de fond observé · {len(items)} observations de PR · {overdue} revues en retard · "
                   f"{accepted} acceptations à mener à terme. Inventaire partiel ; relire la PR avant d’agir.")
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf8") as output:
            output.write("worklist=written\n")


def stale_gate(pr, base, decision, decided_at, now, *, website=False, admin_result=None):
    nodes = pr["commits"]["nodes"]
    if not nodes or nodes[0]["commit"]["oid"] != pr["headRefOid"]:
        return True
    status = (nodes[0]["commit"]["status"] or {}).get("context")
    if (not status or login(status["creator"]) != BOT
            or not (status.get("targetUrl") or "").endswith(f"#base-{base}")):
        return True
    state, updated = status["state"], timestamp(status["updatedAt"])
    if admin_result is not None:
        expected_state, expected_message = admin_result
        if state == expected_state.upper() and status["description"] == expected_message:
            return False
        if state == "ERROR" or (state == "PENDING" and
                                status["description"] not in (ADMIN_CLASSIFICATION, ADMIN_WAITING_TESTS, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE)):
            return now - updated >= timedelta(minutes=10)
        return True
    if website:
        if state in ("PENDING", "ERROR"):
            return now - updated >= timedelta(minutes=10)
        return state != "SUCCESS" or status["description"] != WEBSITE_STATUS
    if status["description"] == OWNER_APPROVED:
        return True  # A commit status may have been published for another PR on the same head.
    if decided_at and decided_at > updated:
        return True
    if state == "SUCCESS":
        return decision != "accepter"
    if state == "PENDING":
        # The gate first publishes a transient pending, then its semantic-wait message.
        if decision or not (status["description"] or "").startswith("Dossier conforme."):
            return now - updated >= timedelta(minutes=10)
    return state == "ERROR" and now - updated >= timedelta(minutes=10)


def start_missing_admin_tests(api, repository, branch, number, head, base, *, explicit=False, scheduled=False):
    # The serialized sweep runs from main. Only a complete, empty listing proves
    # this pair still needs a run. Queued, failed and successful runs all count.
    pr = live_pr(api, number, branch)
    target = pr["base"].get("repo") or {}
    source = pr["head"].get("repo") or {}
    owner_id = (target.get("owner") or {}).get("id")
    if (pr["state"] != "open" or pr["draft"] or target.get("full_name") != repository
            or not target.get("id") or source.get("id") != target["id"]
            or not owner_id or (pr.get("user") or {}).get("id") != owner_id
            or pr["base"]["ref"] != branch or pr["base"]["sha"] != base or pr["head"]["sha"] != head):
        return False
    if explicit and project_admin_route(api, repository, number, pr["user"]["login"], source["full_name"],
                                        head, base, pr["changed_files"], title=pr.get("title"), pr=pr) != "technical":
        return False
    workflow = api.request("actions/workflows/admin-checks.yml")
    if workflow.get("path") != ADMIN_WORKFLOW or workflow.get("state") != "active":
        return False
    title = f"maintenance #{number} {head} {base}"
    runs = admin_runs(api, pr_number(workflow["id"]), base, title)
    if runs != [] or base_tip(api, branch) != base:
        return False
    # admin_ci rechecks the live pair, unchanged allowlist, modes and ancestry on
    # the trusted default branch before the candidate can enter a test container.
    dispatch(api, "admin-checks.yml", branch, {"pr": str(number), "head": head, "base": base},
             legacy_repository=None if scheduled else repository)
    return True


def sweep(api, repository, branch, reviewer, prs, summary, *, state=None, base=None, merge_only=False,
          merge_only_numbers=(), critical_only=False, recheck_numbers=()):
    scheduled = state is not None
    reminders = 0
    scanned = 0
    merge_sent = False
    runs = None
    overlaps = set()
    failed = []
    base = base or base_tip(api, branch)
    for pr in prs:
        number = pr_number(pr["number"])
        targeted = merge_only or number in merge_only_numbers
        scanned += 1
        if pr["isDraft"] or pr.get("state") in ("CLOSED", "MERGED"):
            if scheduled:
                state.get("substantive_reviews", {}).pop(str(number), None)
            summary.append(f"- #{number} · " + ("brouillon" if pr["isDraft"] else "PR fermée"))
            continue
        head = pr["headRefOid"]
        if not re.fullmatch(SHA, head) or not re.fullmatch(SHA, base):
            raise ValueError("Identifiants de révision invalides.")
        try:
            now = datetime.now(timezone.utc)
            source = pr.get("headRepository") or {}
            change = (api, repository, login(pr.get("author")), source.get("nameWithOwner", ""),
                      head, base, pr.get("changedFiles"))
            filing = single_filing(pr)
            website = not filing and owner_website_change(*change)
            if website and admin_title(pr):
                website = verified_owner_pr(live_pr(api, number, branch), repository, head, base, pr["changedFiles"])
            route = None if website or filing else project_admin_route(api, repository, number, *change[2:], title=pr.get("title"))
            if targeted and (website or (route and route != "owner")):
                summary.append(f"- #{number} · aucune fusion automatique pour ce classement")
                continue
            admin_result = None
            decision_version = None
            if route in ("owner", "stale-owner"):
                admin_result = ("success", OWNER_APPROVED) if route == "owner" else ("pending", ADMIN_WAITING_REBASE)
                decision, decided_at, due = None, None, False
                note = admin_result[1]
            elif website:
                decision, decided_at, due = None, None, False
                note = "maintenance du site"
            elif route == "classification":
                admin_result = ("pending", ADMIN_CLASSIFICATION)
                decision, decided_at, due = None, None, False
                note = ADMIN_CLASSIFICATION
            elif route == "technical":
                admin_result = admin_status(api, repository, branch, number, head, base)
                decision, decided_at, due = None, None, False
                note = "maintenance du dépôt"
                if (admin_result == ("pending", ADMIN_WAITING_TESTS)
                        and start_missing_admin_tests(api, repository, branch, number, head, base,
                                                      explicit=True, scheduled=scheduled)):
                    note += " · tests techniques déclenchés"
            else:
                history = comments(api, pr)
                decision, decided_at, due = review_state(history, reviewer, head, base)
                note = decision or "revue attendue"
            gate = (pr["commits"]["nodes"][0]["commit"].get("status") or {}).get("context") if pr["commits"]["nodes"] else None
            if not route and not website:
                from verdict_proof import PROOF_PREFIX, selected_verdict
                prior = selected_verdict(history, reviewer)
                if prior:
                    row = prior[0]
                    decision_version = [row["updated_at"], hashlib.sha256(row["body"].encode()).hexdigest()]
                if prior and prior[3] != "accepter" and not corrected_head(prior, head):
                    decision, due = "corriger", False
                    decided_at = timestamp(prior[0]["updated_at"])
                    note = "dernier verdict défavorable ou ambigu"
                # This is a routing hint only. The merge worker independently
                # reconstructs the proof and the current gate on the exact pair.
                sealed = (gate and gate.get("state") == "SUCCESS"
                          and login(gate.get("creator")) == BOT
                          and re.fullmatch(re.escape(PROOF_PREFIX) + r"[a-f0-9]{64}", gate.get("description") or "")
                          and prior and prior[3] == "accepter")
                if sealed:
                    decision, due = "accepter", False
                    note = "preuve du verdict à revérifier par la fusion"
            cause = [decision, decided_at.isoformat() if decided_at else None, list(admin_result) if admin_result else None]
            if decision_version is not None:
                cause.append(decision_version)
            repair = stale_gate(pr, base, decision, decided_at, now, website=website, admin_result=admin_result)
            if scheduled:
                if filing:
                    observe_review(state, repository, pr, base, history, prior, decision, now, repair)
                else:
                    state.get("substantive_reviews", {}).pop(str(number), None)
            if (scheduled and filing and repair and not targeted and not critical_only
                    and number not in recheck_numbers and awaiting_substantive_review(pr, repository, history, prior)):
                # A moving main is not a new legal decision. Keep the actual
                # base, overdue age and need for an exact gate in the worklist,
                # but reserve another gate run for new evidence or a verdict.
                reason = "corrected_verdict_pending" if prior else "first_verdict_pending"
                state["substantive_reviews"][str(number)]["gate_repair_deferred"] = reason
                summary.append(f"- #{number} · revue de fond attendue · contrôle différé jusqu’à une décision ou modification")
                continue
            if not route and not website and prior and prior[3] == "corriger":
                rejection = gate and gate.get("description") == "Décision de l’orchestrateur : corriger. Voir sa revue sur la PR."
                if corrected_head(prior, head):
                    # Refresh a historical rejection carried onto a new head. Only a
                    # current validated dossier can request another substantive review.
                    repair = repair or rejection
                    due = bool(due and not repair and gate and gate["state"] == "PENDING"
                               and gate.get("description") == CORRECTED_REVIEW)
                elif prior[1] == head and rejection and gate["state"] == "FAILURE" and login(gate.get("creator")) == BOT:
                    summary.append(f"- #{number} · correction de cette tête attendue")
                    continue
            transient = (not gate or gate.get("state") == "ERROR" or
                         (gate.get("state") == "PENDING" and
                          not (gate.get("description") or "").startswith("Dossier conforme.") and
                          gate.get("description") not in (ADMIN_CLASSIFICATION, ADMIN_WAITING_TESTS,
                                                          ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE)))
            lease = (state or {}).get("dispatches", {}).get(f"review.yml:{number}") or {}
            requested = lease.get("requested_at", lease.get("expires", 0) - DISPATCH_TTL)
            if (scheduled and not targeted and not critical_only and (repair or transient)
                    and (not gate or gate.get("state") != "FAILURE")
                    and type(requested) in (int, float)
                    and now.timestamp() - requested >= SIGNAL_DELIVERY.total_seconds()
                    and admitted(state, "review.yml", number, [head, base, cause], now.timestamp())):
                if runs is None:
                    runs = recent_runs(api, now)
                failed_run = failed_gate_dispatch(runs, repository, branch, number, head, base, lease, now)
                if failed_run:
                    # Consume the exact failed attempt before admitting its replacement.
                    # A legal FAILURE is a decision, not a transport retry condition.
                    lease.update(expires=0, failed_run=failed_run)
                    repair = True
                    note += " · contrôle interrompu terminé"
            if not route and not website and repair and prior and prior[3] == "accepter":
                # Let the trusted gate try equivalence before requesting another
                # legal review. A current pending result can request that review.
                due = False
            # A status belongs to a commit. Resolve its trusted workflow before using
            # it on this particular owner PR, including when several PRs share a head.
            unbound_owner = (route == "owner" and not repair and
                             not bound_gate_run(api, repository, number, head, base, branch, gate["targetUrl"]))
            repair = repair or unbound_owner
            if critical_only and repair:
                summary.append(f"- #{number} · réserve de fusion : contrôle actuel non admissible")
                continue  # Never spend the admission band on gate repairs or review requests.
            merge = (scheduled and not merge_sent and not repair and (route == "owner" or decision == "accepter") and gate
                     and (gate["state"] == "SUCCESS" or
                          (gate["state"] == "FAILURE" and
                           gate["description"] == "Actualiser la branche de la PR depuis main.")))
            if targeted and not merge and not unbound_owner:
                summary.append(f"- #{number} · aucune fusion à vérifier pour ces versions")
                continue
            if (scheduled and filing and not targeted and not repair and not due and not decision
                    and not pr["comments"]["pageInfo"]["hasPreviousPage"]
                    and gate and gate["state"] == "PENDING"
                    and (gate.get("description") or "").startswith("Dossier conforme.")):
                state.setdefault("quiet", {})[str(number)] = {
                    "revision": observation(pr, base), "until": now.timestamp() + 300}
            if repair or merge or (due and reminders < MAX_REMINDERS):
                want_review = due and reminders < MAX_REMINDERS
                merge_key = ([gate["state"], gate["description"], decision_version] if merge else None)
                if scheduled and not want_review:
                    workflow = "review.yml" if repair else "merge-approved.yml"
                    key = cause if repair else OWNER_APPROVED if route == "owner" else merge_key
                    if admitted(state, workflow, number, [head, base, key], now.timestamp()):
                        # Nothing will be written. Do not fetch the fresh PR and branch
                        # again just to discover the same active dispatch below.
                        summary.append(f"- #{number} · contrôle déjà en file pour ces versions")
                        continue
                if (scheduled and repair and filing and not targeted and number not in recheck_numbers
                        and recent(pr.get("updatedAt"), now)):
                    if runs is None:
                        runs = recent_runs(api, now)
                    # A newer reviewer comment or edit, including a verdict
                    # referring to an older pair, always bypasses this hint.
                    reviewed_at = max((timestamp(row["updated_at"]) for row in history
                                       if row["user"]["login"].casefold() == reviewer.casefold()), default=None)
                    if direct_gate_pending(runs, repository, branch, pr, base, reviewed_at, now):
                        overlaps.add(str(number))
                        note += " · contrôle direct attendu pour ces versions"
                        repair = False
                        if not want_review:
                            summary.append(f"- #{number} · {note}")
                            continue
                if want_review:
                    items = [item for item in all_comments(api, number) if item.get("user")]
                    want_review = review_state(items, reviewer, head, base)[2]
                current = live_pr(api, number, branch)
                if scheduled and current["state"] == "closed":
                    state.get("substantive_reviews", {}).pop(str(number), None)
                if (current["state"] != "open" or current["draft"] or current["base"]["ref"] != branch
                        or current["head"]["sha"] != head or current["base"]["sha"] != base
                        or current.get("title") != pr.get("title")):
                    summary.append(f"- #{number} · version ou titre modifié pendant la lecture")
                    continue
                if admin_title(current) and (want_review or (merge and route == "owner")):
                    source_repo = (current["head"].get("repo") or {}).get("full_name", "")
                    fresh_route = project_admin_route(api, repository, number, current["user"]["login"], source_repo,
                                                      head, base, current["changed_files"], title=current["title"], pr=current)
                    if merge and fresh_route != "owner":
                        summary.append(f"- #{number} · la voie propriétaire n’est plus applicable")
                        continue
                    if want_review and fresh_route:
                        summary.append(f"- #{number} · maintenance vérifiée avant la demande de revue")
                        continue
                if want_review:
                    body = (f"{NATIVE_REQUEST}\n\nRevue de l’orchestrateur demandée. "
                            f"Tête `{head}` · base `{base}`.\n\n"
                            "Applique les règles de revue du dépôt à cette contribution. "
                            "Pour une simplification, compare chaque règle à sa source. "
                            "Pour un audit, vérifie les lectures adverses et leurs renvois. "
                            "Pour cross-check, relis les sources de chacun des lots. Cite tous leurs identifiants "
                            "et publie ton propre cas avec les trois lignes prévues dans docs/review.md. "
                            "Rejoue les cas fournis et ajoute un cas limite indépendant. "
                            "Publie un avis motivé en français avec article, faits et résultat, "
                            "même si tu ne trouves aucun défaut. Une réaction seule laisse la revue en attente.\n\n" +
                            MARKER.format(head=head, base=base))
                    api.request(f"issues/{number}/comments", {"body": body})
                    reminders += 1
                    note += " · demande envoyée"
                    if scheduled and filing:
                        sent = {"body": body, "user": {"login": BOT},
                                "created_at": now.isoformat(), "updated_at": now.isoformat()}
                        observe_review(state, repository, pr, base, history + [sent], prior, decision, now, repair)
                    time.sleep(1)
                if repair:
                    if not scheduled:
                        dispatch(api, "review.yml", branch, {"pr": str(number)}, legacy_repository=repository)
                        note += " · contrôle technique relancé"
                    elif dispatch_once(api, state, repository, "review.yml", branch, number, head, base,
                                       cause, datetime.now(timezone.utc).timestamp()):
                        note += " · contrôle technique relancé"
                elif merge and dispatch_once(api, state, repository, "merge-approved.yml", branch, number, head, base,
                                             gate["targetUrl"], now.timestamp(), conclusion=gate["state"].lower(),
                                             wait_gate=targeted and not critical_only,
                                             owner_title=current["title"] if route == "owner" else None,
                                             decision_key=merge_key):
                    note += " · vérification de fusion demandée"
                    merge_sent = True
            summary.append(f"- #{number} · {note}")
        except (HTTPError, URLError) as error:
            # A locked or transferred PR must not prevent review of the rest of the queue.
            reason = getattr(error, "code", None) or type(error).__name__
            if isinstance(error, HTTPError):
                # Report the failing API route and GitHub's short diagnostic, without headers.
                body = error.read(4096).decode("utf-8", errors="replace")
                try:
                    detail = json.loads(body).get("message", "")
                except ValueError:
                    detail = ""
                print(f"PR #{number} · HTTP {error.code} · {error.geturl()} · {detail[:200]}")
            summary.append(f"- #{number} · incident GitHub ({reason})")
            failed.append(number)
    # The candidate generator records its recent observations at exhaustion.
    # A lost direct gate must remain eligible at the next inspection.
    for number in overlaps:
        state.get("recent", {}).pop(number, None)
    summary.insert(0, f"{scanned} PR ouvertes examinées · {reminders} demandes envoyées.\n")
    return failed


def exact_target(event):
    inputs = event.get("inputs") or {}
    if not any(inputs.get(k) for k in ("pr", "head", "base")):
        return None
    number = pr_number(inputs.get("pr"))
    if not all(re.fullmatch(SHA, inputs.get(k) or "") for k in ("head", "base")):
        raise ValueError("Le réveil ciblé exige les deux SHA complets.")
    return number, inputs["head"], inputs["base"]


def wake_target(event_name, event):
    """Only explicit dispatches can specify a target."""
    if event_name == "workflow_run":
        workflow = event.get("workflow") or {}
        run = event.get("workflow_run") or {}
        # On completion, run.name can contain the dynamic run-name (revue #…).
        # Identify the definition and allow recovery regardless of the outcome.
        if (event.get("action") != "completed" or run.get("status") != "completed"
                or run.get("event") != "workflow_run"
                or workflow.get("name") != "Orchestrateur des contributions"
                or workflow.get("path") != ".github/workflows/review.yml"
                or run.get("path") != workflow["path"]
                or type(workflow.get("id")) is not int or workflow["id"] <= 0
                or type(run.get("workflow_id")) is not int or run["workflow_id"] != workflow["id"]):
            raise ValueError("Événement de fin de contrôle inattendu.")
        return None
    if event_name == "workflow_dispatch":
        return exact_target(event)
    if event_name not in ("schedule", "push"):
        raise ValueError("Événement de reprise inattendu.")
    return None


def run_event(api, repo, branch, account, checkpoint, entries, event_name, event):
    target = wake_target(event_name, event)
    if event_name == "workflow_run":
        # GitHub gives this event a read-only cache token. Relay only a wake to
        # the same workflow on main; never inspect, restore/save a cursor, accept
        # inputs or consume artifacts from the triggering workflow here.
        repository = event.get("repository") or {}
        run = event["workflow_run"]
        if (repository.get("full_name", "").casefold() != repo.casefold()
                or repository.get("default_branch") != branch
                or type(repository.get("id")) is not int or repository["id"] <= 0
                or run.get("head_branch") != branch):
            raise ValueError("Branche ou dépôt du contrôle non vérifiable.")
        for field in ("repository", "head_repository"):
            source = run.get(field) or {}
            if (type(source.get("id")) is not int or source["id"] != repository["id"]
                    or source.get("full_name", "").casefold() != repo.casefold()):
                raise ValueError("Dépôt du contrôle non vérifiable.")
        # A relay is background work too. It has no trusted checkpoint, so
        # consult the free quota endpoint before spending a dispatch request.
        api.reserve = QUOTA_RESERVE
        api.quota_preflight()
        dispatch(api, "review-sweep.yml", branch, {})
        entries.append("Contrôle direct terminé · inspection persistante demandée sur la branche de confiance.")
        return []
    # A dispatched inspection does not relay itself, so event bursts only
    # coalesce pending work in the existing serialized inspection group.
    mode = (event.get("inputs") or {}).get("mode") if event_name == "workflow_dispatch" else None
    if mode == "heartbeat":
        if target is not None:
            raise ValueError("Un réveil périodique ne peut pas cibler une PR.")
        return reconcile(api, repo, branch, account, checkpoint, entries, heartbeat=True)
    if mode in ("recheck", "filing"):
        if target is None:
            raise ValueError("Le recontrôle exige une PR et les deux SHA.")
        return reconcile(api, repo, branch, account, checkpoint, entries, target=target, recheck=True, filing_only=mode == "filing")
    if mode not in (None, "", "merge"):
        raise ValueError("Mode de réveil inconnu.")
    return reconcile(api, repo, branch, account, checkpoint, entries, target=target,
                     broad_wake=(event_name == "workflow_dispatch" and target is None))


def checkpoint_suffix(state):
    # Expose only scheduling metadata, never the cursor or PR data.
    fields = []
    for name in ("last_inspection_at", "retry_at"):
        value = state.get(name, 0)
        if type(value) not in (float, int) or not 0 <= value <= 9999999999:
            raise ValueError("Horodatage du curseur invalide")
        fields.append(str(math.ceil(value)))
    return "-clock1-" + "-".join(fields)


def verify_checkpoint(api, branch, run_id, attempt, suffix=""):
    # cache/save can report a warning while the job remains green. Verify one
    # exact run/attempt key in the trusted branch scope, without restoring data.
    key = f"revue-curseur-v1-{pr_number(run_id)}-{pr_number(attempt)}{suffix}"
    ref = "refs/heads/" + branch
    result = api.request("actions/caches?" + urlencode({"key": key, "ref": ref, "per_page": 2}))
    rows = result.get("actions_caches") if isinstance(result, dict) else None
    if (not isinstance(result, dict) or type(result.get("total_count")) is not int
            or result["total_count"] != 1 or not isinstance(rows, list) or len(rows) != 1
            or not isinstance(rows[0], dict)
            or rows[0].get("key") != key or rows[0].get("ref") != ref
            or type(rows[0].get("id")) is not int or rows[0]["id"] <= 0
            or type(rows[0].get("size_in_bytes")) is not int or rows[0]["size_in_bytes"] <= 0):
        raise RuntimeError("Curseur non persisté : cache exact de cette exécution absent ou ambigu.")
    print(f"Curseur persisté confirmé · {key} · {ref}.")


def critical_target_gate(api, repo, branch, pr, head, base):
    nodes = pr.get("commits", {}).get("nodes") or []
    if len(nodes) != 1 or nodes[0].get("commit", {}).get("oid") != head:
        return False
    gate = (nodes[0]["commit"].get("status") or {}).get("context") or {}
    actor = gate.get("creator") or {}
    if gate.get("state") != "SUCCESS" or actor.get("__typename") != "Bot" or login(actor) != BOT:
        return False
    run = bound_gate_run(api, repo, pr["number"], head, base, branch, gate.get("targetUrl"))
    if run and run.get("status") in ("queued", "in_progress") and run.get("conclusion") is None:
        # A gate can send its wake while its final notification job still runs.
        # Wait once for this genuine bound run, never for a failed/unbound run.
        time.sleep(8)
        run = bound_gate_run(api, repo, pr["number"], head, base, branch, gate.get("targetUrl"))
        if not run or run.get("status") != "completed" or run.get("conclusion") != "success":
            return False
        current = live_pr(api, pr["number"], branch)
        if (current.get("state") != "open" or current.get("draft") or current["head"]["sha"] != head
                or current["base"]["ref"] != branch or current["base"]["sha"] != base):
            return False
    return bool(run and run.get("status") == "completed" and run.get("conclusion") == "success")


def quota_kind(api, error):
    # Only these literal reasons come from the trusted client's application
    # reserve guard. HTTP/GraphQL throttles and legacy causes remain hard/unknown.
    soft = any(str(error).startswith(reason + " Reprise au plus tôt à ") for reason in (
        "Réserve GitHub atteinte (core).", "Réserve GitHub atteinte (graphql).", "Réserve GitHub atteinte."))
    if not soft:
        return "hard"
    try:
        headers = {str(key).casefold(): str(value) for key, value in (getattr(api, "_last_headers", {}) or {}).items()}
    except (AttributeError, TypeError, ValueError):
        return "hard"
    return "soft" if "retry-after" not in headers and headers.get("x-ratelimit-remaining") != "0" else "hard"


def reconcile(api, repo, branch, account, checkpoint, entries, *, target=None, recheck=False, heartbeat=False, broad_wake=False, filing_only=False):
    previous = checkpoint.read_text(encoding="utf8") if checkpoint.exists() else "{}"
    state = json.loads(previous)
    now = time.time()
    if broad_wake and 0 <= now - state.get("last_broad_at", 0) < 60:
        entries.append("Réveil général regroupé avec une inspection réussie depuis moins d’une minute.")
        return []
    if heartbeat and 0 <= now - state.get("last_inspection_at", 0) < HEARTBEAT_MAX_AGE:
        entries.append("Une inspection a déjà parcouru la file dans les cinq dernières minutes.")
        return []
    deferred = state.get("retry_at", 0) > now
    if deferred:
        entries.append(f"Reprise après {datetime.fromtimestamp(state['retry_at'], timezone.utc).isoformat()}.")
        if target is None or recheck or state.get("retry_kind") != "soft":
            return ["quota"]  # Background work must not consume the admission reserve.
        number, head, expected_base = target
        if not (type(number) is int and number > 0 and re.fullmatch(SHA, head or "")
                and re.fullmatch(SHA, expected_base or "")):
            return ["quota"]
    else:
        state.pop("retry_at", None)
        state.pop("retry_kind", None)
    if "quiet" in state:
        state["quiet"] = {k: v for k, v in state["quiet"].items() if v["until"] > now}
    state["dispatches"] = {k: v for k, v in state.get("dispatches", {}).items() if v["expires"] > now}
    api.reserve = CRITICAL_RESERVE if deferred else QUOTA_RESERVE
    try:
        api.quota_preflight()
        base = base_tip(api, branch)
        state["worklist_main_sha"] = base
        if target is not None:
            number, head, expected_base = target
            exact = []
            moved = expected_base != base
            if moved:
                entries.append("La base a avancé depuis le contrôle.")
            if not moved or (recheck and not deferred):
                owner, name = repo.split("/")
                data = api.graphql(ONE, {"owner": owner, "name": name, "number": number})
                pr = data["data"]["repository"]["pullRequest"]
                # baseRefOid can retain the opening base. The live branch tip above
                # and the worker's independent live reads bind this routing hint.
                if (not pr or pr["number"] != number or pr["state"] != "OPEN" or pr["headRefOid"] != head
                        or pr["baseRefName"] != branch):
                    state.get("substantive_reviews", {}).pop(str(number), None)
                    entries.append("La PR a changé depuis le contrôle.")
                elif moved and (pr.get("isDraft") is not False or not single_filing(pr)):
                    entries.append("Priorité du retour non conservée : contribution non confirmée.")
                else:
                    # A stale recheck is a priority hint, never admission for
                    # its former base. The sweep repairs the current pair and
                    # retains its ordinary fair slice and quota guard.
                    exact.append(pr)
            if filing_only and (not exact or exact[0].get("isDraft") is not False or not single_filing(exact[0])):
                entries.append("Signal de fiche périmé ou périmètre non confirmé.")
                return []
            if deferred:
                if (not exact or pr.get("isDraft") or
                        not critical_target_gate(api, repo, branch, pr, head, base)):
                    entries.append("Réserve de fusion : cible exacte ou contrôle de confiance indisponible.")
                    return ["quota"]
                entries.append("Réserve de fusion : une cible exacte seulement, réconciliation générale différée.")
                return sweep(api, repo, branch, account, exact, entries, state=state, base=base,
                             merge_only=True, critical_only=True)
            # Target bursts can coalesce a pending broad pass. Every such wake
            # therefore advances the SAME fair cursor, including stale targets.
            # One target + two creation-order rows stays below the four-row bound;
            # one sweep also shares the quota reserve and single merge dispatch.
            target_numbers = {number} if exact else set()
            fair = candidates(api, repo, branch, state, base, recent_limit=0, skip=target_numbers)
            errors = sweep(api, repo, branch, account, chain(exact, fair), entries, state=state, base=base,
                           merge_only_numbers=() if recheck else target_numbers,
                           recheck_numbers=target_numbers if recheck else ())
        else:
            rows = candidates(api, repo, branch, state, base)
            errors = sweep(api, repo, branch, account, rows, entries, state=state, base=base)
        if not errors:
            state["last_inspection_at"] = time.time()
            if target is None:
                state["last_broad_at"] = now
        return errors
    except GitHubRateLimit as error:
        # A shorter soft delay cannot erase an active provider/unknown delay.
        previous_kind = state.get("retry_kind", "unknown")
        kind = quota_kind(api, error)
        if state.get("retry_at", 0) > now and previous_kind != "soft":
            kind = previous_kind
        state["retry_at"] = max(state.get("retry_at", 0), error.retry_at)
        state["retry_kind"] = kind
        entries.append(str(error))
        raise
    finally:
        save_review_worklist(state, checkpoint, entries)
        updated = json.dumps(state)
        if updated != previous:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            temporary = checkpoint.with_suffix(".tmp")
            temporary.write_text(updated, encoding="utf8")
            temporary.replace(checkpoint)
            if os.environ.get("GITHUB_OUTPUT"):
                with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf8") as output:
                    output.write("checkpoint=changed\n")
                    output.write(f"clock={checkpoint_suffix(state)}\n")



if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    default = os.environ["DEFAULT_BRANCH"]
    api = GitHub(repo, os.environ["GH_TOKEN"])
    api.usage.report_at_exit()
    if "--filing-signal" in sys.argv:
        if os.environ["GITHUB_EVENT_NAME"] != "pull_request_target":
            raise ValueError("Déclencheur de fiche inattendu.")
        signal = filing_signal(api, repo, default, json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
        if signal:
            number, head, base = signal
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"pr={number}\nhead={head}\nbase={base}", file=output)
        raise SystemExit(0)
    if "--verify-checkpoint" in sys.argv:
        verify_checkpoint(api, default,
                          os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"],
                          os.environ.get("CHECKPOINT_CLOCK", ""))
        raise SystemExit(0)
    account = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    entries = []
    try:
        event_name = os.environ["GITHUB_EVENT_NAME"]
        errors = run_event(api, repo, default, account,
                           None if event_name == "workflow_run" else Path(os.environ["SWEEP_CHECKPOINT"]), entries,
                           event_name, json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
    finally:
        report = "\n".join(entries) + "\n"
        print(report)
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf8") as output:
            output.write(report)
    if errors:
        raise SystemExit(1)
