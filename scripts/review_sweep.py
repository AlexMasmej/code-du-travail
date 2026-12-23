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
from http.client import RemoteDisconnected
from itertools import chain
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from validate_contribution import PATH as CONTRIBUTION_PATH

from orchestrator_gate import (
    ADMIN_CLASSIFICATION, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE, ADMIN_WAITING_TESTS, GitHub, GitHubRateLimit, SHA, WEBSITE_STATUS,
    ADMIN_WORKFLOW, CORRECTED_REVIEW, FIRST_REVIEW, OWNER_APPROVED, admin_runs, admin_status, admin_title, all_comments, base_tip, bound_gate_run, corrected_head, live_pr,
    owner_website_change, pr_number, project_admin_route, verified_owner_pr, get_ledger,
)


# Queue records and targeted merge candidates have the same shape. These fields are only
# scheduling hints: the gate and the merge worker independently verify the live GitHub state.
FIELDS = """number title state baseRefName createdAt updatedAt isDraft headRefOid baseRefOid mergeStateStatus changedFiles
    files(first:1) { nodes { path changeType } pageInfo { hasNextPage } }
    author { login __typename } headRepository { nameWithOwner }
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
# Leave 250 REST requests above the hard process floor for attribution and
# already accepted work. Admission (including the downstream gate) is paced
# across serialized inspection runs, not just within one invocation.
BACKGROUND_REST_FLOOR = QUOTA_RESERVE + 250
BACKGROUND_REPAIR_INTERVAL = 30
FAIR_SLICE_INTERVAL = 60
SIMPLIFY_SNAPSHOT_INTERVAL = 300
SIMPLIFY_V2_SLOT = 3  # Three priority inspections, then one V2 when both are available.
PENDING_RECHECK_LIMIT = 256
UNAVAILABLE_RECHECK_DELAY = 5 * 60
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
# Confirmed-renew freshness at check time. A slow Contents confirmation,
# preflight and post still fit; recheck_by also caps the publish margin.
REVIEWER_LEASE_CHECK_AGE = 90
# Renew-and-check cycles the protocol allows per verdict after renew-required.
REVIEWER_LEASE_RETRY_LIMIT = 2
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
    A check that fails only the renew age or the publish margin returns action
    retry (renew by CAS, then check again). Generation, holder, expiry and clock
    failures still return action stop.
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
        # Age and publish margin are recoverable. recheck_by on success is the
        # earlier of the freshness window and expires-margin, so posting before
        # it still leaves the lease valid with that margin.
        if ((now - updated).total_seconds() >= REVIEWER_LEASE_CHECK_AGE
                or (expires - now).total_seconds() <= margin):
            return {**binding, "action": "retry", "reason": "renew-required",
                    "generation": generation, "can_publish": False,
                    "retry_limit": REVIEWER_LEASE_RETRY_LIMIT}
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


def _reviewer_lease_loads(raw):
    """Decode the request or observed document without ambiguous JSON values."""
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
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def reviewer_lease_json(raw):
    """Strict stdin/stdout adapter for a trusted connector; still performs no I/O."""
    return json.dumps(reviewer_lease_transition(_reviewer_lease_loads(raw)),
                      ensure_ascii=False, sort_keys=True)


def reviewer_lease_confirm(request):
    """Check one pinned Contents read against the planned state and write receipt.

    The trusted adapter supplies reads of the fixed lease repository/branch/path:
    first at the acknowledged commit, then at the freshly read current ref. Ref
    labels here cannot authenticate those reads or prove freshness. The adapter
    still owns CAS, its own identity, permanent stops and the final lease check.
    A confirmation, including of an expired or released state, never publishes.
    """
    def decline(reason):
        return {"confirmed": False, "reason": reason, "can_publish": False}
    fields = {"state", "content", "expected_sha", "sha", "expected_ref", "ref", "now"}
    if not isinstance(request, dict) or set(request) != fields:
        return decline("invalid-confirmation")
    if any(not isinstance(request[key], str) or not re.fullmatch(SHA, request[key])
           for key in ("expected_sha", "sha", "expected_ref", "ref")):
        return decline("invalid-read-binding")
    if request["sha"] != request["expected_sha"] or request["ref"] != request["expected_ref"]:
        return decline("read-binding-mismatch")
    try:
        now = reviewer_lease_time(request["now"])
        expected, observed = request["state"], _reviewer_lease_loads(request["content"])
        reviewer_lease_validate(expected, now)
        reviewer_lease_validate(observed, now)
        # Validation closes both schemas and rejects bool/float for integers.
        # Object equality therefore ignores key order without coercing types.
        if expected != observed:
            return decline("state-mismatch")
    except (ValueError, TypeError, KeyError, RecursionError):
        return decline("invalid-lease-state")
    return {"confirmed": True, "generation": expected["generation"], "can_publish": False}


def require_clean_checkout(root):
    """The validator reads files from disk. HEAD alone cannot attest their contents."""
    from validate_contribution import require
    dirty = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--ignored"],
        cwd=root, timeout=15)
    require(not dirty, "Rejouer depuis une copie propre et isolée de main (python3 -B).")


def replay_first_review(api, root, number, head, base, gate_base):
    """Re-run technical admission for one unchanged V2 submission. No writes or legal verdict."""
    from orchestrator_gate import already_published, changed_tree_paths, evaluate, revision
    from validate_contribution import require
    from verdict_proof import REVIEW_INPUTS, full_diff, require_ancestor, selected_verdict

    number = pr_number(number)
    repo = REVIEWER_LEASE_REPOSITORY
    reviewer = repo.split("/")[0]
    require(all(isinstance(sha, str) and re.fullmatch(SHA, sha) for sha in (head, base, gate_base))
            and gate_base != base, "Révisions du rejeu invalides.")
    require_clean_checkout(root)
    pr = live_pr(api, number, "main")
    require(pr["number"] == number and pr["state"] == "open" and pr.get("draft") is False
            and pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == repo
            and pr["base"]["sha"] == base and pr["head"]["sha"] == head
            and (pr["head"].get("repo") or {}).get("full_name") and pr["changed_files"] == 1
            and pr["user"]["login"] and pr["user"]["login"].casefold() != reviewer.casefold(),
            "La PR de tiers ou ses révisions ne correspondent plus.")
    initial = revision(pr)
    require_ancestor(api, gate_base, base)
    changed = changed_tree_paths(api, gate_base, base)
    require(changed is not None and not changed.intersection(REVIEW_INPUTS)
            and "scripts/measure.py" not in changed
            and not any(p.startswith("corpus/") for p in changed),
            "Corpus, règles ou diff incertains. Attendre le contrôle ordinaire.")

    # Recompute the same technical checks as review.yml, including the live
    # grant, open issue, integrated text, notes and strict gain. A stale
    # acceptance can also yield FIRST_REVIEW, so check the history explicitly.
    event, grant = {}, {}
    result = evaluate(api, root, pr, reviewer, for_merge=False,
                      event_snapshot=event, assignment_snapshot=grant)
    require(result == ("pending", FIRST_REVIEW) and event["selected"] is None,
            "Une première revue sans verdict est requise.")
    path = event["contribution_path"]
    require(grant["mission"] == "simplify" and grant["basis"].startswith("shorten-")
            and grant["status"] == "review" and grant["pr"] == number
            and path == f"contributions/simplify/{grant['unit']}.json"
            and path not in changed and f"contributions/red-team/{grant['unit']}.json" not in changed,
            "Attribution V2 ou fiche de référence modifiée.")
    _, original, candidate = full_diff(api, base, head, path)
    require(original and candidate == ("blob", "100644", event["contribution_blob"]),
            "La modification de la fiche ne correspond pas à la tête examinée.")

    # Commit statuses are shared across PRs. Bind the latest admission to
    # the originating completed run, never just to the bot or the URL suffix.
    require(already_published(api, repo, number, head, gate_base, "main", "pending", FIRST_REVIEW),
            "Admission technique antérieure non confirmée pour cette PR.")
    history = list(all_comments(api, number))
    require(native_requests(history, head) and selected_verdict(history, reviewer) is None,
            "Demande absente pour cette tête ou verdict déjà rendu.")
    require(revision(live_pr(api, number, "main")) == initial, "La PR ou main a avancé pendant le rejeu.")
    require_clean_checkout(root)
    return {"pr": number, "head": head, "base": base, "gate_base": gate_base,
            "contribution_blob": event["contribution_blob"], "path": path,
            "changed_contributions": sorted(p for p in changed if p.startswith("contributions/")),
            "technical_review": "replayed", "can_publish": False}


def reviewer_verdict_preflight(body, contribution, *, head, base):
    """Check a single draft's format using the deployed gate, without authority.

    contribution must already be verified at these revisions. This helper does
    not validate its legal substance, authenticate a reviewer or inspect live
    revisions, assignments, history or the lease. It never writes a comment.
    """
    from orchestrator_gate import DECISION, review_reason_lines, verdict

    def decline(reason):
        return {"valid": False, "decision": None, "reason": reason, "can_publish": False}
    if (not isinstance(body, str) or not isinstance(head, str) or not re.fullmatch(SHA, head)
            or not isinstance(base, str) or not re.fullmatch(SHA, base)):
        return decline("invalid-draft")
    lines = body.strip().splitlines()
    command = DECISION.fullmatch(lines[0]) if lines else None
    if not command:
        return decline("invalid-command")
    if command.groups()[1:] != (head, base):
        return decline("revision-mismatch")
    if (not isinstance(contribution, dict)
            or contribution.get("mission") not in ("simplify", "red-team", "cross-check")):
        return decline("invalid-contribution")
    refs = []
    if contribution["mission"] == "cross-check":
        sources = contribution.get("sources")
        if (not isinstance(sources, list) or not sources
                or any(not isinstance(row, dict) or not isinstance(row.get("article_id"), str)
                       or not re.fullmatch(r"LEGIARTI[0-9]+", row["article_id"]) for row in sources)):
            return decline("invalid-cross-check-sources")
        refs = [row["article_id"] for row in sources]
        if len(set(refs)) != len(refs):
            return decline("invalid-cross-check-sources")
    # The gate deliberately maps malformed motives to corriger. That fallback
    # must not make a malformed draft corriger pass this pre-publication check.
    if len(" ".join(review_reason_lines(lines[1:])).strip()) < 40:
        return decline("insufficient-reasons")
    draft = {"user": {"login": "unpublished-draft"}, "body": body}
    decision = verdict([draft], "unpublished-draft", head, base, refs)
    if decision != command[1]:
        return decline("invalid-verdict-format")
    return {"valid": True, "decision": decision, "reason": None, "can_publish": False}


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


def known_filing_scope(pr):
    """An incomplete file connection cannot erase a persisted acceptance hint."""
    count = pr.get("changedFiles")
    conn = pr.get("files") or {}
    nodes = conn.get("nodes") or []
    return (type(count) is int and (count != 1 or
            (conn.get("pageInfo", {}).get("hasNextPage") is False and len(nodes) == 1
             and isinstance(nodes[0], dict) and bool(nodes[0].get("path")) and bool(nodes[0].get("changeType")))))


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


def background_rest(api):
    remaining = getattr(getattr(api, "usage", None), "remaining", None)
    raw = remaining.get("core") if isinstance(remaining, dict) else None
    return int(raw) if isinstance(raw, str) and raw.isdecimal() else None


def background_repair_ready(api, state, now):
    remaining = background_rest(api)
    if remaining is not None and remaining <= BACKGROUND_REST_FLOOR:
        return False
    # Slow down before the floor, rather than spend the rest of the budget at
    # the same rate. Unknown balance still gets the conservative cadence.
    interval = BACKGROUND_REPAIR_INTERVAL if remaining is not None and remaining > 1000 else 60
    last = state.get("last_background_repair_at")
    return last is None or now - last >= interval


def recent_open_contribution_numbers(ledger, now):
    """Use dispatch visibility only as a scheduling hint. None keeps the live fallback."""
    index = ledger.get("open_contributions")
    if (not isinstance(index, dict) or index.get("schema") != 1 or index.get("complete") is not True
            or not isinstance(index.get("entries"), list)):
        return None
    try:
        for stamp in (ledger.get("updated_at"), index.get("observed_at")):
            if not -60 <= now - reviewer_lease_time(stamp).timestamp() <= 1800:
                return None
    except ValueError:
        return None
    numbers = set()
    for row in index["entries"]:
        if not isinstance(row, dict) or type(row.get("pr")) is not int or row["pr"] <= 0:
            return None
        numbers.add(row["pr"])
    return numbers


def missed_first_gate(row, lease, base, now):
    """Routing only. A reserved V2 refresh may have left its older admission untouched."""
    pair, requested = lease.get("pair"), lease.get("requested_at")
    seen = row.get("first_review_gate_base")
    return (bool(seen) and not row.get("last_verdict") and not lease.get("first_probed")
            and isinstance(pair, list) and len(pair) == 3 and pair[0] == row.get("head")
            and pair[2] == [None, None, None] and isinstance(pair[1], str) and re.fullmatch(SHA, pair[1])
            and base and pair[1] not in (base, seen) and seen != base
            and type(requested) in (int, float) and 0 <= requested <= now - 120
            and now < lease.get("expires", 0))


def v2_routing(row, seen, base, now):
    """Rank one read only. Never infer admission or a legal verdict from a hint."""
    ordinary = (2, 0)
    if row.get("stage") != "v2" or not seen or not base:
        return ordinary
    number = row["pr"]
    head = row.get("checked_head") or seen.get("head")
    verdict = seen.get("last_verdict") or {}
    if verdict.get("decision") == "corriger":
        if head and head not in (verdict.get("head"), seen.get("head"), seen.get("return_selected")):
            return (0, number)
        if head == verdict.get("head") and seen.get("state") == "awaiting_correction":
            # Never suppress a live read indefinitely, even with a stale ledger.
            try:
                if 0 <= now - timestamp(seen["observed_at"]).timestamp() < 6 * 3600:
                    return (3, 0)
            except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                pass
        return ordinary
    gate = seen.get("first_review_gate_base")
    if (verdict or not gate or gate == base or head != seen.get("head")
            or seen.get("first_refresh_selected")):
        return ordinary
    try:
        posted = timestamp(seen["first_review_gate_at"]).timestamp()
        first = timestamp(seen["requested_at"]).timestamp()
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        return ordinary
    if first <= now and posted <= now - DISPATCH_TTL:
        return (1, first)
    return ordinary


def simplify_admission_candidate(api, state, now, skip=()):
    """One bounded round-robin hint for initial, corrective and V2 simplifications.

    The ledger is read-only here. Its cached assignment list grants no authority:
    the selected PR is read live and the gate checks the complete current grant.
    """
    if not background_repair_ready(api, state, now):
        return None
    lane = state.get("simplify_lane", {})
    if not lane or not 0 <= now - lane.get("refreshed_at", 0) < SIMPLIFY_SNAPSHOT_INTERVAL:
        ledger = get_ledger(api)
        if ledger.get("version") != 1 or not isinstance(ledger.get("assignments"), dict):
            raise ValueError("Registre d’attributions incomplet.")
        rows, ambiguous = {}, set()
        for record in ledger["assignments"].values():
            if (not isinstance(record, dict) or record.get("mission") != "simplify"
                    or record.get("status") != "review"):
                continue
            basis = record.get("basis")
            if basis == "initial":
                stage = "initial"
            elif isinstance(basis, str) and basis.startswith("findings-"):
                stage = "findings"
            elif isinstance(basis, str) and basis.startswith("shorten-"):
                stage = "v2"
            else:
                continue
            number, unit, owner = record.get("pr"), record.get("unit"), record.get("owner")
            if (type(number) is not int or number <= 0 or not isinstance(unit, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", unit) or not isinstance(owner, str) or not owner):
                continue
            key = str(number)
            if key in rows:
                ambiguous.add(key)
            rows[key] = {"pr": number, "unit": unit, "owner": owner, "stage": stage}
            checked_head = record.get("checked_head")
            if (stage == "v2" and record.get("file_matches") is True
                    and isinstance(checked_head, str) and re.fullmatch(SHA, checked_head)):
                rows[key]["checked_head"] = checked_head
        for key in ambiguous:
            rows.pop(key, None)
        # A hidden PR retains its grant. Reconsider it on the next snapshot
        # instead of spending the rotating slot on an unavailable submission.
        visible = recent_open_contribution_numbers(ledger, now)
        if visible is not None:
            rows = {key: row for key, row in rows.items() if row["pr"] in visible}
        checked = lane.get("checked", {})
        lane = {"rows": rows, "refreshed_at": now, "next_slot": lane.get("next_slot", 0),
                "checked": {key: value for key, value in checked.items() if key in rows}}
        state["simplify_lane"] = lane
    excluded = set(skip)
    rows = [row for row in lane["rows"].values() if row["pr"] not in excluded]

    def rank(row):
        key = str(row["pr"])
        seen = state.get("substantive_reviews", {}).get(key, {})
        # A first review already dispatched for this head cannot be dispatched
        # again just because main moved. Prefer another lot while it is reserved.
        # Keep every row eligible for live reads, including when all are reserved.
        reserved = bool(seen.get("head") and not seen.get("last_verdict")
                        and same_repair_in_flight(state, row["pr"], seen["head"],
                                                  [None, None, None], now))
        # Spend one existing V2 slot on checking a missed publication. No new
        # scan, and no repeated priority if that live PR read is unavailable.
        lease = state.get("dispatches", {}).get(f"review.yml:{key}", {})
        probe = (reserved and row.get("stage") == "v2" and not lease.get("first_selected")
                 and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 4
                 and missed_first_gate(seen, lease, state.get("worklist_main_sha"), now))
        routing = v2_routing(row, seen, state.get("worklist_main_sha"), now)
        tie = row["pr"] if routing[0] == 1 else lane["checked"].get(key, 0)
        return reserved and not probe, not probe, routing, tie, -row["pr"]

    # Legacy cached rows had no stage and represented V1 only. Retain them
    # until the ordinary five-minute snapshot refresh.
    initial = [row for row in rows if row.get("stage", "initial") == "initial"]
    findings = [row for row in rows if row.get("stage") == "findings"]
    later = [row for row in rows if row.get("stage") == "v2"]
    priority = min(initial or findings, key=rank, default=None)
    v2 = min(later, key=rank, default=None)
    slot = lane.get("next_slot", 0)
    if type(slot) is not int or not 0 <= slot <= SIMPLIFY_V2_SLOT:
        slot = 0
    chosen = (v2 if slot == SIMPLIFY_V2_SLOT else priority) or priority or v2
    # Never waste a slot on a known in-flight head when the other lane can
    # supply an unreserved one. Exact admission and all quota limits remain.
    if priority and v2 and rank(priority)[0] != rank(v2)[0]:
        chosen = v2 if rank(priority)[0] else priority
    if chosen:
        reserved, ordinary, routing, *_ = rank(chosen)
        if not ordinary:
            state["dispatches"][f"review.yml:{chosen['pr']}"]["first_selected"] = True
        elif not reserved and routing[0] in (0, 1):
            # Rotate even when this live read fails. No extra API call.
            seen = state["substantive_reviews"][str(chosen["pr"])]
            if routing[0] == 1:
                seen["first_refresh_selected"] = True
            else:
                seen["return_selected"] = chosen["checked_head"]
        lane["checked"][str(chosen["pr"])] = now
        lane["next_slot"] = (slot + 1) % (SIMPLIFY_V2_SLOT + 1)
    return chosen


def simplify_lane_matches(pr, row, branch):
    return (pr and pr.get("number") == row["pr"] and pr.get("state") == "OPEN"
            and pr.get("isDraft") is False and pr.get("baseRefName") == branch
            and single_filing(pr) and login(pr.get("author")).casefold() == row["owner"].casefold()
            and pr["files"]["nodes"][0]["path"] == f"contributions/simplify/{row['unit']}.json")


def same_repair_in_flight(state, number, head, cause, now):
    lease = state.get("dispatches", {}).get(f"review.yml:{number}", {})
    pair = lease.get("pair", [])
    return len(pair) == 3 and pair[0] == head and pair[2] == cause and lease.get("expires", 0) > now


def remember_recheck(state, number, head, now):
    pending = state.setdefault("pending_rechecks", {})
    key = str(number)
    old = pending.get(key)
    if old and old["head"] == head:
        return
    # Keep the oldest work; the bounded ordinary cursor recovers overflow.
    if old or len(pending) < PENDING_RECHECK_LIMIT:
        pending[key] = {"head": head, "since": old["since"] if old else now}


def terminal_gate_dispatch(runs, repository, branch, number, head, base, prior, now, *, obsolete_sync=False):
    """Identify a failed exact dispatch or a completed, superseded pinned gate."""
    requested = prior.get("requested_at", prior["expires"] - DISPATCH_TTL)
    if type(requested) not in (int, float) or not 0 <= requested <= now.timestamp():
        return None
    consumed = prior.get("failed_run", [0, 0])
    if (not isinstance(consumed, list) or len(consumed) != 2
            or any(type(value) is not int or value < 0 for value in consumed)):
        return None
    matches = {}
    for run in runs:
        if obsolete_sync and isinstance(run, dict) and run.get("path") == ".github/workflows/review.yml":
            title = run.get("display_title")
            if isinstance(title, str) and (
                    (title.split(" ", 2)[:2] == ["revue", f"#{number}"] and run.get("status") != "completed")
                    or (title.startswith(f"revue #{number} {head} ") and
                        (title != f"revue #{number} {head} {base}" or run.get("event") != "workflow_dispatch"))):
                return None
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
    if obsolete_sync:
        # GitHub truncates creation times to seconds. Only the single completed
        # run on the *old* base may match that second. Never release its pair.
        try:
            finished = timestamp(run["updated_at"])
            if not (created <= finished <= now - SIGNAL_DELIVERY and finished.timestamp() > requested):
                return None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        if (len(matches) != 1 or created.timestamp() < int(requested) or run["id"] <= consumed[0]
                or run.get("conclusion") != "success"):
            return None
        return [run["id"], run["run_attempt"]]
    if (created.timestamp() < requested or run["id"] <= consumed[0]
            or run.get("conclusion") not in (
            "failure", "cancelled", "timed_out", "startup_failure")):
        return None
    return [run["id"], run["run_attempt"]]


def superseded_gate_ready(api, runs, repository, branch, pr, base, old, gate, lease, now):
    """Match the superseded dispatch to the latest sealed status, never to a verdict alone."""
    from orchestrator_gate import CHECK
    number, head = pr["number"], pr["headRefOid"]
    match = terminal_gate_dispatch(runs, repository, branch, number, head, old, lease, now,
                                   obsolete_sync=True)
    if (not match or (background_rest(api) or 0) <= BACKGROUND_REST_FLOOR + 4
            or gate.get("targetUrl") != f"https://github.com/{repository}/actions/runs/{match[0]}#base-{old}"
            or direct_gate_pending(runs, repository, branch, pr, base, None, now)):
        return False
    try:
        # A newer direct gate can have an unpinned title. A competing merge
        # can also be waiting on the same PR. Neither permits another refresh.
        issued = timestamp(gate["updatedAt"])
        for run in runs:
            title = run.get("display_title") or ""
            if ([run.get("id"), run.get("run_attempt")] == match
                    and not timestamp(run["created_at"]) <= issued <= timestamp(run["updated_at"])):
                return False
            if (run.get("path") == ".github/workflows/review.yml" and run["id"] != match[0]
                    and title.split(" ", 2)[:2] == ["revue", f"#{number}"]
                    and timestamp(run["updated_at"]).timestamp() >= int(lease["requested_at"])):
                return False
            if (run.get("path") == ".github/workflows/merge-approved.yml"
                    and title.startswith(f"fusion {number} ") and
                    (run["status"] != "completed" or (run["id"] > match[0] and
                     (title != f"fusion {number} {head} {old}" or run["conclusion"] != "success")))):
                return False
        # Statuses are commit-wide. Require this PR's exact linked run and
        # the same proof, independently of the checkpoint and GraphQL view.
        statuses = api.request(f"commits/{head}/statuses?per_page=100")
        current = next((s for s in statuses if s["context"] == CHECK), None)
        return (current and current["state"] == "success" and current["creator"]["type"] == "Bot"
                and current["creator"]["login"] == BOT and current["target_url"] == gate["targetUrl"]
                and current["description"] == gate["description"]
                and timestamp(current["updated_at"]) == issued
                and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 3)
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        return False


def obsolete_sync_ready(api, runs, repository, branch, number, head, prior, lease, now):
    """A synchronization is only a hint to run the full gate on today's base."""
    old_head, old_base = prior[1:3]
    if ((background_rest(api) or 0) <= BACKGROUND_REST_FLOOR + 4 or
            not terminal_gate_dispatch(runs, repository, branch, number, head, old_base, lease, now,
                                       obsolete_sync=True)):
        return False
    try:
        commit = api.request(f"git/commits/{head}")
        return (commit["sha"] == head and [p["sha"] for p in commit["parents"]] == [old_head, old_base]
                and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 3)
    except (KeyError, TypeError, ValueError, OSError):
        return False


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
        for marker in ("first_probed", "accepted_probed"):
            if previous.get(marker):
                dispatches[key][marker] = True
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
    """Recognize a head already admitted and requested for substantive review.

    This is only a routing hint. A pending status cannot authorize a merge, and
    an actual verdict, new head, failed gate or explicit recheck leaves this path.
    """
    head = pr["headRefOid"]
    if (prior and not corrected_head(prior, head)) or not native_requests(history, head):
        return False
    gate = filing_pending_gate(pr, repository)
    if not gate:
        return False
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
    return prior is not None or gate["description"] == FIRST_REVIEW


