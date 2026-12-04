"""Merge an accepted contribution through GitHub's protected PR merge endpoint."""
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from orchestrator_gate import GitHub, SHA, all_comments, evaluate, lease_number, pr_number, verdict
from review_sweep import BOT, login, pull_requests
from validate_contribution import Invalid, require


# Re-read GitHub's merge calculation and full check rollup immediately before merging.
# Page through formal change requests, including ones on a branch without required reviews.
READY = """query($owner:String!,$name:String!,$number:Int!,$after:String,$checks:String) {
  repository(owner:$owner,name:$name) {
    pullRequest(number:$number) {
      state isDraft isCrossRepository baseRefName headRefOid baseRefOid mergeable mergeStateStatus reviewDecision
      latestOpinionatedReviews(first:100,after:$after) {
        nodes {state} pageInfo {hasNextPage endCursor}
      }
      commits(last:1) {nodes {commit {oid statusCheckRollup {state
          contexts(first:100,after:$checks) {pageInfo {hasNextPage endCursor} nodes {
            __typename
            ... on StatusContext {context state description targetUrl creator {login __typename} isRequired(pullRequestNumber:$number)}
            ... on CheckRun {status conclusion}
          }}
        }
        status {context(name:"orchestrateur/revue") {state targetUrl creator {login __typename}}}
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


def optional_fork_preview(context):
    return (context.get("__typename") == "StatusContext" and context.get("context") == "Vercel"
            and context.get("isRequired") is False and context.get("state") == "FAILURE"
            and context.get("description") == "Authorization required to deploy."
            and (context.get("targetUrl") or "").startswith("https://vercel.com/git/authorize?")
            and (context.get("creator") or {}).get("__typename") == "Bot"
            and login(context["creator"]) == "vercel[bot]")


def passed_check(context):
    if context.get("__typename") == "StatusContext":
        return context.get("state") == "SUCCESS"
    return (context.get("__typename") == "CheckRun" and context.get("status") == "COMPLETED"
            and context.get("conclusion") in {"SUCCESS", "NEUTRAL", "SKIPPED"})


def trusted_run(api, repository, branch, base, url):
    prefix = re.escape(f"https://github.com/{repository}/actions/runs/")
    match = re.fullmatch(prefix + rf"([1-9][0-9]*)#base-{base}", url or "", re.IGNORECASE)
    if not match:
        return False
    run = api.request(f"actions/runs/{match[1]}")
    return (run["repository"]["full_name"].casefold() == repository.casefold()
            and run["path"] == ".github/workflows/review.yml" and run["head_branch"] == branch
            and run["head_sha"] == base and run["status"] == "completed" and run["conclusion"] == "success")


def review_pages(repository, number):
    owner, name = repository.split("/")
    variables = {"owner": owner, "name": name, "number": number, "after": None, "checks": None}
    while True:
        data = subprocess.check_output(["gh", "api", "graphql", "--input", "-"],
            input=json.dumps({"query": READY, "variables": variables}), text=True)
        response = json.loads(data)
        require(not response.get("errors"), "GitHub n’a pas pu vérifier les revues et les contrôles.")
        pr = response["data"]["repository"]["pullRequest"]
        yield pr
        reviews = pr["latestOpinionatedReviews"]["pageInfo"]
        rollup = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        checks = rollup["contexts"]["pageInfo"]
        if not reviews["hasNextPage"] and not checks["hasNextPage"]:
            return
        if reviews["hasNextPage"]:
            variables["after"] = reviews["endCursor"]
        if checks["hasNextPage"]:
            variables["checks"] = checks["endCursor"]


def merge_ready(api, repository, branch, pr, head, base):
    url = None
    ignored_preview = False
    merge_state = None
    needs_exception = False
    for fresh in review_pages(repository, pr["number"]):
        gate = checked_gate(fresh, head)
        reviews = fresh["latestOpinionatedReviews"]["nodes"]
        if (fresh["state"] != "OPEN" or fresh["isDraft"] or fresh["baseRefName"] != branch
            or (fresh["headRefOid"], fresh["baseRefOid"]) != (head, base)
            or fresh["mergeable"] != "MERGEABLE" or fresh["mergeStateStatus"] not in {"CLEAN", "UNSTABLE"}
            or fresh["reviewDecision"] in ("CHANGES_REQUESTED", "REVIEW_REQUIRED")
            or any(review["state"] == "CHANGES_REQUESTED" for review in reviews) or not gate):
            return False
        merge_state = fresh["mergeStateStatus"].lower()
        rollup = fresh["commits"]["nodes"][0]["commit"].get("statusCheckRollup") or {}
        if rollup.get("state") != "SUCCESS" or merge_state == "unstable":
            if not fresh.get("isCrossRepository") or rollup.get("state") != "FAILURE":
                return False
            needs_exception = True
            contexts = rollup.get("contexts") or {}
            if not contexts.get("nodes") or not contexts.get("pageInfo"):
                return False
            for context in contexts["nodes"]:
                if optional_fork_preview(context):
                    ignored_preview = True
                elif not passed_check(context):
                    return False
        url = gate.get("targetUrl")
    if needs_exception and not ignored_preview:
        return False
    return merge_state if trusted_run(api, repository, branch, base, url) else False


def merge_candidate(api, repository, branch, reviewer, root, number):
    pr = api.request(f"pulls/{number}")
    require(pr["state"] == "open" and not pr["draft"] and pr["base"]["ref"] == branch
            and pr["base"]["repo"]["full_name"].casefold() == repository.casefold(), "PR indisponible.")
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    require(re.fullmatch(SHA, head) and re.fullmatch(SHA, base), "Révisions invalides.")
    # Revalidate the actual one-file contribution, lease, Git ancestry and exact owner verdict
    # from the trusted base. A forged commit status can never authorize a merge by itself.
    refs = []
    require(evaluate(api, root, pr, reviewer, cross_refs=refs)[0] == "success", "Décision ou dossier en attente.")
    merge_state = merge_ready(api, repository, branch, pr, head, base)
    require(merge_state, "Contrôles GitHub ou revues en attente.")
    latest = api.request(f"pulls/{number}")
    require((latest["state"], latest["draft"], latest["head"]["sha"], latest["base"]["sha"],
             latest["base"]["ref"], latest.get("body"), latest["mergeable"], latest["mergeable_state"])
            == ("open", False, head, base, branch, pr.get("body"), True, merge_state), "La PR a changé.")
    require(api.request(f"issues/{lease_number(pr.get('body'))}")["state"] == "open", "Attribution fermée.")
    require(verdict(all_comments(api, number), reviewer, head, base, refs) == "accepter", "Décision retirée.")
    require(api.request("git/ref/heads/" + quote(branch, safe=""))["object"]["sha"] == base,
            "La branche de base a avancé.")
    if merge_state == "unstable":
        require(merge_ready(api, repository, branch, pr, head, base) == merge_state, "Les contrôles ont changé.")
    # GitHub's ordinary merge operation enforces the expected head and applicable rules.
    # A strict up-to-date branch rule also enforces freshness of the base on the server.
    result = api.request(f"pulls/{number}/merge", {"sha": head, "merge_method": "merge"}, method="PUT")
    if result.get("merged") is not True or not re.fullmatch(SHA, result.get("sha") or ""):
        raise RuntimeError("GitHub n’a pas confirmé la fusion demandée.")
    commit = api.request("git/commits/" + result["sha"])
    if [parent["sha"] for parent in commit["parents"]] != [base, head]:
        raise RuntimeError(f"Fusion #{number} enregistrée mais parents différents des commits examinés.")
    return result["sha"]


def run(api, repository, branch, reviewer, root, queue):
    for row in queue:
        number = pr_number(row["number"])
        if row["isDraft"] or not checked_gate(row, row["headRefOid"]):
            continue
        try:
            sha = merge_candidate(api, repository, branch, reviewer, root, number)
        except Invalid as error:
            print(f"PR #{number} en attente · {error}")
            continue
        except HTTPError as error:
            if error.code not in (405, 409, 422):
                raise
            print(f"PR #{number} différée par GitHub · HTTP {error.code}.")
            continue
        print(f"PR #{number} fusionnée · {sha}")
        return number  # The base has moved. All other verdicts must match the new base.
    print("Aucune contribution prête à fusionner.")
    return None


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    default = os.environ["DEFAULT_BRANCH"]
    account = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    merged = run(GitHub(repo, os.environ["GH_TOKEN"]), repo, default, account, Path.cwd(), pull_requests(repo, default))
    if merged:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"pr={merged}", file=output)
