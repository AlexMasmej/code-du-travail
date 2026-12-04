"""Reconcile open PRs from trusted GitHub metadata. Only the reviewer can issue a verdict."""
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError

from orchestrator_gate import (
    ADMIN_CLASSIFICATION, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE, ADMIN_WAITING_TESTS, GitHub, SHA, WEBSITE_STATUS,
    ADMIN_WORKFLOW, admin_runs, admin_status, all_comments, base_tip, owner_admin_change,
    explicit_tooling_route, owner_website_change, pr_number, verdict,
)


# Reading comments and the status in the same paginated request keeps 100 simultaneous
# assignments well within the token's rate limit. Older discussions fall back to REST.
QUERY = """query($owner:String!, $name:String!, $branch:String!, $after:String) {
  repository(owner:$owner, name:$name) {
    pullRequests(states:OPEN, baseRefName:$branch, first:25, after:$after,
                 orderBy:{field:CREATED_AT,direction:ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number isDraft headRefOid baseRefOid mergeStateStatus changedFiles
        author { login } headRepository { nameWithOwner }
        commits(last:1) { nodes { commit { oid status { context(name:"orchestrateur/revue") {
          state updatedAt description targetUrl creator { login __typename }
        } } } } }
        comments(last:12) { pageInfo { hasPreviousPage } nodes {
          body createdAt updatedAt author { login __typename }
        } }
      }
    }
  }
}"""
MARKER = "<!-- file-revue:{head}:{base} -->"
BOT = "github-actions[bot]"
NATIVE_REQUEST = "@codex review"
# GitHub's secondary rate limits apply to generated content. Prior passes are persisted as
# markers on the PR, so unattended work continues in arrival order on the following sweep.
MAX_REMINDERS = 24


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def login(actor):
    actor = actor or {}
    name = actor.get("login", "")
    if actor.get("__typename") == "Bot" and not name.endswith("[bot]"):
        return name + "[bot]"
    return name


def pull_requests(repository, branch):
    owner, name = repository.split("/")
    variables = {"owner": owner, "name": name, "branch": branch, "after": None}
    while True:
        response = subprocess.check_output(["gh", "api", "graphql", "--input", "-"],
            input=json.dumps({"query": QUERY, "variables": variables}), text=True)
        result = json.loads(response)
        if result.get("errors"):
            raise RuntimeError("GitHub n’a pas pu lire toute la file.")
        page = result["data"]["repository"]["pullRequests"]
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        variables["after"] = page["pageInfo"]["endCursor"]


def comments(api, pr):
    connection = pr["comments"]
    if connection["pageInfo"]["hasPreviousPage"]:
        return [item for item in all_comments(api, pr["number"]) if item.get("user")]
    return [{"body": item["body"], "user": {"login": login(item["author"])},
             "created_at": item["createdAt"], "updated_at": item["updatedAt"]}
            for item in connection["nodes"]]


def review_state(items, reviewer, head, base, now):
    marker = MARKER.format(head=head, base=base)
    beats = []
    decision, decided_at = None, None
    for item in items:
        result = verdict([item], reviewer, head, base)
        if result:
            decision, decided_at = result, timestamp(item["updated_at"])
        lines = (item["body"] or "").splitlines()
        if lines and lines[0] == NATIVE_REQUEST and lines[-1] == marker and item["user"]["login"] == BOT:
            beats.append(timestamp(item["created_at"]))
    retry = timedelta(minutes=30) if len(beats) == 1 else timedelta(days=1)
    return decision, decided_at, not decision and (not beats or now - max(beats) >= retry)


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
    if decided_at and decided_at > updated:
        return True
    if state == "SUCCESS":
        return decision != "accepter"
    if state == "PENDING":
        # The gate first publishes a transient pending, then its semantic-wait message.
        if decision or not (status["description"] or "").startswith("Dossier conforme."):
            return now - updated >= timedelta(minutes=10)
    return state == "ERROR" and now - updated >= timedelta(minutes=10)