def filing_pending_gate(pr, repository):
    """Recognize the controller admission status for routing on the observed head."""
    nodes = pr["commits"]["nodes"]
    if not nodes or nodes[0]["commit"]["oid"] != pr["headRefOid"]:
        return None
    gate = (nodes[0]["commit"].get("status") or {}).get("context") or {}
    actor = gate.get("creator") or {}
    if (gate.get("state") == "PENDING" and actor.get("__typename") == "Bot" and login(actor) == BOT
            and gate.get("description") in (FIRST_REVIEW, CORRECTED_REVIEW)
            and re.fullmatch(r"https://github\.com/" + re.escape(repository)
                             + r"/actions/runs/[1-9][0-9]*#base-" + SHA, gate.get("targetUrl") or "")):
        return gate
    return None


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
                    "gate_repair_required": bool(repair), "merge_state": pr.get("mergeStateStatus")}
    if (previous.get("head") == head and previous.get("last_verdict_at") == verdict_at
            and previous.get("last_verdict") == rows[number]["last_verdict"]
            and "priority_checked_at" in previous):
        rows[number]["priority_checked_at"] = previous["priority_checked_at"]
    gate = filing_pending_gate(pr, repository)
    exact = bool(not repair and gate and gate["targetUrl"].endswith("#base-" + base))
    if not prior:
        rows[number]["first_review_ready"] = exact and gate["description"] == FIRST_REVIEW
        # Preserve the actual gate base, not the opening base or the base
        # of a much older native request. This is only a local replay hint.
        grant = state.get("simplify_lane", {}).get("rows", {}).get(number)
        if (requests and gate and gate["description"] == FIRST_REVIEW
                and grant and grant.get("stage") == "v2" and simplify_lane_matches(pr, grant, "main")
                and pr["files"]["nodes"][0]["changeType"] == "MODIFIED"
                and grant["owner"].casefold() != repository.split("/")[0].casefold()):
            gate_base = gate["targetUrl"].split("#base-")[1]
            rows[number]["first_review_gate_base"] = gate_base
            rows[number]["first_review_gate_at"] = gate.get("updatedAt")
            if (previous.get("head") == head and previous.get("first_review_gate_base") == gate_base
                    and previous.get("first_refresh_selected")):
                rows[number]["first_refresh_selected"] = True
    elif (exact and not decision and corrected_head(prior, head)
          and gate["description"] == CORRECTED_REVIEW):
        try:
            rows[number]["returned_review_ready"] = timestamp(prior[0]["updated_at"]) < timestamp(gate["updatedAt"])
        except (AttributeError, KeyError, TypeError, ValueError):
            pass


