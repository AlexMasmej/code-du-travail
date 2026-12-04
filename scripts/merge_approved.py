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
READY = """query($owner:String!,$name:String!,$number:Int!,$after:String) {
  repository(owner:$owner,name:$name) {
    pullRequest(number:$number) {
      state isDraft baseRefName headRefOid baseRefOid mergeable mergeStateStatus reviewDecision
      latestOpinionatedReviews(first:100,after:$after) {
        nodes {state} pageInfo {hasNextPage endCursor}
      }
      commits(last:1) {nodes {commit {oid statusCheckRollup {state}
        status {context(name:"orchestrateur/revue") {state targetUrl creator {login __typename}}}
      }}}
    }
  }
}"""


def checked_gate(pr, head, full=False):
    nodes = pr["commits"]["nodes"]
    if len(nodes) != 1:
        return None
    commit = nodes[0]["commit"]
    gate = (commit.get("status") or {}).get("context")
    if (commit["oid"] != head or not gate or gate["state"] != "SUCCESS"
            or login(gate.get("creator")) != BOT):
        return None
    if full and (commit.get("statusCheckRollup") or {}).get("state") != "SUCCESS":
        return None
    return gate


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
    variables = {"owner": owner, "name": name, "number": number, "after": None}
    while True:
        data = subprocess.check_output(["gh", "api", "graphql", "--input", "-"],
            input=json.dumps({"query": READY, "variables": variables}), text=True)
        response = json.loads(data)
        require(not response.get("errors"), "GitHub n’a pas pu vérifier les revues et les contrôles.")
        pr = response["data"]["repository"]["pullRequest"]
        yield pr
        page = pr["latestOpinionatedReviews"]["pageInfo"]
        if not page["hasNextPage"]:
            return
        variables["after"] = page["endCursor"]


def merge_ready(api, repository, branch, pr, head, base):
    url = None
    for fresh in review_pages(repository, pr["number"]):
        gate = checked_gate(fresh, head, full=True)
        reviews = fresh["latestOpinionatedReviews"]["nodes"]
        if (fresh["state"] != "OPEN" or fresh["isDraft"] or fresh["baseRefName"] != branch
            or (fresh["headRefOid"], fresh["baseRefOid"]) != (head, base)
            or fresh["mergeable"] != "MERGEABLE" or fresh["mergeStateStatus"] != "CLEAN"
            or fresh["reviewDecision"] in ("CHANGES_REQUESTED", "REVIEW_REQUIRED")
            or any(review["state"] == "CHANGES_REQUESTED" for review in reviews) or not gate):
            return False
        url = gate.get("targetUrl")
    return trusted_run(api, repository, branch, base, url)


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
    require(merge_ready(api, repository, branch, pr, head, base), "Contrôles GitHub ou revues en attente.")
    latest = api.request(f"pulls/{number}")
    require((latest["state"], latest["draft"], latest["head"]["sha"], latest["base"]["sha"],
             latest["base"]["ref"], latest.get("body"), latest["mergeable"], latest["mergeable_state"])
            == ("open", False, head, base, branch, pr.get("body"), True, "clean"), "La PR a changé.")
    require(api.request(f"issues/{lease_number(pr.get('body'))}")["state"] == "open", "Attribution fermée.")
    require(verdict(all_comments(api, number), reviewer, head, base, refs) == "accepter", "Décision retirée.")
    require(api.request("git/ref/heads/" + quote(branch, safe=""))["object"]["sha"] == base,
            "La branche de base a avancé.")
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