def start_missing_admin_tests(api, repository, branch, number, head, base, *, explicit=False):
    # The serialized sweep runs from main. Only a complete, empty listing proves
    # this pair still needs a run. Queued, failed and successful runs all count.
    pr = api.request(f"pulls/{number}")
    target = pr["base"].get("repo") or {}
    source = pr["head"].get("repo") or {}
    owner_id = (target.get("owner") or {}).get("id")
    if (pr["state"] != "open" or pr["draft"] or target.get("full_name") != repository
            or not target.get("id") or source.get("id") != target["id"]
            or not owner_id or (pr.get("user") or {}).get("id") != owner_id
            or pr["base"]["ref"] != branch or pr["head"]["sha"] != head):
        return False
    if explicit and explicit_tooling_route(api, repository, number, pr["user"]["login"], source["full_name"],
                                          head, base, pr["changed_files"]) != "technical":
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
    subprocess.run(["gh", "workflow", "run", "admin-checks.yml", "--repo", repository,
                    "--ref", branch, "-f", f"pr={number}", "-f", f"head={head}", "-f", f"base={base}"],
                   check=True)
    return True


def sweep(api, repository, branch, reviewer, prs, summary):
    reminders = 0
    scanned = 0
    failed = []
    base = base_tip(api, branch)
    for pr in prs:
        number = pr_number(pr["number"])
        scanned += 1
        if pr["isDraft"]:
            summary.append(f"- #{number} · brouillon")
            continue
        head = pr["headRefOid"]
        if not re.fullmatch(SHA, head) or not re.fullmatch(SHA, base):
            raise ValueError("Identifiants de révision invalides.")
        try:
            now = datetime.now(timezone.utc)
            source = pr.get("headRepository") or {}
            change = (api, repository, login(pr.get("author")), source.get("nameWithOwner", ""),
                      head, base, pr.get("changedFiles"))
            website = owner_website_change(*change)
            admin = not website and owner_admin_change(*change)
            explicit = None if website or admin else explicit_tooling_route(api, repository, number, *change[2:])
            admin_result = None
            if website:
                decision, decided_at, due = None, None, False
                note = "maintenance du site"
            elif explicit == "classification":
                admin_result = ("pending", ADMIN_CLASSIFICATION)
                decision, decided_at, due = None, None, False
                note = ADMIN_CLASSIFICATION
            elif admin or explicit == "technical":
                admin_result = admin_status(api, repository, branch, number, head, base)
                decision, decided_at, due = None, None, False
                note = "maintenance du dépôt"
                if (admin_result == ("pending", ADMIN_WAITING_TESTS)
                        and start_missing_admin_tests(api, repository, branch, number, head, base,
                                                      explicit=explicit == "technical")):
                    note += " · tests techniques déclenchés"
            else:
                decision, decided_at, due = review_state(comments(api, pr), reviewer, head, base, now)
                note = decision or "revue attendue"
            repair = stale_gate(pr, base, decision, decided_at, now, website=website, admin_result=admin_result)
            if repair or (due and reminders < MAX_REMINDERS):
                current = api.request(f"pulls/{number}")
                if (current["state"] != "open" or current["draft"] or current["base"]["ref"] != branch
                    or current["head"]["sha"] != head or base_tip(api, branch) != base):
                    summary.append(f"- #{number} · version modifiée pendant la lecture")
                    continue
                if due and reminders < MAX_REMINDERS:
                    # Re-read the conversation after taking the queue snapshot. A reviewer
                    # may already have posted a decision, or a previous delivery may have landed.
                    items = [item for item in all_comments(api, number) if item.get("user")]
                    if review_state(items, reviewer, head, base, now)[2]:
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
                        time.sleep(1)
                if repair:
                    subprocess.run(["gh", "workflow", "run", "review.yml", "--repo", repository,
                                    "--ref", branch, "-f", f"pr={number}"], check=True)
                    note += " · contrôle technique relancé"
            summary.append(f"- #{number} · {note}")
        except (HTTPError, URLError, subprocess.CalledProcessError) as error:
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
    summary.insert(0, f"{scanned} PR ouvertes examinées · {reminders} demandes envoyées.\n")
    return failed


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    default = os.environ["DEFAULT_BRANCH"]
    account = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    entries = []
    try:
        errors = sweep(GitHub(repo, os.environ["GH_TOKEN"]), repo, default, account,
                       pull_requests(repo, default), entries)
    finally:
        report = "\n".join(entries) + "\n"
        print(report)
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf8") as output:
            output.write(report)
    if errors:
        raise SystemExit(1)