def accepted_priority(state):
    """Rotate persisted acceptance hints; only a fresh PR read can act on one.

    A new verdict goes before historical hints awaiting their first check. This
    prevents old merged observations from delaying a newly observed acceptance.
    Once checked, even a blocked acceptance yields its place to the others.
    """
    rows = (row for row in state.get("substantive_reviews", {}).values()
            if row.get("state", "").startswith("accepted_"))
    return min(rows, key=lambda row: (row.get("priority_checked_at", 0),
               -timestamp(row.get("last_verdict_at") or row["observed_at"]).timestamp(), row["pr"]), default=None)


def review_worklist(state, now):
    """Give external acceptances, first reviews and returned corrections a fair turn."""
    buckets = [[], [], [], [], [], []]
    waiting_for_gate = []
    replayable = []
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
        if not row["last_verdict"] and row["base"] != state.get("worklist_main_sha", row["base"]):
            row["first_review_ready"] = False
        if not row["last_verdict"] and not row.get("first_review_ready"):
            if row.get("first_review_gate_base"):
                replayable.append(row)
            else:
                waiting_for_gate.append(row)
        else:
            buckets[index].append(row)
    for bucket in buckets:
        bucket.sort(key=lambda row: (row["waiting_since"], row["pr"]))
    # Reserve room for the oldest technical waits even when the artifact is full.
    # Publish those rows after the actionable lanes without changing their age.
    waiting_for_gate.sort(key=lambda row: (row["waiting_since"], row["pr"]))
    replayable.sort(key=lambda row: (row["waiting_since"], row["pr"]))
    lanes = buckets[:5] + [replayable, waiting_for_gate]
    ordered = []
    for index in range(max(map(len, lanes), default=0)):
        for bucket in lanes:
            if index < len(bucket):
                ordered.append(bucket[index])
    ordered.extend(buckets[5])
    held = {row["pr"] for row in waiting_for_gate}
    selected = ordered[:WORKLIST_LIMIT]
    selected.sort(key=lambda row: row["pr"] in held)
    return selected, max(0, len(ordered) - WORKLIST_LIMIT)


def review_admission(items, base, now):
    """Shadow admission: exact fresh candidates, never a verdict or a wake."""
    limit = 3
    selected = []
    seen = set()
    if not isinstance(base, str) or not re.fullmatch(SHA, base):
        return {"mode": "shadow", "complete": False, "candidates": selected}
    for row in items:
        if (row["base"] != base or row["gate_repair_required"]
                or not timedelta(0) <= now - timestamp(row["observed_at"]) <= timedelta(minutes=15)
                or row["state"] not in ("review_needed", "review_requested", "review_overdue")):
            continue
        if row.get("first_review_ready") and row["last_verdict"] is None:
            reason = "first_review"
        elif row.get("returned_review_ready") and row["last_verdict"]:
            reason = "returned_correction"
        else:
            continue
        key = (row["pr"], row["head"], base)
        if key in seen:
            continue
        seen.add(key)
        selected.append(dict(pr=key[0], head=key[1], base=key[2], reason=reason))
        if len(selected) == limit:
            break
    return {"mode": "shadow", "complete": False, "candidates": selected}


def save_review_worklist(state, checkpoint, entries):
    now = datetime.now(timezone.utc)
    items, omitted = review_worklist(state, now)
    # The bounded artifact is a projection, not the lifetime of an acceptance.
    # Keep its routing hint until a fresh read consumes or supersedes it, even
    # when it falls outside the artifact's age or row limits.
    # A rotating artifact must not drop an older V2 routing hint before
    # its turn. Limit these extra observations to the current lane and TTL.
    lane = state.get("simplify_lane", {}).get("rows", {})
    retained = {number: row for number, row in state.get("substantive_reviews", {}).items()
                if row.get("state", "").startswith("accepted_")
                or (lane.get(number, {}).get("stage") == "v2"
                    and now - timestamp(row["observed_at"]) <= WORKLIST_RETENTION)}
    retained.update({str(row["pr"]): row for row in items})
    state["substantive_reviews"] = retained
    document = {"schema": 1, "generated_at": now.isoformat(), "main_sha": state.get("worklist_main_sha"),
                "routing_only": True, "read_before_act": True, "complete": False,
                "last_inspection_at": state.get("last_inspection_at"), "retry_at": state.get("retry_at"),
                "overdue_after_seconds": int(REVIEW_OVERDUE.total_seconds()),
                "observation_retention_seconds": int(WORKLIST_RETENTION.total_seconds()),
                "limit": WORKLIST_LIMIT, "omitted": omitted, "items": items,
                "review_admission": review_admission(items, state.get("worklist_main_sha"), now)}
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


def _status_on_head(pr):
    nodes = pr.get("commits", {}).get("nodes") or []
    if not nodes or nodes[0].get("commit", {}).get("oid") != pr.get("headRefOid"):
        return None
    status = (nodes[0]["commit"].get("status") or {}).get("context") or {}
    if login(status.get("creator")) != BOT:
        return None
    return status


