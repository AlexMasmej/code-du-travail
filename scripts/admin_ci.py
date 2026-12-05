"""Identify an owner maintenance PR before checking out or executing its proposed code."""
import json
import os
import re
from pathlib import Path

from orchestrator_gate import (
    GitHub, SHA, admin_title, explicit_tooling_route, live_pr, owner_admin_change, pr_number,
)


def eligible_head(api, event, event_name, ref, base):
    repository = event["repository"]
    branch = repository["default_branch"]
    if ref != "refs/heads/" + branch or not re.fullmatch(SHA, base):
        return None
    if event_name == "workflow_dispatch":
        inputs = event["inputs"]
        if inputs.get("base") != base:
            return None
        number, head = pr_number(inputs["pr"]), inputs["head"]
    elif event_name == "pull_request_target":
        payload = event["pull_request"]
        number, head = pr_number(payload["number"]), payload["head"]["sha"]
    else:
        return None
    if not re.fullmatch(SHA, head):
        return None
    pr = live_pr(api, number, branch)
    source = pr["head"].get("repo") or {}
    if (pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != branch
            or pr["user"]["id"] != repository["owner"]["id"]
            or source.get("id") != repository["id"] or pr["base"]["repo"]["id"] != repository["id"]
            or pr["head"]["sha"] != head or pr["base"]["sha"] != base):
        return None
    scope = (pr["user"]["login"], source["full_name"], head, base, pr["changed_files"])
    # The [ADMIN] owner decision examines Git data on trusted main. Even a
    # manual or delayed technical dispatch cannot start candidate code for it.
    if admin_title(pr):
        return None
    if not owner_admin_change(api, repository["full_name"], *scope):
        if explicit_tooling_route(api, repository["full_name"], number, *scope) != "technical":
            return None
    comparison = api.request(f"compare/{base}...{head}?per_page=1")
    if comparison.get("merge_base_commit", {}).get("sha") != base:
        return None
    return head


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    api.usage.report_at_exit()
    head = eligible_head(api, event, os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"],
                         os.environ["GITHUB_SHA"])
    if head:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("head=" + head, file=output)
    else:
        print("Aucune PR de maintenance éligible pour ces versions.")


if __name__ == "__main__":
    main()
