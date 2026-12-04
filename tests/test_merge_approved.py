"""Regression coverage for automated merges of accepted legal contributions."""
import base64
import hashlib
import json
import sys
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import merge_approved
from merge_approved import ProtectedMergeAPI, merge_candidate, merge_ready, run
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

class SyncedContributionTests(unittest.TestCase):
    """Replay a fork update with the accepted #113 fiche and the real validator."""

    def setUp(self):
        repository = Path(__file__).resolve().parents[1]
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base_tree = Path(temp.name)
        (self.base_tree / "corpus").symlink_to(repository / "corpus", target_is_directory=True)

        self.unit = "lot-000036261982"
        self.path = f"contributions/simplify/{self.unit}.json"
        content = (repository / self.path).read_bytes()
        self.blob = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()
        self.old = "4776cff8645c47835ae23bb0e1d4f52689607939"
        self.api = ProtectedMergeAPI(REPO, "unused", "main")
        self.writes = []

        self.author = {"login": "contributeur", "type": "User"}
        self.pr = {"number": 113, "state": "open", "draft": False, "user": self.author,
                   "created_at": "2020-01-02T00:00:00Z", "body": "Closes #111", "changed_files": 1,
                   "head": {"sha": HEAD, "ref": "fiche", "repo": {"full_name": "contributeur/fork"}},
                   "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPO}},
                   "mergeable": True, "mergeable_state": "clean", "maintainer_can_modify": True}
        record = {"owner": self.author["login"], "unit": self.unit, "mission": "simplify",
                  "basis": "initial", "status": "review", "pr": 113,
                  "assigned_at": "2020-01-01T00:00:00Z", "expires_at": "2020-01-03T00:00:00Z"}
        self.comments = [self.decision(self.old), self.decision(HEAD)]
        self.ready = API().ready
        self.ready.update(number=113, isCrossRepository=True)
        self.commit = {"sha": HEAD, "tree": {"sha": "a" * 40},
                       "parents": [{"sha": self.old}, {"sha": BASE}]}
        self.routes = {
            "pulls/113": self.pr, "git/ref/heads/main": {"object": {"type": "commit", "sha": BASE}},
            "pulls/113/files?per_page=2": [{"filename": self.path, "status": "added", "sha": self.blob}],
            "git/commits/" + HEAD: self.commit,
            "git/commits/" + MERGED: {"parents": [{"sha": BASE}, {"sha": HEAD}]},
            "git/blobs/" + self.blob: self.encoded(content),
            "issues/113/comments?per_page=100&page=1": self.comments,
            "issues/111": {"state": "open"},
            "contents/queue/assignments.json?ref=agent-ledger": self.encoded(
                json.dumps({"assignments": {"111": record}}).encode()),
            f"compare/{BASE}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": BASE}},
            "actions/runs/99": API().run,
            "rules/branches/main?per_page=100&page=1": [],
            "branches/main/protection": {"enforce_admins": {"enabled": True}, "required_status_checks": {
                "strict": True, "checks": [{"context": "orchestrateur/revue", "app_id": 15368}]}},
        }
        for tree, target, segment in zip(("a"*40, "b"*40, "c"*40), ("b"*40, "c"*40, self.blob),
                                         self.path.split("/")):
            entry = {"path": segment, "type": "tree", "mode": "040000", "sha": target}
            if target == self.blob:
                entry.update(type="blob", mode="100644", size=len(content))
            self.routes["git/trees/" + tree] = {"truncated": False, "tree": [entry]}

    @staticmethod
    def encoded(content):
        return {"encoding": "base64", "content": base64.b64encode(content).decode()}

    @staticmethod
    def decision(head, action="accepter"):
        return {"user": {"login": "Owner", "type": "User"},
                "body": f"/orchestrateur {action} {head} {BASE}\n{REASON}"}

    def transport(self, client, path, payload=None, *, method=None):
        if method == "PUT":
            self.writes.append((path, payload))
            return {"merged": True, "sha": MERGED}
        return deepcopy(self.routes[path])

    def merge(self):
        with patch("merge_approved.GitHub.request", autospec=True, side_effect=self.transport), \
             patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
             patch("merge_approved.review_pages", side_effect=lambda repo, number: [deepcopy(self.ready)]):
            return merge_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113)

    def refresh_fixture(self):
        # Before the update, the merge base has no fiche. The synchronized head
        # contains precisely the same addition to the new main.
        ancestor = "4" * 40
        comparison = self.routes[f"compare/{BASE}...{HEAD}?per_page=1"]
        files = self.routes["pulls/113/files?per_page=2"]
        comparison.update(files=deepcopy(files), total_commits=2, ahead_by=2, behind_by=0)
        self.routes[f"compare/{BASE}...{self.old}?per_page=1"] = dict(
            comparison, merge_base_commit={"sha": ancestor}, behind_by=1)
        for revision in (BASE, ancestor):
            self.routes["git/commits/" + revision] = {"sha": revision, "tree": {"sha": "d" * 40}}
        self.routes["git/trees/" + "d"*40] = {"truncated": False, "tree": []}
        self.routes["git/commits/" + self.old] = dict(self.commit, sha=self.old, parents=[{"sha": ancestor}])
        old_pr = deepcopy(self.pr)
        old_pr["head"]["sha"] = self.old
        common, before = merge_approved.reviewed_diff(self.api, old_pr, BASE)
        self.assertEqual(common, ancestor)
        self.assertEqual(before, (self.path, "added", self.blob, None))
        return before

    def sync_proof(self, before):
        return merge_approved.verified_refresh(self.api, 113, "main", self.old, BASE, before)

    def test_pending_gate_updates_accepted_branch_and_waits_for_new_hosted_verdict(self):
        original = self.transport
        notices = []

        def transport(client, path, payload=None, *, method=None):
            if path == "pulls/113/update-branch":
                self.assertEqual(method, "PUT")
                self.assertEqual(payload, {"expected_head_sha": self.old})
                self.writes.append((path, payload))
                self.pr["head"]["sha"] = HEAD
                return {"message": "Updating pull request branch."}
            if path == "issues/113/comments" and payload:
                notices.append(payload["body"])
                return {"id": 500}
            return original(client, path, payload, method=method)

        with patch("merge_approved.GitHub.request", autospec=True, side_effect=transport), \
             patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
             patch("merge_approved.subprocess.run") as wake:
            self.refresh_fixture()
            self.pr["head"]["sha"] = self.old
            self.comments[:] = [self.decision(self.old)]
            row = deepcopy(self.ready)
            row.update(headRefOid=self.old, changedFiles=1, comments={"nodes": [{
                "body": self.comments[0]["body"], "author": {"__typename": "User", "login": "Owner"},
                "createdAt": "2020-01-02T12:00:00Z", "updatedAt": "2020-01-02T12:00:00Z"}],
                "pageInfo": {"hasPreviousPage": False}})
            commit = row["commits"]["nodes"][0]["commit"]
            commit["oid"] = self.old
            commit["status"]["context"]["state"] = "PENDING"
            commit["statusCheckRollup"]["state"] = "PENDING"
            output = StringIO()
            with patch("merge_approved.review_pages", return_value=[row]), redirect_stdout(output):
                self.assertIsNone(run(self.api, REPO, "main", "Owner", self.base_tree, [row]))
            self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])
            wake.assert_called_once_with(
                ["gh", "workflow", "run", "review.yml", "--repo", REPO, "--ref", "main", "-f", "pr=113"],
                check=True)
            self.assertEqual(notices, [])
            for sha in (self.old, BASE, HEAD, self.blob):
                self.assertIn(sha, output.getvalue())

        # Even if the check changes to green, no semantic decision was issued for HEAD.
        with self.assertRaises(Invalid):
            self.merge()
        self.comments.append(self.decision(HEAD))
        self.assertEqual(self.merge(), MERGED)
        self.assertEqual(self.writes[-1], ("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}))

    def test_read_only_fork_requests_one_human_update_per_head(self):
        original = self.transport
        notices = []

        def transport(client, path, payload=None, *, method=None):
            if path == "issues/113/comments" and payload:
                notices.append(payload["body"])
                self.comments.append({"id": 501, "user": {"login": "github-actions[bot]"}, **payload})
                return self.comments[-1]
            return original(client, path, payload, method=method)

        with patch("merge_approved.GitHub.request", autospec=True, side_effect=transport), \
             patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
             patch("merge_approved.subprocess.run") as wake:
            self.refresh_fixture()
            self.pr["head"]["sha"] = self.old
            self.pr["maintainer_can_modify"] = False
            row = dict(self.ready, headRefOid=self.old)
            with patch("merge_approved.review_pages", return_value=[row]):
                for _ in range(2):
                    self.assertFalse(merge_approved.refresh_candidate(
                        self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE))
            wake.assert_not_called()
        self.assertEqual(len(notices), 1)
        self.assertIn(f"<!-- actualisation-fork:{self.old} -->", notices[0])
        self.assertEqual(self.writes, [])

    def test_unexplained_fork_403_does_not_create_notice_or_trigger_review(self):
        original = self.transport
        error = HTTPError("pulls/113/update-branch", 403, "Forbidden", {},
                          BytesIO(b'{"message":"Forbidden"}'))

        def transport(client, path, payload=None, *, method=None):
            if path == "pulls/113/update-branch":
                raise error
            return original(client, path, payload, method=method)

        with patch("merge_approved.GitHub.request", autospec=True, side_effect=transport), \
             patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
             patch("merge_approved.subprocess.run") as wake:
            self.refresh_fixture()
            self.pr["head"]["sha"] = self.old
            row = dict(self.ready, headRefOid=self.old)
            with patch("merge_approved.review_pages", return_value=[row]), self.assertRaises(HTTPError) as caught:
                merge_approved.refresh_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE)
            self.assertIs(caught.exception, error)
            wake.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_proven_update_preserves_fiche_and_requires_actual_parents(self):
        with patch("merge_approved.GitHub.request", autospec=True, side_effect=self.transport):
            before = self.refresh_fixture()
            self.assertEqual(self.sync_proof(before), (HEAD, True))
            self.commit["parents"][0]["sha"] = "9" * 40
            self.assertEqual(self.sync_proof(before), (HEAD, False))
        self.assertEqual(self.writes, [])

    def test_same_bytes_do_not_certify_different_preimage_or_extra_change(self):
        with patch("merge_approved.GitHub.request", autospec=True, side_effect=self.transport):
            before = self.refresh_fixture()
            self.assertEqual(self.sync_proof((self.path, "modified", self.blob, "7" * 40)), (HEAD, False))
            self.assertEqual(self.sync_proof((self.path, "added", "8" * 40, None)), (HEAD, False))
            comparison = self.routes[f"compare/{BASE}...{HEAD}?per_page=1"]
            comparison["files"].append({"filename": "docs/review.md", "status": "modified", "sha": "7"*40})
            with self.assertRaises(Invalid):
                merge_approved.reviewed_diff(self.api, self.pr, BASE)
        self.assertEqual(self.writes, [])

    def test_fresh_hosted_decision_on_synced_fiche_and_protected_merge(self):
        self.assertEqual(self.merge(), MERGED)
        self.assertEqual(self.writes, [("pulls/113/merge", {"merge_method": "merge", "sha": HEAD})])

    def test_old_decision_cannot_authorize_synced_head_and_negative_verdict_wins(self):
        self.comments.pop()
        with self.assertRaises(Invalid):
            self.merge()
        self.comments.extend([self.decision(HEAD), self.decision(HEAD, "corriger")])
        with self.assertRaises(Invalid):
            self.merge()
        self.assertEqual(self.writes, [])

    def test_prior_positive_is_withdrawn_before_write(self):
        original = self.transport
        checks = 0

        def transport(client, path, payload=None, *, method=None):
            nonlocal checks
            if path == "actions/runs/99":
                checks += 1
                if checks == 2:
                    self.comments.append(self.decision(HEAD, "corriger"))
            return original(client, path, payload, method=method)

        self.transport = transport
        with self.assertRaises(Invalid):
            self.merge()
        self.assertEqual(checks, 2)
        self.assertEqual(self.writes, [])

    def test_unfinished_or_failed_check_never_authorizes_a_merge(self):
        rollup = self.ready["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        for state in ("PENDING", "ERROR", "FAILURE"):
            with self.subTest(state=state):
                rollup["state"] = state
                with self.assertRaises(Invalid):
                    self.merge()
                self.assertEqual(self.writes, [])

    def test_synced_head_needs_matching_blob_live_lease_and_mergeability(self):
        self.routes["issues/111"]["state"] = "closed"
        with self.assertRaises(Invalid):
            self.merge()
        self.routes["issues/111"]["state"] = "open"
        self.pr["mergeable"] = None
        with self.assertRaises(Invalid):
            self.merge()
        self.pr["mergeable"] = True
        self.ready["mergeable"] = "CONFLICTING"
        with self.assertRaises(Invalid):
            self.merge()
        self.ready["mergeable"] = "MERGEABLE"
        self.routes["git/trees/" + "c"*40]["tree"][0]["sha"] = "e" * 40
        with self.assertRaises(Invalid):
            self.merge()
        self.assertEqual(self.writes, [])


class WorkflowWakeTests(unittest.TestCase):
    def test_only_successful_inspect_or_gate_on_latest_notified_attempt_wakes_queue(self):
        event = {"workflow_run": {"id": 205, "run_attempt": 2, "status": "completed", "conclusion": "success",
                                 "head_branch": "main", "repository": {"full_name": REPO}}}
        for path, name in (("review-sweep.yml", "inspect"), ("review.yml", "gate")):
            with self.subTest(workflow=path):
                event["workflow_run"]["path"] = ".github/workflows/" + path
                job = {"name": name, "status": "completed", "conclusion": "success"}
                api = API()
                jobs = {"total_count": 1, "jobs": [job]}
                api.request = {"actions/runs/205/attempts/2/jobs?per_page=100": jobs}.__getitem__
                self.assertTrue(merge_approved.trusted_wake(api, "workflow_run", event, REPO, "main"))
                job["conclusion"] = "skipped"
                self.assertFalse(merge_approved.trusted_wake(api, "workflow_run", event, REPO, "main"))
                job["conclusion"] = "success"
                jobs["total_count"] = 2
                self.assertFalse(merge_approved.trusted_wake(api, "workflow_run", event, REPO, "main"))

    def test_negative_or_foreign_wake_does_not_read_jobs(self):
        event = {"status": "completed", "conclusion": "success", "head_branch": "main",
                 "path": ".github/workflows/review.yml", "repository": {"full_name": REPO}}
        api = API()
        api.request = lambda path: self.fail(f"Unexpected job scan: {path}")
        for change in ({"conclusion": "failure"}, {"conclusion": "cancelled"}, {"status": "in_progress"},
                       {"head_branch": "fork"}, {"repository": {"full_name": "elsewhere/fork"}},
                       {"path": ".github/workflows/pages.yml"}):
            with self.subTest(change=change):
                self.assertFalse(merge_approved.trusted_wake(
                    api, "workflow_run", {"workflow_run": dict(event, **change)}, REPO, "main"))
        for event_name in ("push", "workflow_dispatch"):
            self.assertTrue(merge_approved.trusted_wake(api, event_name, {}, REPO, "main"))


class ProtectionTests(unittest.TestCase):
    """Exercise the production client's write boundary with a REST transport fixture."""

    def setUp(self):
        self.api = ProtectedMergeAPI(REPO, "unused", "main")
        self.transmitted = []
        self.rules_path = "rules/branches/main?per_page=100&page=1"
        self.classic_path = "branches/main/protection"
        rule = {"type": "required_status_checks", "parameters": {
            "strict_required_status_checks_policy": True,
            "required_status_checks": [{"context": "orchestrateur/revue", "integration_id": 15368}]}}
        self.routes = {
            self.rules_path: [dict(deepcopy(rule), ruleset_id=42)],
            "rulesets/42": {"id": 42, "enforcement": "active", "current_user_can_bypass": "never",
                            "rules": [rule]},
            self.classic_path: {},
        }
        transport = patch("merge_approved.GitHub.request", autospec=True, side_effect=self.transport)
        transport.start()
        self.addCleanup(transport.stop)

    def transport(self, client, path, payload=None, *, method=None):
        if method == "PUT":
            self.transmitted.append((path, payload))
            return {"merged": True, "sha": MERGED}
        result = self.routes[path]
        if isinstance(result, Exception):
            raise result
        return result

    def attempt(self):
        return self.api.request("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}, method="PUT")

    def test_active_strict_ruleset_or_classic_protection(self):
        self.assertTrue(self.attempt()["merged"])
        self.routes[self.rules_path] = []
        self.routes[self.classic_path] = {
            "enforce_admins": {"enabled": True},
            "required_status_checks": {"strict": True, "checks": [
                {"context": "orchestrateur/revue", "app_id": 15368}]}}
        self.assertTrue(self.attempt()["merged"])
        self.assertEqual(len(self.transmitted), 2)

    def test_incomplete_non_strict_bypass_or_inaccessible_protection_never_writes(self):
        initial = deepcopy(self.routes)
        for label in ("absente", "non stricte", "application inconnue", "évaluation seule",
                      "contournable", "contournement masqué", "403"):
            with self.subTest(label=label):
                self.routes = deepcopy(initial)
                source = self.routes["rulesets/42"]
                params = source["rules"][0]["parameters"]
                if label == "absente":
                    self.routes[self.rules_path] = []
                elif label == "non stricte":
                    params["strict_required_status_checks_policy"] = False
                elif label == "application inconnue":
                    params["required_status_checks"][0]["integration_id"] = None
                elif label == "évaluation seule":
                    source["enforcement"] = "evaluate"
                elif label == "contournable":
                    source["current_user_can_bypass"] = "always"
                elif label == "contournement masqué":
                    del source["current_user_can_bypass"]
                else:
                    for path in (self.rules_path, self.classic_path):
                        self.routes[path] = HTTPError(path, 403, "Forbidden", {}, None)
                with self.assertRaisesRegex(RuntimeError, "403" if label == "403" else "Fusion suspendue"):
                    self.attempt()
                self.assertEqual(self.transmitted, [])