def same_repository_base_drift(pr, base, repository, *, states):
    """True when this head's trusted status only names an older base of this repo."""
    status = _status_on_head(pr)
    if not status or status.get("state") not in states:
        return False
    if status.get("description") in (OWNER_APPROVED, WEBSITE_STATUS):
        return False
    if status.get("state") == "PENDING" and not str(status.get("description") or "").startswith("Dossier conforme."):
        return False
    url = status.get("targetUrl") or ""
    if not url.startswith(f"https://github.com/{repository}/actions/runs/"):
        return False
    return "#base-" in url and not url.endswith(f"#base-{base}")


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
          merge_only_numbers=(), critical_only=False, recheck_numbers=(), retarget_merge=False,
          refresh_base_drift=True, simplify_recheck_numbers=(), merge_signal_base=None):
    scheduled = state is not None
    reminders = 0
    scanned = 0
    merge_sent = False
    first_repair_sent = False
    base_drift_refresh = False
    sync_probed = False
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
            priority_simplify = (scheduled and filing and not targeted and not critical_only
                                 and number in simplify_recheck_numbers
                                 and pr["files"]["nodes"][0]["path"].startswith("contributions/simplify/"))
            if priority_simplify and prior and prior[3] != "accepter" and not corrected_head(prior, head):
                # The reserved slot never replays a rejected/ambiguous unchanged
                # head. A new material head will be observed on a later pass.
                summary.append(f"- #{number} · simplification : correction de cette tête attendue")
                continue
            if priority_simplify and repair:
                # The exact trusted gate, not a premature request, admits this head.
                due = False
            if (scheduled and filing and repair and not targeted and not critical_only
                    and number not in recheck_numbers
                    and state["substantive_reviews"][str(number)].get("first_review_gate_base")):
                # Leave a bounded window for a read-only replay. Do not keep
                # resetting the window on each base change or observation.
                try:
                    age = (now - timestamp(gate["updatedAt"])).total_seconds()
                except (AttributeError, KeyError, TypeError, ValueError):
                    age = None
                if age is not None and 0 <= age < DISPATCH_TTL:
                    state.get("pending_rechecks", {}).pop(str(number), None)
                    state["substantive_reviews"][str(number)]["gate_repair_deferred"] = "first_review_replay"
                    summary.append(f"- #{number} · première revue V2 à recontrôler localement")
                    continue
            first_repair = False
            if (scheduled and filing and repair and not targeted and not critical_only
                    and not priority_simplify and number not in recheck_numbers
                    and awaiting_substantive_review(pr, repository, history, prior)):
                if prior:
                    reason = "corrected_verdict_pending"
                else:
                    # On the same head, coalesce technical repairs across moving bases.
                    # Neither the gate nor expiry of its lease needs a legal verdict.
                    lease = state.get("dispatches", {}).get(f"review.yml:{number}", {})
                    same_head = lease.get("pair", [])[:1] == [head] and lease.get("expires", 0) > now.timestamp()
                    first_repair = True
                    reason = None
                    if same_head:
                        reason = "repair_in_flight"
                    elif first_repair_sent:
                        reason = "repair_budget"
                if reason:
                    state["substantive_reviews"][str(number)]["gate_repair_deferred"] = reason
                    summary.append(f"- #{number} · contrôle différé ({reason})")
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
                failed_run = terminal_gate_dispatch(runs, repository, branch, number, head, base, lease, now)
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
            merge_candidate = (scheduled and not repair and (route == "owner" or decision == "accepter") and gate
                               and (gate["state"] == "SUCCESS" or
                                    (gate["state"] == "FAILURE" and
                                     gate["description"] == "Actualiser la branche de la PR depuis main.")))
            if (merge_candidate and gate["state"] == "SUCCESS"
                    and pr.get("mergeStateStatus") in ("BLOCKED", "DIRTY", "UNKNOWN")):
                # This paid-for GitHub observation cannot authorize a merge, but
                # it can spare the only admission from a known unavailable PR.
                # A FAILURE asking for branch sync still goes to the worker;
                # BEHIND and UNSTABLE also need its existing protected checks.
                reason = "github_" + pr["mergeStateStatus"].lower()
                if filing:
                    state["substantive_reviews"][str(number)]["merge_deferred_reason"] = reason
                summary.append(f"- #{number} · fusion différée ({reason}), acceptation conservée")
                continue
            merge = merge_candidate and not merge_sent
            # Each semantic-wait gate wakes a recheck. Replaying the next open
            # PR there, only because its status still names the previous main,
            # walks all 1 000 filings and exhausts the hourly REST budget.
            # A broad pass still refreshes one acceptance. The explicit target
            # keeps its own repair. A wrong commit, foreign run or failed
            # status is not this drift and still repairs.
            drift_states = ("SUCCESS",) if refresh_base_drift else ("SUCCESS", "PENDING")
            if (repair and not website and not targeted and not priority_simplify
                    and number not in recheck_numbers
                    and same_repository_base_drift(pr, base, repository, states=drift_states)):
                if (refresh_base_drift and decision == "accepter" and not base_drift_refresh
                        and same_repository_base_drift(pr, base, repository, states=("SUCCESS",))):
                    base_drift_refresh = True
                else:
                    repair = False
            # A merge signal for an older base retains its intent only for a
            # legal filing with a latest favorable decision. Offer the current
            # pair to review.yml. This never sends a substantive request: due
            # is already false for a pending repair of a favorable decision.
            repair_acceptance = (retarget_merge and targeted and filing and repair
                                 and prior and prior[3] == "accepter")
            if targeted and not merge and not unbound_owner and not repair_acceptance:
                summary.append(f"- #{number} · aucune fusion à vérifier pour ces versions")
                continue
            if (scheduled and filing and not targeted and not repair and not due and not decision
                    and not pr["comments"]["pageInfo"]["hasPreviousPage"]
                    and gate and gate["state"] == "PENDING"
                    and (gate.get("description") or "").startswith("Dossier conforme.")):
                state.setdefault("quiet", {})[str(number)] = {
                    "revision": observation(pr, base), "until": now.timestamp() + 300}
            retarget_sync = retarget_first = retarget_accepted = False
            if scheduled and filing and repair and not critical_only:
                tick = now.timestamp()
                key = str(number)
                favorable = prior and prior[3] == "accepter"
                active = same_repair_in_flight(state, number, head, cause, tick)
                # #11173: a green refresh can exit without updating the old
                # first-review status when main moves. Confirm the exact terminal
                # attempt before retargeting once. No verdict or status is copied.
                if (active and not prior and not sync_probed and not first_repair_sent
                        and (priority_simplify or number in recheck_numbers)
                        and missed_first_gate(state["substantive_reviews"][key], lease, base, tick)
                        and background_repair_ready(api, state, tick)
                        and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 4):
                    lease["first_probed"] = True
                    sync_probed = True
                    try:
                        predates = timestamp(gate["updatedAt"]).timestamp() < requested
                    except (KeyError, TypeError, ValueError, AttributeError):
                        predates = False
                    if predates and runs is None:
                        runs = recent_runs(api, now)
                    if (predates and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 3
                            and not direct_gate_pending(runs, repository, branch, pr, base, None, now)
                            and terminal_gate_dispatch(runs, repository, branch, number, head,
                                                       lease["pair"][1], lease, now, obsolete_sync=True)):
                        active = False
                        retarget_first = first_repair = True
                        note += " · première revue sans nouveau statut sur l’ancienne base"
                # #11828: the original gate repair succeeded, but main advanced
                # again before the worker could use it. Only its exact stale
                # merge signal may ask for one new gate under this reservation.
                if (active and repair_acceptance and not sync_probed and sealed and prior[1] == head
                        and _status_on_head(pr) and gate["creator"].get("__typename") == "Bot"
                        and merge_signal_base == lease["pair"][1] != base and not lease.get("accepted_probed")
                        and type(lease.get("requested_at")) in (int, float)
                        and 0 <= requested <= tick - SIGNAL_DELIVERY.total_seconds()
                        and admitted(state, "merge-approved.yml", number, [head, merge_signal_base,
                                     ["SUCCESS", gate["description"], decision_version]], tick)
                        and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 5):
                    sync_probed = lease["accepted_probed"] = True
                    if runs is None:
                        runs = recent_runs(api, now)
                    if superseded_gate_ready(api, runs, repository, branch, pr, base, merge_signal_base,
                                             gate, lease, now):
                        active = False
                        retarget_accepted = True
                        note += " · contrôle favorable dépassé avant la fusion"
                # #11317: main advanced during an accepted fork sync. The pinned
                # gate exited cleanly without a status. One retarget is possible
                # only FROM the base named by the verdict, never on every push.
                # The five possible requests are a shared run list, the commit,
                # the live PR and branch, and the gate dispatch.
                if (active and favorable and gate is None and not sync_probed
                        and pr["commits"]["nodes"] and pr["commits"]["nodes"][0]["commit"]["oid"] == head
                        and prior[1] != head and prior[2] != base and lease["pair"][1] == prior[2]
                        and type(requested) in (int, float) and 0 <= requested <= tick - 120
                        and tick >= lease.get("next_sync_probe", 0)
                        and (background_rest(api) or 0) > BACKGROUND_REST_FLOOR + 5):
                    # Share the bounded list. Probe at most twice per reservation
                    # and only one synchronized candidate per inspection.
                    sync_probed = True
                    lease["next_sync_probe"] = lease["expires"] if "next_sync_probe" in lease else tick + 300
                    if runs is None:
                        runs = recent_runs(api, now)
                    if obsolete_sync_ready(api, runs, repository, branch, number, head, prior, lease, now):
                        active = False
                        retarget_sync = True
                        note += " · contrôle synchronisé sans statut sur l’ancienne base"
                # Exact-pair failure recovery above still uses the exact lease.
                # An older base must not trigger a second running gate for the
                # same head and same verdict. A changed verdict is fresh work.
                if active or (not favorable and not background_repair_ready(api, state, tick)):
                    remember_recheck(state, number, head, tick)
                    summary.append(f"- #{number} · contrôle différé (en cours ou budget de fond)")
                    continue
            if scheduled and filing and not repair:
                state.get("pending_rechecks", {}).pop(str(number), None)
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
                try:
                    current = live_pr(api, number, branch)
                except RemoteDisconnected:
                    # Only these final GETs are known to be read-only. A lost
                    # response to a dispatch or comment could hide a write.
                    summary.append(f"- #{number} · incident GitHub (RemoteDisconnected)")
                    failed.append(number)
                    continue
                if ((retarget_sync or retarget_first or retarget_accepted)
                        and (background_rest(api) or 0) <= BACKGROUND_REST_FLOOR + 1):
                    summary.append(f"- #{number} · reprise du contrôle différée pour quota")
                    continue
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
                            "Sur shorten, confronte aussi la fiche intégrée à la base et les notes. "
                            "Vérifie les renvois entrants et sortants et teste la portée des exceptions après regroupement. "
                            "Pour un audit, vérifie les lectures adverses et leurs renvois. "
                            "Pour cross-check, relis les sources de chacun des lots. Cite tous leurs identifiants "
                            "et publie ton propre cas avec les trois lignes prévues dans docs/review.md. "
                            "Rejoue les cas fournis et ajoute un cas limite indépendant. "
                            "Publie un avis motivé en français avec article, faits et résultat, "
                            "même si tu ne trouves aucun défaut. Une réaction seule laisse la revue en attente.\n\n" +
                            MARKER.format(head=head, base=base))
                    ack = api.request(f"issues/{number}/comments", {"body": body})
                    if os.getenv("REVIEW_EVENTS_FILE"):
                        from orchestrator_gate import review_comment_event
                        review_comment_event("review_requested", number, head, base, ack)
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
                        if retarget_accepted:
                            state["dispatches"][f"review.yml:{number}"]["accepted_probed"] = True
                        if retarget_first:
                            state["dispatches"][f"review.yml:{number}"]["first_probed"] = True
                        first_repair_sent = first_repair_sent or first_repair
                        if filing:
                            state.get("pending_rechecks", {}).pop(str(number), None)
                            if not (prior and prior[3] == "accepter"):
                                state["last_background_repair_at"] = datetime.now(timezone.utc).timestamp()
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
        run_id = run.get("id")
        if type(run_id) is int and run_id > 0 and run.get("conclusion") == "success":
            # The direct gate owns exact notifications. A missed notification is
            # recovered by the scheduled sweep, not a new scan for every success.
            entries.append("Contrôle direct réussi · pas de réveil général en double.")
            return []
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
    priority = accepted_priority(state)
    if priority is None and broad_wake and 0 <= now - state.get("last_broad_at", 0) < 60:
        entries.append("Réveil général regroupé avec une inspection réussie depuis moins d’une minute.")
        return []
    if priority is None and heartbeat and 0 <= now - state.get("last_inspection_at", 0) < HEARTBEAT_MAX_AGE:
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
    priority_checked = None
    try:
        api.quota_preflight()
        base = base_tip(api, branch)
        state["worklist_main_sha"] = base
        fetched = {}
        unavailable = object()
        read_failed = []
        def read_pr(number):
            if number not in fetched:
                owner, name = repo.split("/")
                try:
                    data = api.graphql(ONE, {"owner": owner, "name": name, "number": number})
                    fetched[number] = data["data"]["repository"]["pullRequest"]
                except GitHubRateLimit:
                    raise
                except (HTTPError, URLError, RuntimeError) as error:
                    if deferred or (isinstance(error, RuntimeError) and not str(error).startswith("Échec GraphQL :")):
                        raise
                    # A locked/transferred or temporarily unreadable priority
                    # must not become a new head-of-line blocker. Keep its hint,
                    # rotate it, and spend no second read on the same candidate.
                    fetched[number] = unavailable
                    read_failed.append(number)
                    entries.append(f"- #{number} · lecture GitHub indisponible, priorité conservée")
            return fetched[number]

        def initial_rows():
            simplify_rows = []
            if repo == REVIEWER_LEASE_REPOSITORY:
                try:
                    candidate = simplify_admission_candidate(api, state, now, skip=fetched)
                    if candidate:
                        row = read_pr(candidate["pr"])
                        if row is not unavailable and simplify_lane_matches(row, candidate, branch):
                            simplify_rows.append(row)
                except (HTTPError, URLError, ValueError):
                    # An unavailable assignment snapshot must not stall the
                    # existing acceptance lane or the ordinary fair cursor.
                    entries.append("Priorité simplification : inventaire indisponible, file ordinaire conservée.")
            return simplify_rows

        priority_rows = []
        unknown_scope = set()
        if priority is not None and not deferred:
            number = priority["pr"]
            pr = read_pr(number)
            priority_checked = number
            if pr is unavailable:
                pass
            elif (not pr or pr["number"] != number or pr["state"] != "OPEN" or pr.get("isDraft") is not False
                    or pr["baseRefName"] != branch or (known_filing_scope(pr) and not single_filing(pr))):
                state.get("substantive_reviews", {}).pop(str(number), None)
                entries.append(f"- #{number} · priorité acceptée terminée ou périmètre modifié")
            elif not single_filing(pr):
                unknown_scope.add(number)
                entries.append(f"- #{number} · périmètre incomplet, priorité conservée")
            else:
                # The current head may be a worker sync whose exact wake never
                # started. The persisted head is only a hint, never a constraint
                # or a proof: sweep and the protected worker validate it again.
                priority_rows.append(pr)
        if target is not None:
            number, head, expected_base = target
            exact = []
            rest = background_rest(api)
            known = state.get("substantive_reviews", {}).get(str(number), {})
            if (recheck and not deferred and not priority_rows and rest is not None
                    and rest <= BACKGROUND_REST_FLOOR
                    and not known.get("state", "").startswith("accepted_")
                    and type(number) is int and number > 0 and re.fullmatch(SHA, head or "")):
                remember_recheck(state, number, head, now)
                entries.append(f"- #{number} · recontrôle différé ; réserve REST protégée")
                return []
            moved = expected_base != base
            if moved:
                entries.append("La base a avancé depuis le contrôle.")
            if not moved or not deferred:
                pr = read_pr(number)
                # baseRefOid can retain the opening base. The live branch tip above
                # and the worker's independent live reads bind this routing hint.
                if pr is unavailable or number in unknown_scope:
                    pass
                elif (not pr or pr["number"] != number or pr["state"] != "OPEN" or pr["headRefOid"] != head
                        or pr["baseRefName"] != branch):
                    # A superseded notification must not erase a still-open
                    # acceptance, especially after a protected branch sync.
                    if (not pr or pr["number"] != number or pr["state"] != "OPEN"
                            or pr["baseRefName"] != branch):
                        state.get("substantive_reviews", {}).pop(str(number), None)
                    entries.append("La PR a changé depuis le contrôle.")
                elif moved and (pr.get("isDraft") is not False or not single_filing(pr)):
                    entries.append("Priorité du retour non conservée : contribution non confirmée.")
                else:
                    # A stale notification is a priority hint for this same
                    # filing/head. Merge mode still requires an acceptance;
                    # its only additional action can be a fresh gate repair.
                    exact.append(pr)
            if filing_only and (not exact or exact[0].get("isDraft") is not False or not single_filing(exact[0])):
                entries.append("Signal de fiche périmé ou périmètre non confirmé.")
                if not priority_rows:
                    return []
                exact = []
            if deferred:
                if (not exact or pr.get("isDraft") or
                        not critical_target_gate(api, repo, branch, pr, head, base)):
                    entries.append("Réserve de fusion : cible exacte ou contrôle de confiance indisponible.")
                    return ["quota"]
                entries.append("Réserve de fusion : une cible exacte seulement, réconciliation générale différée.")
                return sweep(api, repo, branch, account, exact, entries, state=state, base=base,
                             merge_only=True, critical_only=True)
            # A burst shares the persistent fair cursor, but may advance it
            # only once per cadence. Scheduled/recovery wakes still make progress.
            target_numbers = {number} if exact else set()
            priority_numbers = {row["number"] for row in priority_rows}
            selected = chain(priority_rows, (row for row in exact if row["number"] not in priority_numbers))
            rest = background_rest(api)
            last_fair = state.get("last_target_fair_at")
            allow_fair = ((rest is None or rest > BACKGROUND_REST_FLOOR)
                          and (last_fair is None or now - last_fair >= FAIR_SLICE_INTERVAL))
            # Keep the exact target and pending acceptances first. Reuse the
            # same rotating slot and throttle as a broad inspection, once per
            # fair slice, never during the critical-only recovery above.
            simplify_rows = initial_rows() if allow_fair else []
            if allow_fair:
                fair = candidates(api, repo, branch, state, base, recent_limit=0,
                                  skip=target_numbers | set(fetched))
                state["last_target_fair_at"] = now
            else:
                fair = ()
            errors = sweep(api, repo, branch, account, chain(selected, simplify_rows, fair), entries, state=state, base=base,
                           merge_only_numbers=() if recheck else target_numbers,
                           recheck_numbers=target_numbers if recheck else (),
                           retarget_merge=(moved or bool(priority_numbers & target_numbers)) and not recheck,
                           merge_signal_base=expected_base if moved and not recheck else None,
                           refresh_base_drift=False,
                           simplify_recheck_numbers=tuple(row["number"] for row in simplify_rows))
        else:
            simplify_rows = initial_rows()
            pending_rows = []
            pending = state.get("pending_rechecks", {})
            rest = background_rest(api)
            if pending and background_repair_ready(api, state, now):
                # Reconstruct from live metadata; the stored head is a routing
                # hint and the old base is deliberately not persisted.
                # Keep the original waiting time. An unreadable PR gives up
                # its turn to existing work even if inspections are far apart.
                def pending_order(key):
                    entry = pending[key]
                    return (entry.get("unavailable_at", entry["since"]), entry["since"], int(key))

                for key in sorted(pending, key=pending_order):
                    if int(key) in fetched:
                        continue
                    retry = pending[key].get("unavailable_at")
                    if retry is not None and 0 <= now - retry < UNAVAILABLE_RECHECK_DELAY:
                        continue
                    if state["dispatches"].get(f"review.yml:{key}", {}).get("pair", [])[:1] == [pending[key]["head"]]:
                        continue
                    row = read_pr(int(key))
                    if row is unavailable:
                        pending[key]["unavailable_at"] = now
                        break
                    pending[key].pop("unavailable_at", None)
                    if not row or row.get("state") != "OPEN" or row.get("isDraft") or not single_filing(row):
                        pending.pop(key, None)
                    else:
                        pending_rows.append(row)
                    break
            rows = (candidates(api, repo, branch, state, base,
                               recent_limit=max(0, RECENT_LIMIT - len(fetched)), skip=set(fetched))
                    if rest is None or rest > BACKGROUND_REST_FLOOR else ())
            errors = sweep(api, repo, branch, account, chain(priority_rows, simplify_rows, pending_rows, rows),
                           entries, state=state, base=base,
                           simplify_recheck_numbers=tuple(row["number"] for row in simplify_rows))
        errors = read_failed + errors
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
        checked = state.get("substantive_reviews", {}).get(str(priority_checked))
        if checked and checked.get("state", "").startswith("accepted_"):
            checked["priority_checked_at"] = now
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



