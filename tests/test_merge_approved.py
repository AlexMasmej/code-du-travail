"""Regression coverage for automated merges of accepted legal contributions."""
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from merge_approved import merge_candidate, merge_ready, run
from validate_contribution import Invalid

HEAD, BASE, MERGED = "1" * 40, "2" * 40, "3" * 40
REPO = "Owner/code-du-travail"
URL = f"https://github.com/{REPO}/actions/runs/99#base-{BASE}"
REASON = "Les exceptions et les conséquences sont conservées, y compris à l’échéance."


class API:
    def __init__(self):
        self.pr = {"number": 8, "body": "Closes #7", "state": "open", "draft": False,
                   "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
                   "mergeable": True, "mergeable_state": "clean"}
        self.comments = [{"user": {"login": "Owner"}, "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        self.ready = {"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": HEAD,
                      "baseRefOid": BASE, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": None,
                      "latestOpinionatedReviews": {"nodes": []}, "commits": {"nodes": [{"commit": {
                        "oid": HEAD, "statusCheckRollup": {"state": "SUCCESS"}, "status": {"context": {
                            "state": "SUCCESS", "targetUrl": URL, "creator": {"login": "github-actions", "__typename": "Bot"}}}}}]}}
        self.run = {"repository": {"full_name": REPO}, "head_sha": BASE, "head_branch": "main",
                    "path": ".github/workflows/review.yml", "status": "completed", "conclusion": "success"}
        self.tip = BASE
        self.issue = "open"
        self.parents = [BASE, HEAD]
        self.writes = []

    def request(self, path, payload=None, *, method=None):
        if method:
            self.writes.append((path, payload, method))
            return {"merged": True, "sha": MERGED}
        return {"pulls/8": self.pr, "actions/runs/99": self.run,
                "issues/8/comments?per_page=100&page=1": self.comments,
                "issues/7": {"state": self.issue}, "git/ref/heads/main": {"object": {"sha": self.tip}},
                "git/commits/" + MERGED: {"parents": [{"sha": sha} for sha in self.parents]}}[path]


class MergeTests(unittest.TestCase):
    def candidate(self, api):
        with patch("merge_approved.review_pages", return_value=[api.ready]), \
             patch("merge_approved.evaluate", return_value=("success", "ok")):
            return merge_candidate(api, REPO, "main", "Owner", Path.cwd(), 8)

    def test_normal_merge_binds_head_and_verifies_parentage(self):
        api = API()
        self.assertEqual(self.candidate(api), MERGED)
        self.assertEqual(api.writes, [("pulls/8/merge", {"sha": HEAD, "merge_method": "merge"}, "PUT")])
        api.parents = ["4" * 40, HEAD]
        with self.assertRaisesRegex(RuntimeError, "parents"):
            self.candidate(api)

    def test_stale_base_closed_lease_withdrawn_decision_never_merge(self):
        for field, value in [("tip", "4" * 40), ("issue", "closed"), ("comments", [{
            "user": {"login": "chatgpt-codex-connector[bot]"}, "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]),
            ("comments", [{"user": {"login": "Owner"}, "body": "👍"}]), ("comments", [{"user": {"login": "Owner"},
                "body": f"/orchestrateur corriger {HEAD} {BASE}\n{REASON}"}])]:
            with self.subTest(field=field, value=value):
                api = API()
                setattr(api, field, value)
                with self.assertRaises(Invalid):
                    self.candidate(api)
                self.assertFalse(api.writes)

    def test_blocking_checks_and_reviews_and_fake_gate_provenance(self):
        api = API()
        bad = []
        for key, value in [("mergeStateStatus", "UNSTABLE"), ("reviewDecision", "REVIEW_REQUIRED"),
                           ("mergeable", "CONFLICTING"), ("baseRefOid", HEAD), ("isDraft", True)]:
            row = deepcopy(api.ready)
            row[key] = value
            bad.append(row)
        row = deepcopy(api.ready)
        row["latestOpinionatedReviews"]["nodes"] = [{"state": "CHANGES_REQUESTED"}]
        bad.append(row)
        row = deepcopy(api.ready)
        row["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "PENDING"
        bad.append(row)
        row = deepcopy(api.ready)
        row["commits"]["nodes"][0]["commit"]["status"]["context"]["creator"] = {"login": "other"}
        bad.append(row)
        for row in bad:
            with self.subTest(row=row), patch("merge_approved.review_pages", return_value=[row]):
                self.assertFalse(merge_ready(api, REPO, "main", api.pr, HEAD, BASE))
        api.run["path"] = ".github/workflows/pages.yml"
        with patch("merge_approved.review_pages", return_value=[api.ready]):
            self.assertFalse(merge_ready(api, REPO, "main", api.pr, HEAD, BASE))
        api.run["path"] = ".github/workflows/review.yml"
        api.run["head_sha"] = HEAD
        with patch("merge_approved.review_pages", return_value=[api.ready]):
            self.assertFalse(merge_ready(api, REPO, "main", api.pr, HEAD, BASE))

    def preview(self, api):
        api.pr["mergeable_state"] = "unstable"
        api.ready.update(isCrossRepository=True, mergeStateStatus="UNSTABLE")
        preview = {"__typename": "StatusContext", "context": "Vercel", "state": "FAILURE",
                   "description": "Authorization required to deploy.", "isRequired": False,
                   "targetUrl": "https://vercel.com/git/authorize?job=123",
                   "creator": {"__typename": "Bot", "login": "vercel"}}
        rollup = api.ready["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        rollup.update(state="FAILURE", contexts={"nodes": [preview], "pageInfo": {"hasNextPage": False}})
        return preview, rollup["contexts"]["nodes"]

    def test_optional_authorization_on_validated_fork(self):
        api = API()
        self.preview(api)
        self.assertEqual(self.candidate(api), MERGED)

    def test_other_vercel_failures_and_required_checks_still_block(self):
        for change in ({"context": "Vercel CI"}, {"isRequired": True}, {"state": "PENDING"},
                       {"description": "Build failed"}, {"targetUrl": "https://example.org/git/authorize?x"},
                       {"creator": {"__typename": "User", "login": "vercel"}},
                       {"creator": {"__typename": "Bot", "login": "another-app"}}):
            with self.subTest(change=change):
                api = API()
                preview, _ = self.preview(api)
                preview.update(change)
                with self.assertRaises(Invalid):
                    self.candidate(api)
                self.assertFalse(api.writes)

    def test_second_page_failure_and_same_repo_block(self):
        api = API()
        self.preview(api)
        api.ready["isCrossRepository"] = False
        with self.assertRaises(Invalid):
            self.candidate(api)
        api.ready["isCrossRepository"] = True
        second = deepcopy(api.ready)
        rollup = second["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        rollup["contexts"]["nodes"] = [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"}]
        with patch("merge_approved.review_pages", return_value=[api.ready, second]):
            self.assertFalse(merge_ready(api, REPO, "main", api.pr, HEAD, BASE))
        self.assertFalse(api.writes)

    def test_one_success_per_base_and_no_action_on_failed_validation(self):
        api = API()
        rows = [dict(api.ready, number=n) for n in (8, 9)]
        with patch("merge_approved.merge_candidate", return_value=MERGED) as merge:
            self.assertEqual(run(api, REPO, "main", "Owner", Path.cwd(), rows), 8)
            merge.assert_called_once()
        with patch("merge_approved.evaluate", return_value=("pending", "aucune décision")):
            with self.assertRaises(Invalid):
                merge_candidate(api, REPO, "main", "Owner", Path.cwd(), 8)
        self.assertFalse(api.writes)