# Timing evidence for the existing review queue. Metrics never authorize publication.
import argparse
import base64
import hashlib
import io
import json
import math
import os
import re
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

LATENCY_SHA = re.compile(r"[0-9a-f]{40}\Z")
LATENCY_KINDS = set("""head_observed push_received structurally_ready review_requested review_started
verdict verdict_rectified verdict_invalidated synchronized sync_requested merge_started merged closed
material_return structurally_blocked outside_filing unchanged_contribution""".split())
LATENCY_HEAD_EVENTS = {"head_observed", "push_received", "synchronized", "material_return"}
LATENCY_DECISIONS = {"accepter", "corriger", "refuser", "hors-mandat"}
LATENCY_REPO = "AlexMasmej/code-du-travail"


def latency_time(value):
    if not isinstance(value, str):
        raise ValueError("expected ISO timestamp with UTC offset")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs an offset")
    return parsed.astimezone(timezone.utc)


def latency_stamp(t):
    return t.isoformat().replace("+00:00", "Z")


def latency_evidence(value, repo):
    if not isinstance(value, str):
        return False
    u = urlsplit(value)
    if u.scheme != "https" or u.username or u.password or u.port:
        return False
    base = ("/" if u.netloc == "github.com" else "/repos/" if
            u.netloc == "api.github.com" else None)
    if base is None or "%" in u.path or any(p in {".", ".."} for p in u.path.split("/")):
        return False
    return u.path.casefold().startswith((base + repo + "/").casefold())


def latency_event(e, repo=LATENCY_REPO):
    if not isinstance(e, dict) or type(e.get("schema")) is not int or e["schema"] != 1:
        raise ValueError("unsupported event schema")
    if e.get("kind") not in LATENCY_KINDS or type(e.get("pr")) is not int or e["pr"] < 1:
        raise ValueError("invalid event kind or PR")
    if not LATENCY_SHA.fullmatch(str(e.get("head", ""))):
        raise ValueError("invalid head")
    if "base" in e and not LATENCY_SHA.fullmatch(str(e["base"])):
        raise ValueError("invalid base")
    if not latency_evidence(e.get("evidence_url"), repo) or not e.get("provenance"):
        raise ValueError("missing GitHub evidence or provenance")
    latency_time(e["at"])
    k = e["kind"]
    if k == "push_received" and e["provenance"] not in {"github.push.received", "github.push_event.created_at"}:
        raise ValueError("a commit date, workflow timestamp or observation cannot prove a push")
    if k == "verdict" and (e.get("decision") not in LATENCY_DECISIONS or "base" not in e):
        raise ValueError("verdict needs decision and exact base")
    if k == "verdict_rectified" and not latency_evidence(e.get("supersedes_url"), repo):
        raise ValueError("rectification needs a link to its previous decision")
    if k == "material_return" and (
            not LATENCY_SHA.fullmatch(str(e.get("previous_head", ""))) or e["previous_head"] == e["head"]
            or e.get("material_change") is not True or not latency_evidence(e.get("compare_url"), repo)):
        raise ValueError("returned correction needs an independently compared change")
    if "external" in e and type(e["external"]) is not bool:
        raise ValueError("external must be boolean")
    return dict(e, at=latency_stamp(latency_time(e["at"])))


def latency_summary(values):
    vals = sorted(v for v in values if v is not None)
    return {"n": len(vals), "p50_s": median(vals) if vals else None,
            "p95_s": vals[math.ceil(.95 * len(vals)) - 1] if vals else None}


def latency_difference(a, b):
    if not a or not b:
        return None
    s = (latency_time(b["at"]) - latency_time(a["at"])).total_seconds()
    return int(s) if s >= 0 else None


def latency_facts_once(facts, until, repo):
    # Same observation can appear in adjacent runs. Do not allow one immutable
    # fact to receive different timestamps, bases, or outcomes on retransmission.
    unique = {}
    for raw in facts:
        e = latency_event(raw, repo)
        if latency_time(e["at"]) > until:
            continue
        identity = (e["kind"], e["pr"], e["head"], e["evidence_url"])
        old = unique.get(identity)
        if old:
            # An observation sampled by polling must use an immutable source URL
            # or an event_id identifying its trusted observation, see schema.
            if any(old.get(k) != e.get(k) for k in
                   ("at", "base", "decision", "previous_head", "supersedes_url", "compare_url")):
                raise ValueError("conflicting immutable evidence " + str(identity))
            continue
        unique[identity] = e
    rank = dict(push_received=0, head_observed=1, synchronized=2, material_return=3,
                structurally_ready=4, review_requested=5, review_started=6, verdict=7,
                verdict_invalidated=8, verdict_rectified=9, merge_started=10, merged=11, closed=12)
    return sorted(unique.values(), key=lambda e: (latency_time(e["at"]), rank.get(e["kind"], 5), e["evidence_url"]))


def latency_protected_journey(events, merge):
    """Reconstruct only measured stages on the same PR and unchanged fiche."""
    if (not merge or merge["provenance"] != "worker.parents_verified" or
            not LATENCY_SHA.fullmatch(str(merge.get("merge_sha", ""))) or
            merge.get("parents") != [merge.get("base"), merge["head"]]):
        return None
    origin = latest = request = started = None
    head = base = None
    hops = []
    visited = set()
    def reset():
        nonlocal origin, latest, request, started, head, base, hops, visited
        origin = latest = request = started = head = base = None
        hops, visited = [], set()
    for e in events:
        if e == merge:
            break
        if e["pr"] != merge["pr"] or latency_time(e["at"]) > latency_time(merge["at"]):
            continue
        kind = e["kind"]
        if kind in {"closed", "verdict_invalidated", "material_return"}:
            reset()
        elif kind == "verdict":
            if e["decision"] != "accepter":
                reset()
                continue
            if origin is None or e["head"] != head:
                reset()
                origin, head, visited = e, e["head"], {e["head"]}
            latest, base = e, e["base"]
            if hops and not hops[-1]["reaccept"] and hops[-1]["synchronized"]["head"] == head:
                hops[-1]["reaccept"] = e
        elif origin and kind == "verdict_rectified" and e.get("supersedes_url") == origin["evidence_url"]:
            # A same-outcome rectification starts a fresh episode at that verdict.
            author = latest if latest and latest["evidence_url"] == e["evidence_url"] else None
            reset()
            if author:
                origin = latest = author
                head, base, visited = author["head"], author["base"], {author["head"]}
        elif origin and kind == "sync_requested" and e["head"] == head and e["provenance"] == "worker.update_branch.acknowledged":
            request = e
        elif origin and kind == "synchronized":
            if (e["provenance"] != "worker.parents_and_diff_verified" or
                    e.get("previous_head") != head or e["head"] in visited or
                    not LATENCY_SHA.fullmatch(str(e.get("contribution_blob", ""))) or
                    not LATENCY_SHA.fullmatch(str(e.get("base", ""))) or
                    (hops and e["contribution_blob"] != hops[-1]["synchronized"]["contribution_blob"])):
                reset()
                continue
            # Request and observation must be from the same worker attempt.
            req = request if request and request.get("base") == e["base"] and request["evidence_url"] == e["evidence_url"] else None
            hops.append({"requested": req, "synchronized": e, "reaccept": None,
                         "request_to_sync_s": latency_difference(req, e)})
            head, base, started, request = e["head"], e["base"], None, None
            visited.add(head)
        elif (origin and kind == "merge_started" and e["provenance"] == "worker.protected_merge.started" and
              (e["head"], e.get("base"), e["evidence_url"]) == (merge["head"], merge.get("base"), merge["evidence_url"])):
            started = e
    if not origin or (head, base) != (merge["head"], merge.get("base")):
        return None
    exact = next((e for e in events if e["kind"] == "merged" and
                  e["provenance"] in {"github.pull_request.merged_at", "github.merged_at"} and
                  (e["pr"], e["head"], e.get("base"), e.get("merge_sha")) ==
                  (merge["pr"], merge["head"], merge["base"], merge["merge_sha"]) and
                  latency_time(origin["at"]) <= latency_time(e["at"]) <= latency_time(merge["at"])), None)
    for hop in hops:
        hop["sync_to_reaccept_s"] = latency_difference(hop["synchronized"], hop["reaccept"])
    return {"initial_accept": origin, "latest_accept": latest, "sync_stages": hops,
            "merge_started": started, "merge_observed": merge, "exact_merge": exact,
            "initial_accept_to_exact_merge_s": latency_difference(origin, exact),
            "initial_accept_to_observation_s": latency_difference(origin, merge),
            "initial_accept_to_merge_start_s": latency_difference(origin, started),
            "last_sync_to_observation_s": latency_difference(hops[-1]["synchronized"], merge) if hops else None,
            "merge_start_to_observation_s": latency_difference(started, merge)}


def latency_report(facts, as_of, *, current_heads=None, repo=LATENCY_REPO, coverage_start=None, coverage_verified=False, depth_history=()):
    end = latency_time(as_of)
    facts = latency_facts_once(facts, end, repo)
    # Identify changed outcomes on the same immutable pair. The cause requires
    # explicit trusted adjudication; never equate every edit with a misreading.
    explicit = {(e["pr"], e["head"], e.get("supersedes_url")) for e in facts
                if e["kind"] == "verdict_rectified"}
    latest_pair, inferred = {}, []
    for e in facts:
        if e["kind"] != "verdict":
            continue
        key = (e["pr"], e["head"], e["base"])
        old = latest_pair.get(key)
        if old and old["decision"] != e["decision"] and (e["pr"], e["head"], old["evidence_url"]) not in explicit:
            inferred.append(dict(e, kind="verdict_rectified", reason=None,
                          provenance="same_exact_pair_changed_decision", supersedes_url=old["evidence_url"]))
        latest_pair[key] = e
    facts = latency_facts_once(facts + inferred, end, repo)
    by_head = defaultdict(list)
    by_pr = defaultdict(list)
    for e in facts:
        by_head[(e["pr"], e["head"])].append(e)
        by_pr[e["pr"]].append(e)
    exact_depth = current_heads is not None
    if current_heads is not None:
        # Must come from a fresh authoritative enumeration, never the routing worklist.
        current_heads = {int(k): v for k, v in current_heads.items()}
        if any(not LATENCY_SHA.fullmatch(v) for v in current_heads.values()):
            raise ValueError("invalid current head")
        keys = set(by_head) | set(current_heads.items())
    else:
        keys = set(by_head)
        current_heads = {}
    rows = []
    for pr, head in sorted(keys):
        history = by_head.get((pr, head), [])
        first = lambda kinds: next((e for e in history if e["kind"] in kinds), None)
        push = first({"push_received"})
        seen = first({"head_observed", "synchronized", "push_received"})
        ready = first({"structurally_ready"})
        request = first({"review_requested"})
        start = first({"review_started"})
        decs = [e for e in history if e["kind"] == "verdict"]
        dec = decs[0] if decs else None
        ret = first({"material_return"})
        return_unresolved = False
        prev = next((e for e in reversed(by_pr[pr]) if ret and e["kind"] == "verdict"
                     and e["head"] == ret["previous_head"] and latency_time(e["at"]) <= latency_time(ret["at"])), None)
        if not ret and (seen or ready):
            origin = seen or ready
            prior = next((e for e in reversed(by_pr[pr]) if e["kind"] == "verdict" and
                          e["head"] != head and latency_time(e["at"]) <= latency_time(origin["at"])), None)
            if prior and prior["decision"] == "corriger":
                older = next((e for e in by_head.get((pr, prior["head"]), []) if
                    e["kind"] == "structurally_ready" and e.get("contribution_digest")), None)
                same_content = bool(older and ready and older.get("contribution_path") and
                                    older["contribution_path"] == ready.get("contribution_path") and
                                    re.fullmatch("[a-f0-9]{64}", str(ready.get("contribution_digest", ""))) and
                                    older.get("contribution_digest") == ready.get("contribution_digest"))
                return_unresolved = not first({"synchronized", "unchanged_contribution"}) and not same_content
                if (older and ready and older.get("contribution_path")
                    and older["contribution_path"] == ready.get("contribution_path")
                    and re.fullmatch("[a-f0-9]{64}", str(ready.get("contribution_digest", "")))
                    and re.fullmatch("[a-f0-9]{64}", str(older.get("contribution_digest", "")))
                    and older["contribution_digest"] != ready["contribution_digest"]):
                    ret, prev = ready, prior
                    return_unresolved = False
        returned = bool(ret and prev and prev["decision"] == "corriger")
        if ret and not returned:
            return_unresolved = True
        decisions_before = [e for e in by_pr[pr] if e["kind"] == "verdict" and
                            (e["head"] != head and seen and latency_time(e["at"]) <= latency_time(seen["at"]))]
        first_accept = next((e for e in decs if e["decision"] == "accepter"), None)
        merged = first({"merged"})
        worker_merge = next((e for e in history if e["kind"] == "merged" and e["provenance"] == "worker.parents_verified"), None)
        journey = latency_protected_journey(by_pr[pr], worker_merge)
        applicable_merge = next((e for e in reversed(decs) if merged and latency_time(e["at"]) <= latency_time(merged["at"])), None)
        accepted_merge = next((e for e in reversed(decs) if e == applicable_merge and merged and e["decision"] == "accepter"
                               and merged.get("base") and e["base"] == merged["base"]
                               and latency_time(e["at"]) <= latency_time(merged["at"])), None)
        last_dec = decs[-1] if decs else None
        stale = bool(last_dec and any(e["kind"] == "verdict_invalidated" and
                          latency_time(e["at"]) >= latency_time(last_dec["at"]) and e.get("base") == last_dec["base"]
                          for e in history))
        # Readiness after a verdict is not evidence that it was ready beforehand.
        structural = next((e for e in reversed(history) if e["kind"] in {"structurally_ready", "structurally_blocked"}), None)
        blocked = structural and structural["kind"] == "structurally_blocked"
        stage = ("outside_legal_filing" if first({"outside_filing"}) else "merged" if merged else "closed" if first({"closed"}) else
                 "revalidation" if stale else {"corriger": "waiting_author",
                 "accepter": "accepted_waiting_merge", "refuser": "refused", "hors-mandat": "outside_mandate"}.get(
                     last_dec and last_dec["decision"]) or
                 ("structurally_blocked" if blocked else
                  "waiting_author" if first({"unchanged_contribution"}) and not returned else
                  "ready_waiting_verdict" if ready else "structural_state_unknown"))
        category = next((("external" if e["external"] else "internal") for e in history if "external" in e), "unknown")
        durations = {
            "push_to_ready": latency_difference(push, ready), "observation_to_ready": latency_difference(seen, ready),
            "push_to_verdict": latency_difference(push, dec), "observation_to_verdict": latency_difference(seen, dec),
            "ready_to_review_request": latency_difference(ready, request),
            "ready_to_review_start": latency_difference(ready, start),
            "accept_to_sync_request": latency_difference(first_accept, first({"sync_requested"})),
            "accept_to_merge_start": latency_difference(accepted_merge or first_accept, first({"merge_started"})),
            "ready_to_verdict": latency_difference(ready, dec), "request_to_review_start": latency_difference(request, start),
            "review_start_to_verdict": latency_difference(start, dec),
            "previous_corriger_to_push": latency_difference(prev, push) if returned else None,
            "previous_corriger_to_observation": latency_difference(prev, seen) if returned else None,
            "accept_to_exact_merge": latency_difference(accepted_merge, merged) if merged and
                            merged["provenance"] in {"github.pull_request.merged_at", "github.merged_at"} else None,
            "accept_to_verified_merge_observation": latency_difference(accepted_merge, merged),
            "merge_start_to_exact_merge": latency_difference(first({"merge_started"}), merged)
                            if accepted_merge and merged["provenance"] in {"github.pull_request.merged_at", "github.merged_at"} else None,
            "initial_accept_to_protected_exact_merge": journey["initial_accept_to_exact_merge_s"] if journey else None,
            "initial_accept_to_protected_merge_observation": journey["initial_accept_to_observation_s"] if journey else None,
            "initial_accept_to_protected_merge_start": journey["initial_accept_to_merge_start_s"] if journey else None,
            "last_sync_to_protected_merge_observation": journey["last_sync_to_observation_s"] if journey else None,
            "protected_merge_start_to_observation": journey["merge_start_to_observation_s"] if journey else None}
        rows.append({"pr": pr, "head": head, "current": current_heads.get(pr) == head,
                     "return_unclassified": return_unresolved and not dec,
                     "category": category, "review_type": "returned_correction" if returned else
                     "synchronization" if first({"synchronized"}) else
                     "another_head" if decisions_before else "first_observed",
                     "stage": stage, "durations_s": durations,
                     "pending_ready_age_s": latency_difference(ready, {"at": latency_stamp(end)}) if
                     stage == "ready_waiting_verdict" else None,
                     "first_push": push, "first_observation": seen, "first_ready": ready,
                     "previous_corriger": prev if returned else None, "return_evidence": ret if returned else None,
                     "first_decision": dec, "last_decision": last_dec, "first_accept": first_accept,
                     "protected_merge_journey": journey, "merged": merged, "decision_count": len(decs),
                     "rectifications": [e for e in history if e["kind"] == "verdict_rectified"]})
    current = [r for r in rows if r["current"]]
    unresolved = [r["pr"] for r in current if
        r["stage"] == "structural_state_unknown" or r["return_unclassified"] or
        r["stage"] in {"closed", "merged"}]  # canonical inventory contradicts a terminal fact
    coverage_verified = bool(coverage_verified and exact_depth and not unresolved)
    tkeys = set().union(*(r["durations_s"].keys() for r in rows)) if rows else set()
    summaries = lambda rs: {k: latency_summary(r["durations_s"][k] for r in rs) for k in sorted(tkeys)}
    coverage = (end-latency_time(coverage_start)).total_seconds() if coverage_start else None
    depths = dict(Counter(r["stage"] for r in current))
    corrections_pending = [r for r in current if r["review_type"] == "returned_correction"
                           and r["stage"] == "ready_waiting_verdict"]
    # A digest-verified material return to the last corrected contribution has
    # priority, then earliest first conformity of that head across all bases.
    queue = latency_fifo(rows)
    rounds = {str(pr): len({e["head"] for e in events if e["kind"] == "verdict" and
                 e["decision"] == "corriger"}) for pr, events in sorted(by_pr.items())
                 if any(e["kind"] == "verdict" for e in events)}
    history = list(depth_history)
    current_snap = {"at": latency_stamp(end), "complete": bool(exact_depth and coverage_verified),
                    "depth": depths, "corrections_waiting": len(corrections_pending)}
    history.append(current_snap)
    goals = latency_objectives(rows, facts, rounds, history, end, coverage_start, coverage_verified)
    return {"schema": 1, "unreconciled_current_prs": unresolved, "inventory_present": exact_depth, "as_of": latency_stamp(end), "coverage_start": coverage_start,
            "coverage_verified": coverage_verified, "coverage_seconds": coverage,
            "coverage_48h": bool(coverage_verified and coverage is not None and coverage >= 48*3600),
            "coverage_3d": bool(coverage_verified and coverage is not None and coverage >= 72*3600),
            "latencies": summaries(rows), "returned_corrections": summaries([r for r in rows
                                        if r["review_type"] == "returned_correction"]),
            "depth_observed": depths if exact_depth else None,
            "depth_history": history, "fifo": queue, "objectives": goals,
            "pending_ready_age": latency_summary(r["pending_ready_age_s"] for r in current),
            "corrected_structurally_ready_waiting": len(corrections_pending),
            "corrected_heads_still_waiting": sum(r["review_type"] == "returned_correction"
                 and r["stage"] in {"ready_waiting_verdict", "structural_state_unknown"} for r in current),
            "rectifications": [e for e in facts if e["kind"] == "verdict_rectified"],
            "corriger_rounds_per_pr": rounds,
            "rows": rows, "notes": ["Observation timestamps bound receipt; they are never push timestamps.",
              "Percentiles use the observed nonnegative intervals, median and nearest-rank p95.",
              "Pending ages are right-censored; they are not added to completed latencies."]}


def latency_fifo(rows):
    ready = [r for r in rows if r["current"] and r["stage"] == "ready_waiting_verdict"]
    ready.sort(key=lambda r: (r["review_type"] != "returned_correction",
                              latency_time(r["first_ready"]["at"]), r["pr"], r["head"]))
    return [{"pr": r["pr"], "head": r["head"], "first_ready": r["first_ready"]["at"],
             "correction": r["review_type"] == "returned_correction"} for r in ready]


def latency_cohort(rows, facts, begin, until):
    """Separate service of pre-existing stock from latency of new admissions."""
    active = [r for r in rows if r["review_type"] != "synchronization"]
    completed = [r for r in active if r["first_decision"] and
                 begin <= latency_time(r["first_decision"]["at"]) < until]
    arrivals = [r for r in active if r["first_ready"] and
                begin <= latency_time(r["first_ready"]["at"]) < until]
    decided = [r for r in arrivals if r["first_decision"] and
               latency_time(r["first_decision"]["at"]) < until]
    pending = [r for r in arrivals if not r["first_decision"] or
               latency_time(r["first_decision"]["at"]) >= until]
    stage_keys = sorted({k for r in rows for k in r["durations_s"]})

    def stages(rs):
        # Only report through-verdict stages for the verdict cohort. A later
        # merge must never appear as if it occurred before this observation cut.
        return {k: latency_summary(r["durations_s"][k] for r in rs)
                for k in stage_keys if not ("merge" in k or "sync" in k)}

    merged = [r for r in rows if r["merged"] and begin <= latency_time(r["merged"]["at"]) < until]
    rounds = {}
    for e in facts:
        if e["kind"] == "verdict" and begin <= latency_time(e["at"]) < until:
            bucket = rounds.setdefault(str(e["pr"]), set())
            if e["decision"] == "corriger":
                bucket.add(e["head"])
    counts = {k: len(v) for k, v in rounds.items()}
    retired = [r for r in completed if r["first_ready"] and latency_time(r["first_ready"]["at"]) < begin]
    return {
        "from": latency_stamp(begin), "until_exclusive": latency_stamp(until),
        "verdicts": len(completed), "older_admissions_served": len(retired),
        "completed_stage_seconds": stages(completed),
        "admissions": len(arrivals), "admissions_decided_within_window": len(decided),
        "newly_admitted_decided_stage_seconds": stages(decided),
        # Undecided includes superseded/closed heads; it is not the live backlog.
        "admitted_without_observed_verdict_at_cut": len(pending),
        "undecided_age_seconds": latency_summary(
            (until-latency_time(r["first_ready"]["at"])).total_seconds() for r in pending),
        "merged": len(merged), "merged_stage_seconds": {
            k: latency_summary(r["durations_s"][k] for r in merged)
            for k in stage_keys if "merge" in k or "sync" in k},
        "corriger_rounds_in_window_by_pr": counts,
        "median_rounds_in_window": median(counts.values()) if counts else None,
        "rectifications": [e for e in facts if e["kind"] == "verdict_rectified" and
                           begin <= latency_time(e["at"]) < until],
    }


def latency_objectives(rows, facts, rounds, snapshots, end, coverage_start, trusted_coverage):
    # Every snapshot is a sample. Gaps may hide backlog. A polling-only
    # collector cannot certify a continuous period and must leave verified=false.
    snapshots = [s for s in snapshots if latency_time(s["at"]) <= end]
    begin = latency_time(coverage_start) if coverage_start else None
    known = bool(trusted_coverage and begin and begin <= end)
    def since(a, b):
        completed = [r for r in rows if r["review_type"] != "synchronization" and r["first_decision"] and
                     a <= latency_time(r["first_decision"]["at"]) < b]
        eligible = latency_summary(r["durations_s"]["ready_to_verdict"] for r in completed)
        samples = [s for s in snapshots if a <= latency_time(s["at"]) < b]
        points = [a] + sorted(latency_time(s["at"]) for s in samples) + [b]
        # A snapshot at midnight belongs only to the new day. The adjacent day
        # still needs observations throughout, including both endpoints.
        dense = all((y-x).total_seconds() <= 1200 for x, y in zip(points, points[1:]))
        rect = [e for e in facts if e["kind"] == "verdict_rectified" and a <= latency_time(e["at"]) < b]
        errors = [e for e in rect if e.get("reason") == "reviewer_misread"]
        unclassified = [e for e in rect if e.get("reason") is None]
        complete = (known and begin <= a and samples and dense and all(s.get("complete") for s in samples)
                    and eligible["n"] == len(completed))
        ok = bool(complete and eligible["n"] and eligible["p50_s"] < 900
                  and all(s["corrections_waiting"] == 0 for s in samples) and not errors and not unclassified)
        return {"from": latency_stamp(a), "until_exclusive": latency_stamp(b), "ready_to_verdict": eligible,
                "stages": latency_cohort(rows, facts, a, b), "verdicts_observed": len(completed), "queue_samples": len(samples),
                "backlog_max_observed": max((s["corrections_waiting"] for s in samples), default=None),
                "reviewer_misreads": len(errors), "unclassified_rectifications": len(unclassified),
                "coverage_complete": bool(complete), "meets_daily_done": ok}
    # The three adjacent full UTC calendar days are fixed and reproducible.
    midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [since(midnight - timedelta(days=i), midnight - timedelta(days=i-1)) for i in (3, 2, 1)]
    window_rows = [r for r in rows if r["first_decision"] and
                   (not begin or latency_time(r["first_decision"]["at"]) >= begin)]
    target = latency_summary(r["durations_s"]["ready_to_verdict"] for r in window_rows)
    all_samples = snapshots
    snapshots = sorted([s for s in snapshots if not begin or latency_time(s["at"]) >= begin],
                       key=lambda s: latency_time(s["at"]))
    # Traverse the final contiguous clean suffix once. A later coverage reset
    # can never move the owner's deadline or erase a recorded failure.
    stable_zero = None
    previous = None
    for snap in reversed(snapshots):
        at = latency_time(snap["at"])
        if (not snap.get("complete") or snap["corrections_waiting"] != 0 or
                (previous and (previous-at).total_seconds() > 1200)):
            break
        stable_zero = snap
        previous = at
    deadline = latency_time("2026-12-08T09:12:00Z")
    deadline_outcome = None
    if end >= deadline:
        if any(s.get("complete") and s["corrections_waiting"] > 0 and
               latency_time(s["at"]) >= deadline for s in all_samples):
            deadline_outcome = False
        elif known and stable_zero and latency_time(stable_zero["at"]) <= deadline:
            deadline_outcome = True
    rollout = latency_time("2026-12-06T09:24:04Z")
    return {"since_rollout": (latency_cohort(rows, facts, rollout, end + timedelta(microseconds=1))
                              if end >= rollout else None),
            "cohort": "first decisions on observed heads; censored and missing shown separately",
            "p50_lt_15m": target["p50_s"] < 900 if target["n"] else None,
            "p95_lt_1h": target["p95_s"] < 3600 if target["n"] else None,
            "rounds_median": median(rounds.values()) if rounds else None,
            "rounds_median_le_1": median(rounds.values()) <= 1 if rounds else None,
            "backlog_zero_since_observed": stable_zero["at"] if stable_zero else None,
            "backlog_48h_deadline": latency_stamp(deadline),
            "backlog_zero_by_48h_and_still_zero": deadline_outcome,
            "misread_reversals": [e for e in facts if e["kind"] == "verdict_rectified"
                                  and e.get("reason") == "reviewer_misread"],
            "days_utc": days, "done_3d": all(d["meets_daily_done"] for d in days)}


LATENCY_WORKFLOWS = {".github/workflows/" + n + ".yml" for n in ("review", "review-sweep", "merge-approved")}
LATENCY_NAME = re.compile(r"review-latency-v1-([0-9]+)-([0-9]+)\Z")
LATENCY_REPORT = re.compile(r"review-latency-report-v1-([0-9]+)-([0-9]+)\Z")
LATENCY_BYTES = 16 * 1024 * 1024


class LatencyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError("non-TLS artifact redirect")
        follow = super().redirect_request(req, fp, code, msg, headers, newurl)
        if follow is not None:
            follow.remove_header("Authorization")
        return follow


def latency_member(data, filename):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        found = [x for x in archive.infolist() if x.filename == filename]
        if len(found) != 1 or found[0].file_size > LATENCY_BYTES:
            raise ValueError("missing or oversized artifact member")
        with archive.open(found[0]) as fp:
            data = fp.read(LATENCY_BYTES+1)
        if len(data) > LATENCY_BYTES:
            raise ValueError("uncompressed artifact too large")
    return data.decode("utf-8")


def latency_archived_gate(fetch, repo, number, status, base):
    """Identify a legacy job for measurement only. No authority for a live gate."""
    url = status.get("target_url", "")
    match = re.fullmatch(re.escape(f"https://github.com/{repo}/actions/runs/") +
                         r"([1-9][0-9]*)#base-" + re.escape(base), url)
    if not match or not LATENCY_SHA.fullmatch(base):
        return False
    rid = int(match[1])
    run = fetch(f"actions/runs/{rid}")
    if (run.get("id") != rid or run.get("run_attempt") != 1 or
            run.get("path") != ".github/workflows/review.yml" or
            run.get("head_branch") != "main" or run.get("head_sha") != base or
            run.get("repository", {}).get("full_name") != repo or
            run.get("head_repository", {}).get("full_name") != repo or
            run.get("display_title") not in {"Orchestrateur des contributions", "revue #signal"}):
        return False
    jobs = fetch(f"actions/runs/{rid}/attempts/1/jobs?per_page=100")
    gates = [j for j in jobs["jobs"] if j.get("name") == "gate"]
    if jobs.get("total_count") != len(jobs["jobs"]) or len(gates) != 1:
        return False
    job = gates[0]
    stamped = latency_time(status["created_at"])
    if (job.get("run_id") != rid or job.get("head_sha") != base or
            job.get("status") != "completed" or not
            latency_time(job["started_at"]) <= stamped <= latency_time(job["completed_at"])):
        return False
    raw = fetch(f"actions/jobs/{int(job['id'])}/logs", binary=True).decode("utf-8-sig")
    # Read only the environment preamble of the trusted gate invocation.
    # PR text written elsewhere in the log is never evidence for its PR number.
    context, numbers, outcomes = False, [], []
    expected = "Contrôle " + status["state"] + " : " + status["description"]
    for line in raw.splitlines():
        t, _, msg = line.partition(" ")
        if msg.startswith("##[group]"):
            context = msg.startswith("##[group]Run python3 -I ") and "run_module('orchestrator_gate'" in msg
        elif msg.startswith("##[endgroup]"):
            context = False
        elif context and msg.startswith("  PR_NUMBER: "):
            numbers.append(msg.removeprefix("  PR_NUMBER: "))
        elif not context and msg == expected:
            outcomes.append(latency_time(t))
    return (numbers == [str(number)] and len(outcomes) == 1 and
            abs((outcomes[0]-stamped).total_seconds()) <= 10)


def latency_backfill(fetch, repo, pr, reviewer, now, prior):
    """Bounded, read-only. A verdict, an immutable file and a status are separate proofs."""
    from orchestrator_gate import DECISION
    from verdict_proof import selected_verdict
    n, head = pr["number"], pr["head"]["sha"]
    root = f"https://github.com/{repo}"
    external = (pr["head"].get("repo") or {}).get("full_name") != repo
    def record(kind, at, url, provenance, **kw):
        return latency_event(dict(schema=1, pr=n, head=head, kind=kind, at=at,
                             evidence_url=url, provenance=provenance, external=external, **kw), repo)
    def pages(path, maximum):
        data = []
        for i in range(1, maximum+1):
            rows = fetch(f"{path}?per_page=100&page={i}")
            if not isinstance(rows,list): raise ValueError("bad REST collection")
            data += rows
            if len(rows) < 100: return data
        raise ValueError("bounded history incomplete")
    details = fetch(f"pulls/{n}")
    if (details["state"] != "open" or details["base"]["ref"] != "main" or
            details["head"]["sha"] != head or not LATENCY_SHA.fullmatch(head)):
        raise ValueError("PR changed")
    changed = details["changed_files"]
    if type(changed) is not int or not 0 < changed <= 100: raise ValueError("unknown diff")
    files = fetch(f"pulls/{n}/files?per_page=100")
    if len(files) != changed: raise ValueError("incomplete diff")
    legal_files = [f for f in files if CONTRIBUTION_PATH.fullmatch(f.get("filename",""))
                   or CONTRIBUTION_PATH.fullmatch(f.get("previous_filename",""))]
    fact_url = f"{root}/pull/{n}/files/{head}"
    def confirm(result):
        fresh = fetch(f"pulls/{n}")
        if (fresh["head"]["sha"] != head or fresh["state"] != "open"
            or fresh["base"]["sha"] != details["base"]["sha"]
            or fresh.get("updated_at") != details.get("updated_at")):
            raise ValueError("PR moved during backfill")
        return result
    if not legal_files:
        # Only a complete diff can exclude an ADMIN or unrelated maintenance PR.
        return confirm([record("outside_filing",now,fact_url,"github.pull_files.complete",base=details["base"]["sha"])])
    if not single_filing({"changedFiles":changed,"files":{"pageInfo":{"hasNextPage":False},
                         "nodes":[{"path":f["filename"],"changeType":{"added":"ADDED","modified":"MODIFIED"}.get(f["status"])}
                                  for f in files]}}):
        # Mixed files or a rename are not equivalent to an independent ADMIN PR.
        # Keep coverage unknown; a repairable file must not disappear.
        raise ValueError("legal contribution with mixed or unsupported diff")
    path = legal_files[0]["filename"]
    docs = {}
    def doc(ref):
        if ref in docs: return docs[ref]
        if len(docs) >= 3: raise ValueError("historical file budget reached")
        data=fetch(f"contents/{path}?ref={ref}")
        if data.get("encoding") != "base64" or data.get("path") != path: raise ValueError("unverified contents")
        raw=base64.b64decode("".join(data["content"].split()),validate=True)
        digest=hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
        if digest != data["sha"]: raise ValueError("bad Git blob")
        docs[ref] = json.loads(raw)
        return docs[ref]
    cs = pages(f"issues/{n}/comments", 3)
    if any(not isinstance(c.get("id"),int) for c in cs): raise ValueError("ambiguous comments")
    verified=[]
    for c in cs:
        if (c.get("user") or {}).get("login","").casefold() != reviewer.casefold(): continue
        first=(c.get("body") or "").strip().splitlines()[:1]
        if not first or not first[0].startswith("/orchestrateur"): continue
        match=DECISION.fullmatch(first[0])
        cross_refs=()
        if match and match[1]=="accepter" and path.startswith("contributions/cross-check/"):
            candidate=doc(match[2])
            if candidate.get("mission") != "cross-check" or not candidate.get("sources"):
                raise ValueError("unproven cross-check references")
            cross_refs=tuple(source["article_id"] for source in candidate["sources"])
        parsed = selected_verdict([c], reviewer, cross_refs)
        if (not parsed or not parsed[1] or c.get("created_at") != c.get("updated_at")
                or not DECISION.fullmatch(first[0]) or parsed[3] != DECISION.fullmatch(first[0])[1]):
            raise ValueError("edited or malformed reviewer decision")
        verified.append(parsed)
    out=[]
    for c,h,b,d in verified:
        ef=record("verdict",c["created_at"],f"{root}/pull/{n}#issuecomment-{c['id']}",
                  "github.issue_comment.created_at",decision=d,base=b)
        ef["head"]=h
        out.append(ef)
    latest=verified[-1] if verified else None
    statuses = pages(f"commits/{head}/statuses",2)
    gate=[x for x in statuses if x.get("context")=="orchestrateur/revue" and
          (x.get("creator") or {}).get("login")=="github-actions[bot]"]
    gate.sort(key=lambda x:(latency_time(x["created_at"]),x["id"]))
    trusted = {}
    class Read:
        request = staticmethod(fetch)
    def gate_base(st):
        url = st.get("target_url","")
        b = url.rsplit("#base-",1)[-1]
        if not LATENCY_SHA.fullmatch(b): return None
        if url not in trusted:
            trusted[url] = (bound_gate_run(Read(), repo, n, head, b, "main", url)
                            or latency_archived_gate(fetch, repo, n, st, b))
        return b if trusted[url] else None
    ready = next((x for x in gate if x.get("description","").startswith("Dossier conforme.")),None)
    if ready:
        base=gate_base(ready)
        if not base: raise ValueError("first conformity run not bound to PR and base")
        out.append(record("structurally_ready",ready["created_at"],ready["target_url"],
                          "trusted_gate.status.created_at",base=base,contribution_path=path))
    latest_st = gate[-1] if gate else None
    if latest_st and latest_st.get("state") in ("error","failure") and not latest_st.get("description","").startswith("Dossier conforme."):
        base=gate_base(latest_st)
        structural_refusal = (latest_st.get("description") or "") in {
            "La PR doit modifier exactement une fiche de mission.", "Fiche absente de l'arbre proposé.",
            "Fiche vide ou supérieure à 512 Kio.", "L’attribution est fermée.",
            "Une autre PR occupe cette attribution.", "La PR doit être ouverte pendant l’attribution.",
            "La réécriture de référence est introuvable.",
            "Ajouter une seule ligne « Closes #123 » avec le numéro d'attribution."}
        if structural_refusal and base and base==details["base"]["sha"] and (not ready or latest_st["id"] != ready["id"]):
            out.append(record("structurally_blocked",latest_st["created_at"],latest_st["target_url"],
                              "trusted_gate.status.created_at",base=base))
    # Already-decided returns belong in the denominator too. Use the decision
    # preceding this material revision, not the current acceptance of its fix.
    antecedent = None
    if ready:
        cutoff=min([latency_time(ready["created_at"])] + [latency_time(c["created_at"])
                   for c,h,b,d in verified if h==head])
        antecedent=next((v for v in reversed(verified) if latency_time(v[0]["created_at"])<cutoff),None)
    if antecedent and antecedent[3]=="corriger" and antecedent[1]!=head and ready:
        old=antecedent[1]
        # Digest the decoded file, never import it. Validate both Git blob SHAs.
        old_doc,new_doc=doc(old),doc(head)
        url=f"{root}/compare/{old}...{head}"
        if old_doc != new_doc:
            out.append(record("material_return",ready["created_at"],url,"github.immutable_file_comparison",
                              previous_head=old,material_change=True,compare_url=url))
        else:
            out.append(record("unchanged_contribution",ready["created_at"],url,"github.immutable_file_comparison",
                              previous_head=old))
    return confirm(out)


def latency_collect(fetch, now, *, pages=2, take=20, repo=LATENCY_REPO, pull_pages=4, bootstrap=None, backfill_limit=0, reviewer=None):
    if not (1 <= pages <= 10 and 1 <= take <= 100 and 1 <= pull_pages <= 20):
        raise ValueError("invalid scan bound")
    gaps, artifacts, history, prior, seenids = [], [], [], [], set()
    catalog_complete = False
    for page in range(1, pages+1):
        batch = fetch(f"actions/artifacts?per_page=100&page={page}")["artifacts"]
        artifacts += batch
        if len(batch) < 100:
            catalog_complete = True
            break
    # The on-main receiver must resolve runs by immutable attempt number.
    def origin(a, match, wfpaths):
        rid, attempt = map(int, match.groups())
        if a.get("expired") or a.get("workflow_run", {}).get("id") != rid:
            raise ValueError("invalid artifact run")
        r = fetch(f"actions/runs/{rid}/attempts/{attempt}")
        if not (r.get("id") == rid and r.get("run_attempt") == attempt and
                r.get("head_branch") == "main" and r.get("path") in wfpaths and
                r.get("repository", {}).get("full_name") == repo and
                r.get("head_repository", {}).get("full_name") == repo):
            raise ValueError("wrong repository, branch, workflow or attempt")
        return r
    cursor, last_seen = 0, {}
    continuity_since = None
    last_cut = None
    for a in artifacts:
        match = LATENCY_REPORT.fullmatch(a.get("name", ""))
        if not match or a.get("expired"):
            continue
        try:
            origin(a, match, {".github/workflows/review-sweep.yml"})
            state = json.loads(latency_member(fetch(f"actions/artifacts/{int(a['id'])}/zip", binary=True), "checkpoint.json"))
            if state.get("schema") != 1:
                raise ValueError("checkpoint schema")
            prior = [latency_event(e, repo) for e in state["facts"]]
            history = state["depth_history"]
            cursor = int(state.get("backfill_after",0)) if state.get("backfill_version") == 2 else 0
            last_seen = state.get("backfill_seen", {})
            seenids = set(state.get("artifact_ids", []))
            last_cut = state.get("as_of")
            continuity_since = state.get("continuity_since", continuity_since)
            break
        except (ValueError, KeyError, OSError, TypeError, zipfile.BadZipFile) as exc:
            gaps.append("checkpoint unavailable: " + type(exc).__name__)
            break
    if last_cut is None and bootstrap:
        baseline = bootstrap() if callable(bootstrap) else bootstrap
        if baseline.get("schema") != 1:
            raise ValueError("unrecognized trusted baseline schema")
        prior = [latency_event(e, repo) for e in baseline.get("facts", [])]
        history = baseline.get("depth_history", [])
        continuity_since = baseline.get("coverage_start") if baseline.get("coverage_verified") else None
    if not catalog_complete and (not last_cut or not artifacts or
            latency_time(artifacts[-1]["created_at"]) >= latency_time(last_cut)):
        gaps.append("artifact listing truncated")
    fresh = [a for a in reversed(artifacts) if LATENCY_NAME.fullmatch(a.get("name", "")) and
             a["id"] not in seenids and (not last_cut or not catalog_complete or
             latency_time(a["created_at"]) >= latency_time(last_cut) or not a.get("expired"))]
    if len(fresh) > take:
        gaps.append("artifact budget reached")
    for a in fresh[:take]:
        try:
            match = LATENCY_NAME.fullmatch(a["name"])
            source_run = origin(a, match, LATENCY_WORKFLOWS)
            lines = latency_member(fetch(f"actions/artifacts/{int(a['id'])}/zip", binary=True), "review-events.jsonl")
            parsed = [latency_event(json.loads(line), repo) for line in lines.splitlines() if line.strip()]
            worker = {"worker.parents_verified", "worker.update_branch.acknowledged",
                      "worker.parents_and_diff_verified", "worker.protected_merge.started"}
            expected_url = f"https://github.com/{repo}/actions/runs/{match[1]}/attempts/{match[2]}"
            if any(e["provenance"] in worker and
                   (source_run["path"] != ".github/workflows/merge-approved.yml" or e["evidence_url"] != expected_url)
                   for e in parsed):
                raise ValueError("worker event outside its protected workflow attempt")
            prior.extend(parsed)
            seenids.add(a["id"])
        except (ValueError, KeyError, OSError, TypeError, zipfile.BadZipFile) as exc:
            gaps.append(f"artifact {a['id']}: {type(exc).__name__}")
    heads, candidates, pr_records = {}, {}, {}
    complete_inventory = False
    for page in range(1, pull_pages+1):
        pulls = fetch(f"pulls?base=main&state=open&sort=created&direction=asc&per_page=100&page={page}")
        for pr in pulls:
            prhead = pr["head"]
            heads[pr["number"]] = prhead["sha"]
            pr_records[pr["number"]]=pr
            if (prhead.get("repo") or {}).get("full_name") == repo and prhead.get("ref"):
                candidates.setdefault((prhead["ref"], prhead["sha"]), []).append(pr["number"])
        if len(pulls) < 100:
            complete_inventory = True
            break
    if not complete_inventory:
        gaps.append("PR inventory truncated")
    # Only match a repository PushEvent to PRs on that very repository and
    # branch with that exact tip. The Events API is sampled/retained for a
    # bounded period; absence says nothing. A fork push cannot be inferred here.
    try:
        pushes = fetch("events?per_page=100")
    except (OSError, ValueError) as exc:
        pushes = []
        gaps.append("push events unavailable: " + type(exc).__name__)
    for pe in pushes:
        payload = pe.get("payload") or {}
        ref, h = payload.get("ref",""), payload.get("head") or payload.get("after","")
        eid = str(pe.get("id",""))
        if (pe.get("type") != "PushEvent" or pe.get("repo", {}).get("name") != repo
                or not ref.startswith("refs/heads/") or not eid.isdigit()):
            continue
        for n in candidates.get((ref.removeprefix("refs/heads/"),h), []):
            prior.append({"schema":1, "kind":"push_received", "pr":n, "head":h,
                         "at":pe["created_at"], "provenance":"github.push_event.created_at",
                         "evidence_url":f"https://api.github.com/repos/{repo}/events#event-{eid}"})
    # Rotate unresolved heads in PR order across collections. A persistent
    # failure advances this cursor; it cannot starve the next old dossier.
    backfill_errors, sampled = {}, []
    if backfill_limit:
        # A prior out-of-scope or blocked classification cannot certify a
        # changed base or conversation while awaiting its next bounded visit.
        prior = [e for e in prior if not (e["kind"] in {"outside_filing","structurally_blocked"}
            and e["pr"] in pr_records and e["head"] == heads[e["pr"]] and
            last_seen.get(str(e["pr"])) != [e["head"],pr_records[e["pr"]]["base"]["sha"],
                                           pr_records[e["pr"]].get("updated_at")])]
        if not 1 <= backfill_limit <= 5: raise ValueError("invalid history budget")
        initial=latency_report(prior, now, current_heads=heads, repo=repo)
        unknown=set(initial["unreconciled_current_prs"])
        for row in initial["rows"]:
            if row["current"] and row["stage"] in {"outside_legal_filing","structurally_blocked"}:
                signature=[row["head"],pr_records[row["pr"]]["base"]["sha"],pr_records[row["pr"]].get("updated_at")]
                if last_seen.get(str(row["pr"])) != signature: unknown.add(row["pr"])
        order = sorted(unknown,key=lambda n:(n<=cursor,n))
        for n in order[:backfill_limit]:
            cursor=n; sampled.append(n)
            try:
                events=latency_backfill(fetch,repo,pr_records[n],reviewer or repo.split("/")[0],now,prior)
                # A file-diff read is mutable across base movement, as is a
                # blocked status. Replace prior routing observations atomically.
                prior=[e for e in prior if not(e["pr"]==n and e["head"]==heads[n] and
                       e["kind"] in {"outside_filing","structurally_blocked"})]
                prior+=events
                last_seen[str(n)] = [heads[n],pr_records[n]["base"]["sha"],pr_records[n].get("updated_at")]
            except (OSError,KeyError,ValueError,TypeError) as exc:
                backfill_errors[str(n)]=type(exc).__name__+": "+str(exc)[:120]
                gaps.append("historical reconciliation incomplete")
    # Candidate/missing events are not evidence of completion. If the upstream
    # ledger has not established a complete baseline, quantitative objectives
    # remain provisional. Current depth and the FIFO still describe observed heads.
    if gaps or not complete_inventory:
        continuity_since = None
    elif not last_cut or (latency_time(now)-latency_time(last_cut)).total_seconds() > 2*600:
        # Start a new, prospective observation window after a missed collection.
        # Never backdate coverage to old decision receipts in a partial baseline.
        continuity_since = now
    elif not continuity_since:
        continuity_since = now
    events_checked = bool(continuity_since and not gaps and complete_inventory)
    facts = latency_facts_once(prior, latency_time(now), repo)
    result = latency_report(facts, now, current_heads=heads, repo=repo, depth_history=history,
                    coverage_start=continuity_since or (facts[0]["at"] if facts else None), coverage_verified=events_checked)
    if result["unreconciled_current_prs"]:
        continuity_since = None
        gaps.append("one or more open heads lack reconciled eligibility or correction provenance")
    result["gaps"] = sorted(set(gaps))
    result["inventory_complete"] = complete_inventory
    result["backfill"]={"visited":sampled,"errors":backfill_errors,"after":cursor}
    state = {"schema": 1, "facts": facts, "as_of": now, "depth_history": result["depth_history"],
             "gaps": result["gaps"], "backfill_version":2, "backfill_after":cursor,"backfill_seen":last_seen,"continuity_since":continuity_since, "artifact_ids": sorted(seenids)}
    return result, state


def latency_main():
    p = argparse.ArgumentParser()
    p.add_argument("--bootstrap", type=Path)
    p.add_argument("--bootstrap-blob")
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--min-interval", type=int, default=3600)
    p.add_argument("--pages", type=int, default=2)
    p.add_argument("--take", type=int, default=20)
    args = p.parse_args()
    repo = os.environ.get("GITHUB_REPOSITORY", LATENCY_REPO)
    if repo != LATENCY_REPO:
        raise ValueError("unexpected repository")
    opener = urllib.request.build_opener(LatencyRedirect())
    def fetch(path, binary=False):
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/{path}",
                  headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                           "Accept": "application/vnd.github+json"})
        try:
            response = opener.open(req, timeout=15)
        except urllib.error.HTTPError as exc:
            if exc.code in {403, 429} or exc.headers.get("Retry-After"):
                raise RuntimeError("GitHub throttled read; stop without retry") from exc
            raise
        with response as res:
            data = res.read(LATENCY_BYTES+1)
            if len(data) > LATENCY_BYTES:
                raise ValueError("response too large")
            # Stop before consuming the worker's reserve; never retry automatically.
            if int(res.headers.get("X-RateLimit-Remaining", "1000")) <= 250:
                raise RuntimeError("GitHub API reserve reached")
        return data if binary else json.loads(data)
    started = datetime.now(timezone.utc)
    # Skip expensive aggregation when the prior report is recent. A single
    # listing suffices in the normal five-minute sweep; never block the gate.
    catalog = fetch("actions/artifacts?per_page=100&page=1")
    # Do not let an artifact from a candidate workflow suppress aggregation.
    # Validate the on-main origin before reusing a recent sampling timestamp.
    def page(path, binary=False):
        return catalog if path == "actions/artifacts?per_page=100&page=1" and not binary else fetch(path,binary)
    if args.min_interval > 0:
        for a in catalog["artifacts"]:
            match = LATENCY_REPORT.fullmatch(a["name"])
            if not match or a.get("expired") or not (0 <= (started-latency_time(a["created_at"])).total_seconds() < args.min_interval):
                continue
            runner, attempt = map(int, match.groups())
            if (a.get("workflow_run") or {}).get("id") != runner:
                continue
            old = fetch(f"actions/runs/{runner}/attempts/{attempt}")
            if (old.get("path") == ".github/workflows/review-sweep.yml" and old.get("head_branch") == "main"
                and old.get("repository",{}).get("full_name") == repo and old.get("head_repository",{}).get("full_name") == repo
                and old.get("id") == runner and old.get("run_attempt") == attempt):
                return
            break
    bootstrap = json.loads(args.bootstrap.read_text()) if args.bootstrap else None
    if args.bootstrap_blob:
        def bootstrap():
            digest = args.bootstrap_blob
            if not re.fullmatch(r"[a-f0-9]{40}", digest):
                raise ValueError("invalid bootstrap blob SHA")
            blob = fetch("git/blobs/" + digest)
            if blob.get("sha") != digest or blob.get("encoding") != "base64":
                raise ValueError("unverified bootstrap blob")
            data = base64.b64decode("".join(blob["content"].split()), validate=True)
            if len(data) > LATENCY_BYTES or hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != digest:
                raise ValueError("unexpected bootstrap digest")
            return {"schema": 1, "facts": [json.loads(line) for line in data.splitlines() if line.strip()]}
    result, state = latency_collect(page, latency_stamp(started), pages=args.pages, take=args.take, bootstrap=bootstrap, backfill_limit=5,
                            reviewer=os.environ.get("ORCHESTRATOR_REVIEWER"))
    args.output.mkdir(parents=True, exist_ok=True)
    for name, obj in (("report.json", result), ("checkpoint.json", state)):
        (args.output / name).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":"))+"\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fp:
            fp.write("report_written=true\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--replay-first-review"]:
        if len(sys.argv) != 6:
            raise SystemExit("--replay-first-review PR HEAD MAIN GATE_BASE")
        api = GitHub(REVIEWER_LEASE_REPOSITORY, os.environ["GH_TOKEN"])
        api.reserve = QUOTA_RESERVE
        api.quota_preflight()
        result = replay_first_review(api, Path(__file__).resolve().parents[1], *sys.argv[2:])
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(0)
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
