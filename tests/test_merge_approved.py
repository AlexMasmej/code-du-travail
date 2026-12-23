"""Regression coverage for automated merges of accepted legal contributions."""
import ast
import base64
import hashlib
import json
import re
import sys
import time
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import merge_approved
from merge_approved import ProtectedMergeAPI, merge_candidate, merge_ready, run_queue, run_target
from validate_contribution import Invalid

HEAD, BASE, MERGED = "1" * 40, "2" * 40, "3" * 40
REPO = "Owner/code-du-travail"
URL = f"https://github.com/{REPO}/actions/runs/99#base-{BASE}"
REASON = "Les exceptions et les conséquences sont conservées, y compris à l’échéance."


GATE_CONTEXT = {"__typename": "StatusContext", "context": "orchestrateur/revue", "isRequired": True, "state": "SUCCESS"}


class API:
    def __init__(self):
        self.pr = {"number": 8, "body": "Closes #7", "state": "open", "draft": False,
                   "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
                   "mergeable": True, "mergeable_state": "clean"}
        self.comments = [{"user": {"login": "Owner"}, "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        self.rules = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "orchestrateur/revue"}]}}]
        self.ready = {"classicProtection": None, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": HEAD,
                      "baseRefOid": BASE, "liveBaseRefOid": BASE,
                      "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": None,
                      "latestOpinionatedReviews": {"nodes": []}, "commits": {"nodes": [{"commit": {
                        "oid": HEAD, "statusCheckRollup": {"state": "SUCCESS", "contexts": {
                            "nodes": [dict(GATE_CONTEXT)], "pageInfo": {"hasNextPage": False}}}, "status": {"context": {
                            "state": "SUCCESS", "targetUrl": URL, "creator": {"login": "github-actions", "__typename": "Bot"}}}}}]}}
        self.run = {"repository": {"full_name": REPO}, "head_sha": BASE, "head_branch": "main",
                    "path": ".github/workflows/review.yml", "status": "completed", "conclusion": "success"}
        self.tip = BASE
        self.issue = "open"
        self.parents = [BASE, HEAD]
        self.writes = []

    def request(self, path, payload=None, *, method=None, before_merge=None):
        if method:
            if before_merge is not None:
                before_merge()
            self.writes.append((path, payload, method))
            return {"merged": True, "sha": MERGED}
        return {"rules/branches/main?per_page=100&page=1": self.rules, "pulls/8": self.pr, "actions/runs/99": self.run,
                f"compare/{BASE}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": BASE}},
                "issues/8/comments?per_page=100&page=1": self.comments,
                "issues/7": {"state": self.issue}, "git/ref/heads/main": {"object": {"sha": self.tip}},
                "git/commits/" + MERGED: {"parents": [{"sha": sha} for sha in self.parents]}}[path]


class MergeTests(unittest.TestCase):
    def candidate(self, api, **kwargs):
        with patch("merge_approved.review_pages", return_value=[api.ready]), \
             patch("merge_approved.evaluate", return_value=("success", "ok")):
            return merge_candidate(api, REPO, "main", "Owner", Path.cwd(), 8, **kwargs)

    def test_worker_queued_before_another_merge_relays_only_the_original_intent(self):
        api = API()
        api.tip = MERGED
        api.pr["changed_files"] = 1
        filing = {"filename": "contributions/simplify/B.json", "status": "added"}
        paths = []
        original = api.request

        def read(path):
            paths.append(path)
            return [filing] if path == "pulls/8/files?per_page=2" else original(path)

        with TemporaryDirectory() as temp, patch.object(api, "request", side_effect=read), \
                patch("merge_approved.evaluate") as evaluate:
            output = Path(temp) / "outputs"
            self.assertIsNone(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE,
                                         publication_output=output))
            self.assertTrue(output.exists())
            self.assertEqual(output.read_text(), "stale_merge=true\n")
            self.assertEqual(paths, ["pulls/8", "git/ref/heads/main", "pulls/8/files?per_page=2"])
            evaluate.assert_not_called()
            self.assertFalse(api.writes)

    def test_worker_relay_requires_open_legal_target_unchanged_head_and_moved_ref(self):
        filing = {"filename": "contributions/simplify/B.json", "status": "added"}
        for tip, fields, files in [
            (BASE, {}, [filing]), (MERGED, {"head": {"sha": BASE}}, [filing]),
            (MERGED, {"state": "closed"}, [filing]), (MERGED, {"draft": True}, [filing]),
            (MERGED, {"draft": None}, [filing]), (MERGED, {"base": {"ref": "other", "sha": BASE}}, [filing]),
            (MERGED, {"base": {"ref": "main", "repo": {"full_name": "other/repo"}}}, [filing]),
            (MERGED, {"number": 9}, [filing]), (MERGED, {"changed_files": 2}, [filing]),
            (MERGED, {"changed_files": None}, [filing]), (MERGED, {}, []), (MERGED, {}, [filing, filing]),
            (MERGED, {}, [dict(filing, filename="scripts/merge_approved.py")]),
            (MERGED, {}, [dict(filing, status="removed")]),
        ]:
            with self.subTest(tip=tip, fields=fields, files=files), TemporaryDirectory() as temp:
                api = API()
                api.tip = tip
                api.pr.update({"changed_files": 1, **fields})
                output = Path(temp) / "outputs"
                original = api.request
                def read(path):
                    return files if path == "pulls/8/files?per_page=2" else original(path)

                with patch.object(api, "request", side_effect=read), \
                        patch("merge_approved.evaluate", return_value=("pending", "pending")):
                    self.assertIsNone(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE,
                                                 publication_output=output))
                self.assertFalse(output.exists())
                self.assertFalse(api.writes)

    def test_stale_worker_only_redispatches_original_pair_to_existing_inspector(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/merge-approved.yml").read_text()
        self.assertIn("stale_merge: ${{ steps.merge.outputs.stale_merge }}", workflow)
        job = workflow.split("  recheck:")[1].split("  publish:")[0]
        self.assertIn("needs.merge.result == 'success' && needs.merge.outputs.stale_merge == 'true'", job)
        relay = job.split("- name: Relayer")[1]
        for value in ("inputs.pr", "inputs.head", "inputs.base", "inputs[mode]=merge",
                      "actions/workflows/review-sweep.yml/dispatches"):
            self.assertIn(value, relay)
        self.assertEqual(relay.count("gh api"), 1)
        self.assertNotIn("merge-approved.yml", relay)

    def test_confirmed_merge_reuses_publication_wake_to_retire_its_worklist_entry(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/merge-approved.yml").read_text()
        self.assertIn("merged_pr: ${{ steps.merge.outputs.merged_pr }}", workflow)
        job = workflow.split("  publish:")[1]
        self.assertIn("needs.merge.outputs.merged_pr != ''", job)
        wake = job.split("      - name: ")[1]
        for value in ("PR_NUMBER: ${{ needs.merge.outputs.merged_pr }}", "HEAD_SHA: ${{ inputs.head }}",
                      "BASE_SHA: ${{ inputs.base }}", "inputs[mode]=merge", "inputs[pr]=${PR_NUMBER}",
                      "inputs[head]=${HEAD_SHA}", "inputs[base]=${BASE_SHA}", "ref=${BRANCH}",
                      "actions/workflows/review-sweep.yml/dispatches"):
            self.assertIn(value, wake)
        self.assertEqual(wake.count("gh api"), 1)
        self.assertEqual(job.count("actions/workflows/review-sweep.yml/dispatches"), 1)
        self.assertNotIn("gh workflow run review-sweep.yml", job)

    def test_normal_merge_binds_head_and_verifies_parentage(self):
        api = API()
        with TemporaryDirectory() as temp:
            output = Path(temp) / "outputs"
            self.assertEqual(self.candidate(api, publication_output=output), MERGED)
            self.assertEqual(output.read_text(), "pr=8\n")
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
        for key, value in [("mergeStateStatus", "BLOCKED"), ("reviewDecision", "REVIEW_REQUIRED"),
                           ("mergeable", "CONFLICTING"), ("liveBaseRefOid", HEAD), ("isDraft", True)]:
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
                with self.assertRaises(Invalid):
                    merge_ready(api, REPO, "main", api.pr, HEAD, BASE)
        api.run["path"] = ".github/workflows/pages.yml"
        with patch("merge_approved.review_pages", return_value=[api.ready]):
            with self.assertRaises(Invalid):
                merge_ready(api, REPO, "main", api.pr, HEAD, BASE)
        api.run["path"] = ".github/workflows/review.yml"
        api.run["head_sha"] = HEAD
        with patch("merge_approved.review_pages", return_value=[api.ready]):
            with self.assertRaises(Invalid):
                merge_ready(api, REPO, "main", api.pr, HEAD, BASE)

    def preview(self, api):
        api.pr["mergeable_state"] = "unstable"
        api.ready.update(isCrossRepository=True, mergeStateStatus="UNSTABLE")
        preview = {"__typename": "StatusContext", "context": "Vercel", "state": "FAILURE",
                   "description": "Authorization required to deploy.", "isRequired": False,
                   "targetUrl": "https://vercel.com/git/authorize?job=123",
                   "creator": {"__typename": "Bot", "login": "vercel"}}
        rollup = api.ready["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        rollup.update(state="FAILURE", contexts={"nodes": [dict(GATE_CONTEXT), preview], "pageInfo": {"hasNextPage": False}})
        return preview, rollup["contexts"]["nodes"]

    def test_optional_authorization_on_validated_fork(self):
        api = API()
        self.preview(api)
        self.assertEqual(self.candidate(api), MERGED)

    def test_legal_merge_uses_github_requirements_on_forks_and_same_repo(self):
        for fork in (True, False):
            api = API()
            check, _ = self.preview(api)
            api.ready["isCrossRepository"] = fork
            check.update(context="diagnostic", description="Échec", targetUrl=None)
            self.assertEqual(self.candidate(api), MERGED)

    def test_unstable_green_rollup_requires_all_effective_checks(self):
        api = API()
        api.pr["mergeable_state"] = "unstable"
        api.ready["mergeStateStatus"] = "UNSTABLE"
        self.assertEqual(self.candidate(api), MERGED)
        api.writes.clear()
        api.rules[0]["parameters"]["required_status_checks"].append({"context": "build"})
        with self.assertRaisesRegex(Invalid, "absents : build"):
            self.candidate(api)
        self.assertFalse(api.writes)
        api.rules.clear()
        with self.assertRaisesRegex(Invalid, "non confirmée"):
            self.candidate(api)
        self.assertFalse(api.writes)

    def test_job_reports_required_pending_or_ambiguous_check_on_later_page(self):
        for required, message in ((True, "obligatoire build : IN_PROGRESS"), (None, "build inconnu")):
            api = API()
            self.preview(api)
            second = deepcopy(api.ready)
            rollup = second["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
            rollup["contexts"]["nodes"] = [{"__typename": "CheckRun", "name": "build",
                                            "status": "IN_PROGRESS", "isRequired": required}]
            output = StringIO()
            with (patch("merge_approved.review_pages", return_value=[api.ready, second]),
                  redirect_stdout(output), patch("merge_approved.evaluate", return_value=("success", "ok"))):
                self.assertIsNone(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE))
            self.assertIn(message, output.getvalue())
            self.assertFalse(api.writes)

    def test_graphql_readiness_uses_live_ref_even_with_stale_opening_base(self):
        api = API()
        row = deepcopy(api.ready)
        row.pop("liveBaseRefOid")
        row["baseRefOid"] = "4" * 40
        row["latestOpinionatedReviews"]["pageInfo"] = {"hasNextPage": False, "endCursor": None}
        row["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"] = {
            "nodes": [dict(GATE_CONTEXT)], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        api.graphql = Mock(return_value={"data": {"repository": {
            "ref": {"target": {"oid": BASE}}, "pullRequest": row}}})
        self.assertEqual(merge_ready(api, REPO, "main", api.pr, HEAD, BASE), "clean")
        self.assertEqual(api.graphql.call_args.args[1]["base_ref"], "refs/heads/main")
        self.assertEqual(row["baseRefOid"], "4" * 40)

    def test_live_ref_advance_on_later_readiness_page_prevents_merge(self):
        api = API()
        pages = []
        for live_base, more in ((BASE, True), (MERGED, False)):
            row = deepcopy(api.ready)
            row.pop("liveBaseRefOid")
            row["baseRefOid"] = "4" * 40
            row["latestOpinionatedReviews"]["pageInfo"] = {"hasNextPage": more, "endCursor": "next"}
            row["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"] = {
                "nodes": [dict(GATE_CONTEXT)], "pageInfo": {"hasNextPage": False, "endCursor": None}}
            pages.append({"data": {"repository": {"ref": {"target": {"oid": live_base}}, "pullRequest": row}}})
        api.graphql = Mock(side_effect=pages)
        with self.assertRaises(Invalid):
            merge_ready(api, REPO, "main", api.pr, HEAD, BASE)
        self.assertEqual(api.graphql.call_count, 2)
        self.assertEqual(api.writes, [])

    def test_legacy_queue_routes_with_actual_main_instead_of_opening_snapshot(self):
        api = API()
        api.ready["baseRefOid"] = "4" * 40
        with patch("merge_approved.run_target", return_value=8) as target:
            self.assertEqual(merge_approved.run(api, REPO, "main", "Owner", Path.cwd(), [dict(api.ready, number=8)]), 8)
        self.assertEqual(target.call_args.args[-2:], (HEAD, BASE))

    def test_duplicate_dispatch_after_merge_uses_no_second_mutation(self):
        api = API()
        with patch("merge_approved.review_pages", return_value=[api.ready]), \
             patch("merge_approved.evaluate", return_value=("success", "ok")):
            self.assertEqual(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE), 8)
            api.pr["state"] = "closed"
            api.tip = MERGED
            self.assertIsNone(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE))
        self.assertEqual(api.writes, [("pulls/8/merge", {"sha": HEAD, "merge_method": "merge"}, "PUT")])

    def test_changed_base_or_head_discards_target_before_comparison_or_refresh(self):
        for head, base in ((HEAD, MERGED), (MERGED, BASE)):
            with self.subTest(head=head, base=base):
                api = API()
                api.pr["head"]["sha"] = head
                api.tip = base
                api.request = Mock(wraps=api.request)
                self.assertIsNone(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE))
                self.assertEqual([c.args[0] for c in api.request.call_args_list],
                                 ["pulls/8", "git/ref/heads/main"])
                self.assertEqual(api.writes, [])

    def test_advancing_main_during_final_read_prevents_merge(self):
        api = API()
        request = api.request
        refs = 0

        def advancing(path, payload=None, **kwargs):
            nonlocal refs
            if path == "git/ref/heads/main":
                refs += 1
                if refs == 3:
                    api.tip = MERGED
            return request(path, payload, **kwargs)

        with patch.object(api, "request", side_effect=advancing), \
             patch("merge_approved.review_pages", return_value=[api.ready]), \
             patch("merge_approved.evaluate", return_value=("success", "ok")):
            self.assertIsNone(run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE))
        self.assertEqual(refs, 3)
        self.assertEqual(api.writes, [])


class GateCompletionRoutingTests(unittest.TestCase):
    def active_api(self):
        api = API()
        api.run.update(id=99, event="workflow_dispatch", display_title=f"revue #8 {HEAD} {BASE}",
                       repository={"id": 123, "full_name": REPO},
                       head_repository={"id": 123, "full_name": REPO},
                       status="in_progress", conclusion=None)
        return api

    def worker(self, api):
        with patch("merge_approved.review_pages", side_effect=lambda *args: [deepcopy(api.ready)]), \
             patch("merge_approved.evaluate", return_value=("success", "ok")), redirect_stdout(StringIO()):
            return run_target(api, REPO, "main", "Owner", Path.cwd(), 8, HEAD, BASE)

    def test_unbound_failed_or_unknown_gate_never_waits_or_retries(self):
        changes = [
            {"id": 100}, {"id": None}, {"event": "issue_comment"}, {"event": None},
            {"display_title": f"revue #9 {HEAD} {BASE}"},
            {"display_title": f"revue #8 {'4' * 40} {BASE}"}, {"display_title": "revue #8"},
            {"display_title": "revue #signal"}, {"head_sha": HEAD}, {"head_branch": "other"},
            {"path": ".github/workflows/pages.yml"},
            {"repository": {"id": 124, "full_name": REPO}},
            {"repository": {"full_name": REPO}},
            {"head_repository": {"id": 124, "full_name": REPO}},
            {"head_repository": {"id": 123, "full_name": "someone/fork"}},
            {"head_repository": None}, {"status": "waiting"},
            {"status": "completed", "conclusion": "failure"},
            {"status": "completed", "conclusion": "cancelled"},
            {"status": "completed", "conclusion": None}, {"conclusion": "success"},
        ]
        for change in changes:
            with self.subTest(change=change):
                api = self.active_api()
                api.run.update(change)
                with patch("merge_approved.time.sleep") as sleep, \
                     patch("merge_approved.merge_candidate", wraps=merge_candidate) as candidate:
                    self.assertIsNone(self.worker(api))
                sleep.assert_not_called()
                self.assertEqual(candidate.call_count, 1)
                self.assertEqual(api.writes, [])

    def test_gate_still_running_or_failed_after_wait_has_no_second_retry(self):
        for state, conclusion in (("in_progress", None), ("queued", None), ("completed", "failure")):
            with self.subTest(state=state, conclusion=conclusion):
                api = self.active_api()
                def finish(seconds):
                    self.assertEqual(seconds, 25)
                    api.run.update(status=state, conclusion=conclusion)
                with patch("merge_approved.time.sleep", side_effect=finish) as sleep, \
                     patch("merge_approved.merge_candidate", wraps=merge_candidate) as candidate:
                    self.assertIsNone(self.worker(api))
                sleep.assert_called_once_with(25)
                self.assertEqual(candidate.call_count, 2)
                self.assertTrue(all(call.args[0] is api for call in candidate.call_args_list))
                self.assertEqual(api.writes, [])


class SweepAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/review-sweep.yml").read_text()
        cls.admission = cls.workflow.split("\nconcurrency:\n", 1)[1].split("\npermissions:", 1)[0]
        cls.group = cls.folded(cls.admission, "  group")
        cls.run_name = cls.folded(cls.workflow, "run-name")

    @staticmethod
    def folded(text, key):
        indent = len(key) - len(key.lstrip()) + 2
        match = re.search(r"^" + re.escape(key) + r": >-\n((?: {" + str(indent) + r"}.+\n)+)", text, re.M)
        if match is None:
            raise AssertionError(f"Missing folded expression: {key}")
        return " ".join(line.strip() for line in match[1].splitlines())

    @staticmethod
    def expression(source, context):
        """Evaluate only the expression subset used here, without eval or getattr."""
        if not (source.startswith("${{") and source.endswith("}}")):
            raise AssertionError("Expected a GitHub expression")
        source = source[3:-2].strip().replace("&&", " and ").replace("||", " or ")

        def value(node):
            if isinstance(node, ast.Constant) and type(node.value) in (str, int, bool):
                return node.value
            if isinstance(node, ast.Name) and node.id in {"github", "inputs"}:
                return context.get(node.id, {})
            if isinstance(node, ast.Attribute):
                parent = value(node.value)
                return parent.get(node.attr, "") if isinstance(parent, dict) else ""
            if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
                result = value(node.values[0])
                for child in node.values[1:]:
                    if isinstance(node.op, ast.And) and not result or isinstance(node.op, ast.Or) and result:
                        break
                    result = value(child)
                return result
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                left, right = value(node.left), value(node.comparators[0])
                if isinstance(left, str) and isinstance(right, str):
                    left, right = left.casefold(), right.casefold()
                return (left == right) if isinstance(node.ops[0], ast.Eq) else (left != right)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "format" and not node.keywords:
                template, *arguments = [value(arg) for arg in node.args]
                return template.format(*arguments)
            raise AssertionError(f"Unsupported expression node: {type(node).__name__}")

        return value(ast.parse(source, mode="eval").body)

    @staticmethod
    def event(run_id, event="workflow_dispatch", *, inputs=None, ref="main", attempt=1):
        return {"github": {"event_name": event, "ref_name": ref, "run_id": run_id, "run_attempt": attempt,
                           "event": {"repository": {"default_branch": "main"}}}, "inputs": inputs or {}}

    class Admission:
        """GitHub's single-pending workflow admission, before the serialized job."""
        def __init__(self, group):
            self.group = group
            self.active, self.pending, self.groups = {}, {}, {}
            self.admitted, self.cancelled = [], []

        def arrive(self, name, event):
            group = self.groups[name] = self.group(event).casefold()
            if group not in self.active:
                self.active[group] = name
                self.admitted.append(name)
            else:
                if group in self.pending:
                    self.cancelled.append(self.pending[group])
                self.pending[group] = name

        def finish(self, name):
            group = self.groups[name]
            if self.active.pop(group) != name:
                raise AssertionError("Only the active workflow can finish")
            if group in self.pending:
                promoted = self.pending.pop(group)
                self.active[group] = promoted
                self.admitted.append(promoted)

    def admission_model(self):
        self.assertIn("\n  queue: single\n", self.admission)
        self.assertIn("\n  cancel-in-progress: false", self.admission)
        return self.Admission(lambda event: self.expression(self.group, event))

    def test_ordinary_burst_coalesces_before_writer_but_keeps_all_exact_targets(self):
        model = self.admission_model()
        model.arrive("ordinary-0", self.event(1, "schedule"))
        targets = {8: "merge", 16: "recheck", 24: "filing"}
        for index in range(1, 31):
            model.arrive(f"ordinary-{index}", self.event(100 + index, ("push", "schedule", "workflow_dispatch")[index % 3]))
            if index in targets:
                mode = targets[index]
                model.arrive(mode, self.event(200 + index, inputs={"mode": mode, "pr": str(index), "head": HEAD, "base": BASE}))
        self.assertEqual(model.admitted, ["ordinary-0", "merge", "recheck", "filing"])
        self.assertEqual(list(model.pending.values()), ["ordinary-30"])
        self.assertEqual(model.cancelled, [f"ordinary-{index}" for index in range(1, 30)])
        # Finishing the first broad wake admits only the newest broad, after the
        # exact targets already waiting for the same single checkpoint writer.
        model.finish("ordinary-0")
        self.assertEqual(model.admitted, ["ordinary-0", "merge", "recheck", "filing", "ordinary-30"])
        self.assertFalse(model.pending)

    def test_fresh_heartbeat_cannot_replace_an_ordinary_recovery_wake(self):
        model = self.admission_model()
        model.arrive("ordinary-running", self.event(1, "push"))
        model.arrive("ordinary-pending", self.event(2, "schedule"))
        for number in range(3, 6):
            model.arrive(f"heartbeat-{number}", self.event(number, inputs={"mode": "heartbeat"}))
        self.assertEqual(model.admitted, ["ordinary-running", "heartbeat-3"])
        self.assertEqual(set(model.pending.values()), {"ordinary-pending", "heartbeat-5"})
        self.assertEqual(model.cancelled, ["heartbeat-4"])
        model.finish("ordinary-running")
        self.assertEqual(model.admitted[-1], "ordinary-pending")

    def test_targets_partial_inputs_other_refs_and_relays_never_share_admission(self):
        payloads = [{"mode": mode, "pr": "8", "head": HEAD, "base": BASE}
                    for mode in ("merge", "recheck", "filing")]
        payloads += [{"mode": mode} for mode in ("recheck", "filing")]
        payloads += [{key: value} for key, value in (("pr", "8"), ("head", HEAD), ("base", BASE))]
        payloads += [{"pr": "0"}, {"mode": "heartbeat", "head": "invalid"}, {"pr": "8", "base": BASE}]
        events = [self.event(index + 1, inputs=payload) for index, payload in enumerate(payloads)]
        events += [self.event(100, ref="other"), self.event(101, "workflow_run"), self.event(1, inputs=payloads[0], attempt=2)]
        groups = [self.expression(self.group, event) for event in events]
        self.assertEqual(len(set(groups)), len(events))
        for event, group in zip(events, groups):
            with self.subTest(event=event):
                github = event["github"]
                self.assertEqual(group, f"file-des-revues-signal-{github['run_id']}-{github['run_attempt']}")
        for event in ("schedule", "push", "workflow_dispatch"):
            self.assertEqual(self.expression(self.group, self.event(999, event)), "file-des-revues-admission-ordinary")
        self.assertEqual(self.expression(self.group, self.event(999, inputs={"mode": "heartbeat"})),
                         "file-des-revues-admission-heartbeat")
        # These malformed targeted modes fail validation without inspecting.
        # They must not replace the ordinary wake that would make progress.
        model = self.admission_model()
        model.arrive("ordinary-running", self.event(1000, "push"))
        model.arrive("ordinary-pending", self.event(1001, "schedule"))
        for number, mode in enumerate(("recheck", "filing"), 1002):
            model.arrive(mode, self.event(number, inputs={"mode": mode}))
        self.assertEqual(model.admitted, ["ordinary-running", "recheck", "filing"])
        self.assertEqual(list(model.pending.values()), ["ordinary-pending"])
        self.assertFalse(model.cancelled)

    def test_run_name_exposes_each_target_mode_and_full_pair_without_claiming_partial_inputs(self):
        for mode in ("merge", "recheck", "filing"):
            event = self.event(1, inputs={"mode": mode, "pr": "8", "head": HEAD, "base": BASE})
            self.assertEqual(self.expression(self.run_name, event), f"Inspection {mode} #8 {HEAD} {BASE}")
        event = self.event(2, inputs={"pr": "8", "head": HEAD, "base": BASE})
        self.assertEqual(self.expression(self.run_name, event), f"Inspection merge #8 {HEAD} {BASE}")
        for inputs in ({}, {"pr": "8", "head": HEAD}, {"head": HEAD, "base": BASE}):
            self.assertEqual(self.expression(self.run_name, self.event(3, inputs=inputs)), "File des revues")
        self.assertEqual(self.expression(self.run_name, self.event(4, inputs={"mode": "heartbeat"})), "Inspection de secours")

    def test_admission_preserves_the_single_checkpoint_writer_and_recovery_relay(self):
        jobs = self.workflow.split("\njobs:\n", 1)[1]
        self.assertEqual(re.findall(r"^  ([a-z_]+):$", jobs, re.M), ["relay", "inspect"])
        relay, inspect = jobs.split("  relay:\n", 1)[1].split("\n  inspect:\n", 1)
        self.assertIn("group: file-des-revues\n      queue: max\n      cancel-in-progress: false", inspect)
        self.assertIn("group: file-des-revues-reveils\n      queue: single\n      cancel-in-progress: false", relay)
        self.assertNotIn("github.event.workflow_run.conclusion", relay)
        self.assertNotIn("actions/cache", relay)
        self.assertEqual(self.workflow.count("SWEEP_CHECKPOINT:"), 1)
        self.assertEqual(self.workflow.count("actions/cache/save@"), 1)
        self.assertIn("--verify-checkpoint", inspect)
        self.assertIn("SWEEP_STATE:", inspect)
        self.assertIn("--min-interval 600", inspect)


class OwnerMergeTests(unittest.TestCase):
    def setUp(self):
        self.repo = "AlexMasmej/code-du-travail"
        self.api = ProtectedMergeAPI(self.repo, "unused", "main")
        self.number = 253
        description = merge_approved.OWNER_APPROVED
        self.metadata = {"id": 123, "full_name": self.repo, "owner": {"id": 26338480}}
        self.pr = {
            "number": self.number, "state": "open", "draft": False, "changed_files": 1,
            "title": "[ADMIN] Mise à jour de la fusion", "body": "",
            "user": {"id": 26338480, "login": "AlexMasmej", "type": "User"},
            "base": {"repo": dict(self.metadata), "ref": "main", "sha": BASE},
            "head": {"repo": dict(self.metadata), "ref": "maintenance/merge", "sha": HEAD},
            "mergeable": True, "mergeable_state": "clean",
        }
        self.ready = dict(API().ready, isCrossRepository=False)
        commit = self.ready["commits"]["nodes"][0]["commit"]
        self.gate = commit["status"]["context"]
        self.required_check = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS",
                               "isRequired": True}
        self.rollup = commit["statusCheckRollup"]
        self.rollup.update(contexts={"pageInfo": {"hasNextPage": False}, "nodes": [
            {"__typename": "StatusContext", "context": "orchestrateur/revue", "state": "SUCCESS", "isRequired": True},
            self.required_check,
        ]})
        self.gate.update(description=description, targetUrl=f"https://github.com/{self.repo}/actions/runs/99#base-{BASE}")
        self.run = dict(API().run, repository={"full_name": self.repo}, display_title=f"revue #253 {HEAD} {BASE}")
        path = ".github/workflows/merge-approved.yml"
        def tree(sha):
            return {"truncated": False, "tree": [{"path": path, "type": "blob", "mode": "100644", "sha": sha}]}
        self.events = []
        self.routes = {
            "pulls/253": self.pr, "git/ref/heads/main": {"object": {"type": "commit", "sha": BASE}},
            f"compare/{BASE}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": BASE}, "files": [
                {"status": "modified", "filename": path, "sha": "b"*40}]},
            f"git/trees/{BASE}?recursive=1": tree("a"*40), f"git/trees/{HEAD}?recursive=1": tree("b"*40),
            "issues/253/events?per_page=100&page=1": self.events, "actions/runs/99": self.run,
            "rules/branches/main?per_page=100&page=1": [],
            "branches/main/protection": {"enforce_admins": {"enabled": True}, "required_status_checks": {
                "strict": True, "checks": [{"context": "orchestrateur/revue", "app_id": 15368}]}},
            f"git/commits/{MERGED}": {"parents": [{"sha": BASE}, {"sha": HEAD}]},
        }
        self.writes = []
        self.during_protection = None
        self.checkout = BASE

    def transport(self, client, path, payload=None, *, method=None):
        if method == "PUT":
            self.writes.append((path, payload))
            return {"merged": True, "sha": MERGED}
        if path == "branches/main/protection" and self.during_protection:
            self.during_protection()
        return deepcopy(self.routes[path])

    def merge(self, publication_output=None):
        with patch("merge_approved.GitHub.request", autospec=True, side_effect=self.transport), \
             patch("merge_approved.subprocess.check_output", return_value=self.checkout), \
             patch("merge_approved.review_pages", side_effect=lambda *args: [deepcopy(self.ready)]):
            return run_target(self.api, self.repo, "main", "AlexMasmej", Path.cwd(), 253, HEAD, BASE,
                              publication_output=publication_output)

    def test_owner_uses_protected_merge_without_legal_data_ci_or_publication(self):
        with TemporaryDirectory() as temp, patch("merge_approved.evaluate") as legal:
            output = Path(temp) / "outputs"
            self.assertEqual(self.merge(output), 253)
            self.pr["state"] = "closed"
            self.assertIsNone(self.merge(output))
            self.assertFalse(output.exists())
            legal.assert_not_called()
        self.assertEqual(self.writes, [("pulls/253/merge", {"sha": HEAD, "merge_method": "merge"})])

    def test_another_prs_status_legacy_approval_or_unfinished_check_cannot_merge(self):
        for desc, title, state in [
            (merge_approved.OWNER_APPROVED, f"revue #252 {HEAD} {BASE}", "SUCCESS"),
            (merge_approved.OWNER_APPROVED, f"revue #253 {'4'*40} {BASE}", "SUCCESS"),
            ("Dossier conforme.", f"revue #253 {HEAD} {BASE}", "SUCCESS"),
            (merge_approved.OWNER_APPROVED, f"revue #253 {HEAD} {BASE}", "PENDING"),
        ]:
            with self.subTest(title=title, state=state):
                self.gate["description"], self.run["display_title"] = desc, title
                self.rollup["state"] = state
                self.required_check["status"] = "IN_PROGRESS" if state == "PENDING" else "COMPLETED"
                self.assertIsNone(self.merge())
                self.assertFalse(self.writes)

    def test_owner_ignores_only_explicitly_optional_checks_and_never_a_blocked_merge(self):
        self.pr["mergeable_state"] = "unstable"
        self.ready["mergeStateStatus"] = "UNSTABLE"
        self.rollup["state"] = "FAILURE"
        self.required_check["conclusion"] = "FAILURE"
        self.assertIsNone(self.merge())
        del self.required_check["isRequired"]
        self.assertIsNone(self.merge())
        self.required_check["isRequired"] = False
        self.ready["mergeStateStatus"] = "BLOCKED"
        self.assertIsNone(self.merge())
        self.assertFalse(self.writes)
        self.ready["mergeStateStatus"] = "UNSTABLE"
        self.assertEqual(self.merge(), 253)
        self.assertEqual(len(self.writes), 1)

    def test_prior_or_reverted_title_edit_at_write_boundary_blocks_owner_merge(self):
        for mutation in [
            lambda: self.events.append({"event": "renamed"}),
            lambda: self.pr.update(title="[ADMIN] Changement récent"),
            lambda: self.pr["user"].update(id=1),
            lambda: self.pr["head"]["repo"].update(id=999),
            lambda: self.routes["git/ref/heads/main"]["object"].update(sha="4"*40),
        ]:
            with self.subTest(mutation=mutation):
                self.during_protection = mutation
                self.assertIsNone(self.merge())
                self.assertFalse(self.writes)
                self.events.clear()
                self.pr["title"] = "[ADMIN] Mise à jour de la fusion"
                self.pr["user"]["id"] = 26338480
                self.pr["head"]["repo"]["id"] = self.metadata["id"]
                self.routes["git/ref/heads/main"]["object"]["sha"] = BASE

    def test_edited_title_cannot_fall_into_a_legal_evaluation(self):
        self.events.append({"event": "renamed"})
        with patch("merge_approved.evaluate") as legal:
            self.assertIsNone(self.merge())
            legal.assert_not_called()
        self.assertFalse(self.writes)

    def test_stale_worker_checkout_or_missing_strict_protection_blocks(self):
        self.checkout = "4" * 40
        self.assertIsNone(self.merge())
        self.checkout = BASE
        self.routes["branches/main/protection"] = {}
        with self.assertRaisesRegex(RuntimeError, "strict"):
            self.merge()
        self.assertFalse(self.writes)


class ForkSyncCredentialTests(unittest.TestCase):
    @staticmethod
    def response(body=None):
        stream = BytesIO(json.dumps({} if body is None else body).encode())
        stream.headers = {"X-RateLimit-Remaining": "4000"}
        return stream

    def test_optional_client_accepts_only_its_bound_repository_pr_head_put(self):
        client = merge_approved.ForkSyncAPI(REPO, "fork-test-token", 113, HEAD)
        with patch("orchestrator_gate.urlopen", return_value=self.response({"message": "Updating pull request branch."})) as send:
            result = client.request("pulls/113/update-branch", {"expected_head_sha": HEAD}, method="PUT")
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, f"https://api.github.com/repos/{REPO}/pulls/113/update-branch")
        self.assertEqual(request.get_method(), "PUT")
        self.assertEqual(json.loads(request.data), {"expected_head_sha": HEAD})
        self.assertEqual(request.get_header("Authorization"), "Bearer fork-test-token")
        self.assertIn("Updating", result["message"])

    def test_optional_transport_rejects_other_routes_heads_repositories_and_helpers(self):
        client = merge_approved.ForkSyncAPI(REPO, "fork-test-token", 113, HEAD)
        attempts = [
            lambda: client.request("pulls/113/update-branch"),
            lambda: client.request("pulls/114/update-branch", {"expected_head_sha": HEAD}, method="PUT"),
            lambda: client.request("pulls/113/update-branch", {"expected_head_sha": "9" * 40}, method="PUT"),
            lambda: client.request("pulls/113/update-branch", {"expected_head_sha": HEAD, "base": BASE}, method="PUT"),
            lambda: client.request("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}, method="PUT"),
            lambda: client.request("issues/113/comments", {"body": "notice"}, method="POST"),
            lambda: client.request("statuses/" + HEAD, {"state": "success"}, method="POST"),
            lambda: client.graphql("query { viewer { login } }", {}),
            lambda: client.quota_preflight(),
            lambda: client._send("https://api.github.com/repos/Another/repo/pulls/113/update-branch",
                                 {"expected_head_sha": HEAD}, "PUT", "pulls/113/update-branch"),
        ]
        with patch("orchestrator_gate.urlopen") as send:
            for attempt in attempts:
                with self.subTest(attempt=attempt), self.assertRaises(Invalid):
                    attempt()
        send.assert_not_called()

    def test_primary_reads_notice_graphql_same_repo_update_and_merge_keep_primary_identity(self):
        api = ProtectedMergeAPI(REPO, "base-test-token", "main", fork_sync_token="fork-test-token")
        calls = []
        def transport(request, **kwargs):
            calls.append((request.full_url, request.get_method(), request.get_header("Authorization")))
            return self.response({"data": {}} if request.full_url.endswith("/graphql") else {})
        def confirm():
            api.request("pulls/113")
            return True
        with patch("orchestrator_gate.urlopen", side_effect=transport), patch("merge_approved.require_strict_gate"):
            api.request("pulls/113/update-branch", {"expected_head_sha": HEAD}, method="PUT")
            api.request("pulls/113/update-branch", {"expected_head_sha": HEAD}, method="PUT",
                        fork_sync=True, before_sync=confirm)
            api.request("issues/113/comments", {"body": "Actualisation de la contribution. Avis.\n\n"
                        f"<!-- actualisation-fork:{HEAD} -->"})
            api.graphql("query { viewer { login } }", {})
            api.request("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}, method="PUT")
        alternate = [row for row in calls if row[2] == "Bearer fork-test-token"]
        self.assertEqual(alternate, [(f"https://api.github.com/repos/{REPO}/pulls/113/update-branch", "PUT", "Bearer fork-test-token")])
        self.assertEqual(len(calls), 6)
        self.assertEqual(api.headers["Authorization"], "Bearer base-test-token")

    def test_missing_optional_secret_preserves_default_identity(self):
        api = ProtectedMergeAPI(REPO, "base-test-token", "main")
        with patch("orchestrator_gate.urlopen", return_value=self.response()) as send:
            api.request("pulls/113/update-branch", {"expected_head_sha": HEAD}, method="PUT",
                        fork_sync=True, before_sync=lambda: True)
        self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer base-test-token")

    def test_stale_authorization_or_misrouted_optional_identity_never_sends_request(self):
        api = ProtectedMergeAPI(REPO, "base-test-token", "main", fork_sync_token="fork-test-token")
        with patch("orchestrator_gate.urlopen") as send:
            with self.assertRaisesRegex(Invalid, "décision a changé"):
                api.request("pulls/113/update-branch", {"expected_head_sha": HEAD}, method="PUT",
                            fork_sync=True, before_sync=lambda: False)
            with self.assertRaises(Invalid):
                api.request("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}, method="PUT",
                            fork_sync=True, before_sync=lambda: True)
        send.assert_not_called()

    def test_configured_identity_failure_never_falls_back_or_exposes_credential(self):
        api = ProtectedMergeAPI(REPO, "base-test-token", "main", fork_sync_token="fork-test-token")
        error = HTTPError("https://api.github.com/repos/Owner/code-du-travail/pulls/113/update-branch",
                          403, "Forbidden", {}, BytesIO(b'{"message":"Resource not accessible by integration"}'))
        with patch("orchestrator_gate.urlopen", side_effect=error) as send:
            with self.assertRaises(HTTPError) as caught:
                api.request("pulls/113/update-branch", {"expected_head_sha": HEAD}, method="PUT",
                            fork_sync=True, before_sync=lambda: True)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer fork-test-token")
        self.assertEqual(caught.exception.code, 403)
        self.assertNotIn("fork-test-token", str(caught.exception))
        self.assertNotIn("base-test-token", str(caught.exception))


class SyncCheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.checkpoint = self.root / "state.json"
        self.output = self.root / "output"
        self.api = Mock()
        self.api.reserve = 0
        self.api._reserve_stop = None
        self.target = {"pr": "113", "head": HEAD, "base": BASE}

    def run_target(self):
        with redirect_stdout(StringIO()):
            return merge_approved.checkpointed_target(self.api, REPO, "main", "Owner", self.root,
                self.target, self.checkpoint, publication_output=self.output)

    def test_provider_delay_is_saved_and_blocks_even_the_next_quota_probe(self):
        now = 1800000000
        with patch("merge_approved.time.time", return_value=now):
            error = merge_approved.GitHubRateLimit("Quota", {"Retry-After": "7200"})
        with patch("merge_approved.time.time", return_value=now), \
             patch("merge_approved.run_target", side_effect=error) as target:
            with self.assertRaises(merge_approved.GitHubRateLimit):
                self.run_target()
            target.assert_called_once()
        self.assertEqual(json.loads(self.checkpoint.read_text())["retry_at"], now + 7200)
        self.assertEqual(self.output.read_text(), "checkpoint=changed\n")
        self.api.reset_mock()
        with patch("merge_approved.time.time", return_value=now + 7199), patch("merge_approved.run_target") as target:
            self.assertIsNone(self.run_target())
            target.assert_not_called()
        self.assertEqual(self.api.mock_calls, [])
        with patch("merge_approved.time.time", return_value=now + 7200), patch("merge_approved.run_target", return_value=None):
            self.assertIsNone(self.run_target())
        self.api.quota_preflight.assert_called_once()
        self.assertEqual(self.api.reserve, 0)

    def test_acknowledged_merge_can_confirm_parents_when_soft_floor_is_crossed(self):
        self.api = ProtectedMergeAPI(REPO, "unused", "main")
        def probe():
            self.assertEqual(self.api.reserve, 100)
        def response(body, remaining):
            stream = BytesIO(json.dumps(body).encode())
            stream.headers = {"X-RateLimit-Remaining": str(remaining)}
            return stream
        responses = [response({"merged": True, "sha": MERGED}, 100),
                     response({"parents": [{"sha": BASE}, {"sha": HEAD}]}, 99)]
        def merge(api, *args, **kwargs):
            self.assertEqual(api.reserve, 0)
            result = api.request("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}, method="PUT")
            parents = api.request("git/commits/" + result["sha"])["parents"]
            self.assertEqual([p["sha"] for p in parents], [BASE, HEAD])
            return 113
        with patch.object(self.api, "quota_preflight", side_effect=probe), \
             patch("merge_approved.require_strict_gate"), \
             patch("orchestrator_gate.urlopen", side_effect=responses) as transport, \
             patch("merge_approved.run_target", side_effect=merge):
            self.assertEqual(self.run_target(), 113)
        self.assertEqual(transport.call_count, 2)
        self.assertIsNone(self.api._reserve_stop)

    def test_corrupt_checkpoint_fails_closed_without_github(self):
        cases = ("broken", "[]", '{"version":1}', '{"version":1,"retry_at":true,"sync":{}}',
                 '{"version":1,"retry_at":0,"sync":{"113":{"head":"bad"}}}')
        for contents in cases:
            with self.subTest(contents=contents):
                self.checkpoint.write_text(contents)
                with self.assertRaises(Invalid):
                    self.run_target()
        self.assertEqual(self.api.mock_calls, [])
        self.assertFalse(self.output.exists())

    def test_checkpoint_save_failure_never_emits_persistence_output(self):
        with patch("merge_approved.run_target", return_value=None), \
             patch("merge_approved.Path.replace", side_effect=OSError("checkpoint unavailable")):
            with self.assertRaisesRegex(OSError, "checkpoint unavailable"):
                self.run_target()
        self.assertFalse(self.output.exists())
        self.assertFalse(self.checkpoint.exists())

    def test_confirmed_merge_output_survives_later_checkpoint_failure(self):
        with patch("merge_approved.run_target", return_value=113), \
             patch("merge_approved.Path.replace", side_effect=OSError("checkpoint unavailable")):
            with self.assertRaisesRegex(OSError, "checkpoint unavailable"):
                self.run_target()
        self.assertEqual(self.output.read_text(), "merged_pr=113\n")
        self.assertFalse(self.checkpoint.exists())

    def test_unchanged_missing_consent_costs_one_read_and_new_consent_resumes_full_checks(self):
        now = 1800000000
        state = {"sync": {"113": dict(head=HEAD, attempts=0, attempted_at=now,
                 retry_at=now, reason="consent", consent=False, capability="")}}
        current = {"state": "open", "draft": False, "maintainer_can_modify": False,
                   "head": {"sha": HEAD, "repo": {"full_name": "contributor/fork"}},
                   "base": {"ref": "main", "repo": {"full_name": REPO}}}
        self.api.request.return_value = current
        with patch("merge_approved.merge_candidate", return_value=MERGED) as candidate, redirect_stdout(StringIO()):
            self.assertIsNone(merge_approved.run_target(self.api, REPO, "main", "Owner", self.root,
                              113, HEAD, BASE, retry_state=state))
            self.api.request.assert_called_once_with("pulls/113")
            candidate.assert_not_called()
            current["maintainer_can_modify"] = True
            self.assertEqual(merge_approved.run_target(self.api, REPO, "main", "Owner", self.root,
                             113, HEAD, BASE, retry_state=state), 113)
            candidate.assert_called_once()

    def test_same_head_cooldown_survives_main_advance_without_repeating_api_work(self):
        now = 1800000000
        state = {"sync": {"113": dict(head=HEAD, attempts=1, attempted_at=now,
                 retry_at=now + 1800, reason="permission", consent=True, capability="")}}
        with patch("merge_approved.time.time", return_value=now + 1), redirect_stdout(StringIO()):
            for base in (BASE, "9" * 40):
                self.assertIsNone(merge_approved.run_target(self.api, REPO, "main", "Owner", self.root,
                                  113, HEAD, base, retry_state=state))
        self.assertEqual(self.api.mock_calls, [])

    def test_completed_and_old_records_are_removed_and_checkpoint_stays_bounded(self):
        now = 1800000000
        def run(*args, retry_state, **kwargs):
            for number in range(1, 530):
                attempted = now - number
                retry_state["sync"][str(number)] = dict(head=HEAD, attempts=1, attempted_at=attempted,
                    retry_at=attempted + 1800, reason="permission", consent=True, capability="")
            old = now - merge_approved.SYNC_RETENTION - 1801
            retry_state["sync"]["900"] = dict(head=HEAD, attempts=1, attempted_at=old,
                retry_at=old + 1800, reason="permission", consent=True, capability="")
            return 113
        with patch("merge_approved.time.time", return_value=now), patch("merge_approved.run_target", side_effect=run):
            self.assertEqual(self.run_target(), 113)
        records = json.loads(self.checkpoint.read_text())["sync"]
        self.assertEqual(len(records), merge_approved.SYNC_RECORD_LIMIT)
        self.assertNotIn("113", records)
        self.assertNotIn("900", records)


class SyncNoticeWriteGuardTests(unittest.TestCase):
    def setUp(self):
        self.api = ProtectedMergeAPI(REPO, "unused", "main")
        self.record = dict(head=HEAD, attempts=1, attempted_at=1800000000,
                           retry_at=1800001800, reason="permission", consent=True, capability="")
        self.body = ("Actualisation de la contribution. Réessai borné.\n\n<!-- actualisation-reprise:"
                     + json.dumps(self.record) + f" -->\n\n<!-- actualisation-fork:{HEAD} -->")
        self.current = {"id": 501, "issue_url": f"https://api.github.com/repos/{REPO}/issues/113",
                        "user": {"login": "github-actions[bot]", "id": merge_approved.ACTIONS_BOT_ID, "type": "Bot"},
                        "body": f"Actualisation de la contribution. Ancienne consigne.\n\n<!-- actualisation-fork:{HEAD} -->"}
        self.writes = []

    def transport(self, client, path, payload=None, *, method=None):
        if method == "PATCH":
            self.writes.append((path, payload))
            return dict(self.current, **payload)
        return deepcopy(self.current)

    def edit(self, guard=lambda: True):
        with patch("merge_approved.GitHub.request", autospec=True, side_effect=self.transport):
            return self.api.request("issues/comments/501", {"body": self.body}, method="PATCH",
                                    notice_pr=113, before_notice=guard)

    def test_only_verified_same_pr_bot_notice_is_editable(self):
        guard = Mock(return_value=True)
        self.edit(guard)
        guard.assert_called_once()
        self.assertEqual(len(self.writes), 1)

    def test_notice_metadata_edit_does_not_change_legal_decision_or_history(self):
        from verdict_proof import history_snapshot, selected_verdict
        decision = {"id": 400, "user": {"login": "Owner", "type": "User"},
                    "created_at": "2026-12-05T00:00:00Z", "updated_at": "2026-12-05T00:00:00Z",
                    "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}
        before = [decision, deepcopy(self.current)]
        after = [decision, self.edit()]
        self.assertEqual(history_snapshot(before, "Owner"), history_snapshot(after, "Owner"))
        self.assertEqual(selected_verdict(before, "Owner"), selected_verdict(after, "Owner"))

    def test_foreign_comment_identity_marker_and_stale_authorization_block_patch(self):
        for change in ("login", "id", "actor_id", "type", "issue", "marker", "withdrawn"):
            with self.subTest(change=change):
                self.setUp()
                if change == "login":
                    self.current["user"]["login"] = "contributeur"
                elif change == "id":
                    self.current["id"] = 502
                elif change == "actor_id":
                    self.current["user"]["id"] = 1
                elif change == "type":
                    self.current["user"]["type"] = "User"
                elif change == "issue":
                    self.current["issue_url"] = f"https://api.github.com/repos/{REPO}/issues/114"
                elif change == "marker":
                    self.current["body"] = self.current["body"].replace(HEAD, "9" * 40)
                with self.assertRaises(Invalid):
                    self.edit(lambda: change != "withdrawn")
                self.assertEqual(self.writes, [])

    def test_bad_retry_metadata_never_reaches_patch(self):
        for record in (dict(self.record, head="9" * 40), dict(self.record, retry_at=1800000001),
                       dict(self.record, consent=False), dict(self.record, token="forbidden")):
            with self.subTest(record=record):
                self.body = ("Actualisation de la contribution.\n\n<!-- actualisation-reprise:"
                             + json.dumps(record) + f" -->\n\n<!-- actualisation-fork:{HEAD} -->")
                with self.assertRaises(Invalid):
                    self.edit()
        self.assertEqual(self.writes, [])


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
        self.update_attempts = []
        self.notice_writes = []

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
             patch("merge_approved.review_pages", side_effect=lambda *args: [deepcopy(self.ready)]):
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
             patch("subprocess.run") as wake:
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
            recheck = self.base_tree / "recheck-output"
            with patch("merge_approved.review_pages", return_value=[row]), redirect_stdout(output):
                self.assertIsNone(run_target(self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE,
                                             publication_output=recheck))
            self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])
            self.assertEqual(recheck.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")
            wake.assert_not_called()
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
        self.comments[:] = [self.decision(self.old)]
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
             patch("subprocess.run") as wake:
            self.refresh_fixture()
            self.pr["head"]["sha"] = self.old
            self.pr["maintainer_can_modify"] = False
            row = dict(self.ready, headRefOid=self.old)
            recheck = self.base_tree / "recheck-output"
            with patch("merge_approved.review_pages", return_value=[row]):
                for _ in range(2):
                    self.assertFalse(merge_approved.refresh_candidate(
                        self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE,
                        recheck_output=recheck))
            wake.assert_not_called()
            self.assertFalse(recheck.exists())
        self.assertEqual(len(notices), 1)
        self.assertIn(f"<!-- actualisation-fork:{self.old} -->", notices[0])
        self.assertEqual(self.writes, [])

    def refresh_with_recheck(self, output, *, after_update=None, after_proof=None, update_error=None,
                             retry_state=None, capability="", initial_comments=None, before_refresh=None, notice_error=None,
                             observe_request=None, through_worker=False):
        original_transport = self.transport
        original_proof = merge_approved.verified_refresh

        def transport(client, path, payload=None, *, method=None):
            if observe_request:
                observe_request(client, path, method)
            if path == "pulls/113/update-branch":
                self.update_attempts.append((path, payload))
                if update_error:
                    raise update_error
                self.assertEqual((method, payload), ("PUT", {"expected_head_sha": self.old}))
                self.writes.append((path, payload))
                self.pr["head"]["sha"] = HEAD
                if after_update:
                    after_update()
                return {"message": "Updating pull request branch."}
            if path == "issues/113/comments" and payload:
                if notice_error:
                    raise notice_error
                self.notice_writes.append((method or "POST", path))
                self.comments.append({"id": 501, "user": {"login": "github-actions[bot]", "type": "Bot",
                                                          "id": merge_approved.ACTIONS_BOT_ID},
                                      "issue_url": f"https://api.github.com/repos/{REPO}/issues/113",
                                      "created_at": datetime.fromtimestamp(merge_approved.time.time(), timezone.utc).isoformat().replace("+00:00", "Z"),
                                      **payload})
                return self.comments[-1]
            if path.startswith("issues/comments/"):
                item = next(c for c in self.comments if c.get("id") == int(path.rsplit("/", 1)[1]))
                if method == "PATCH":
                    if notice_error:
                        raise notice_error
                    self.notice_writes.append((method, path))
                    item.update(payload)
                return deepcopy(item)
            return original_transport(client, path, payload, method=method)

        def proof(*args):
            result = original_proof(*args)
            if after_proof:
                self.assertEqual(result, (HEAD, True))
                after_proof()
            return result

        with patch("merge_approved.GitHub.request", autospec=True, side_effect=transport), \
             patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
             patch("merge_approved.verified_refresh", side_effect=proof), \
             patch("merge_approved.time.sleep"):
            self.refresh_fixture()
            self.pr["head"]["sha"] = self.old
            self.comments[:] = [self.decision(self.old)] if initial_comments is None else initial_comments
            row = dict(self.ready, headRefOid=self.old)
            if before_refresh:
                before_refresh()
            with patch("merge_approved.review_pages", return_value=[row]):
                if through_worker:
                    return run_target(self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE,
                                      publication_output=output, retry_state=retry_state, capability=capability)
                return merge_approved.refresh_candidate(self.api, REPO, "main", "Owner", self.base_tree,
                                                        113, self.old, BASE, recheck_output=output,
                                                        retry_state=retry_state, capability=capability)

    def legacy_notice(self, created):
        return {"id": 501, "created_at": datetime.fromtimestamp(created, timezone.utc).isoformat().replace("+00:00", "Z"),
                "user": {"login": "github-actions[bot]", "type": "Bot", "id": merge_approved.ACTIONS_BOT_ID},
                "issue_url": f"https://api.github.com/repos/{REPO}/issues/113",
                "body": "Actualisation de la contribution. Le robot ne peut pas actualiser ce fork.\n\n"
                        f"<!-- actualisation-fork:{self.old} -->"}

    def test_optional_fork_identity_keeps_all_verification_on_primary_client(self):
        for same_repo in (False, True):
            with self.subTest(same_repo=same_repo), redirect_stdout(StringIO()):
                self.setUp()
                self.api = ProtectedMergeAPI(REPO, "base-test-token", "main", fork_sync_token="fork-test-token")
                if same_repo:
                    self.pr["head"]["repo"]["full_name"] = REPO
                    self.pr["maintainer_can_modify"] = False
                observed = []
                def observe(client, path, method):
                    observed.append((path, method, client.headers["Authorization"]))
                output = self.base_tree / "recheck-output"
                self.assertTrue(self.refresh_with_recheck(output, observe_request=observe))
                updates = [row for row in observed if row[0] == "pulls/113/update-branch"]
                expected = "Bearer base-test-token" if same_repo else "Bearer fork-test-token"
                self.assertEqual(updates, [("pulls/113/update-branch", "PUT", expected)])
                self.assertTrue(all(token == "Bearer base-test-token" for path, _, token in observed
                                    if path != "pulls/113/update-branch"))
                self.assertEqual(output.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")

    def test_optional_credential_never_overrides_missing_contributor_consent(self):
        self.api = ProtectedMergeAPI(REPO, "base-test-token", "main", fork_sync_token="fork-test-token")
        self.pr["maintainer_can_modify"] = False
        observed = []
        with redirect_stdout(StringIO()):
            self.assertFalse(self.refresh_with_recheck(None, observe_request=lambda api, path, method:
                             observed.append((path, api.headers["Authorization"])) ))
        self.assertEqual(self.update_attempts, [])
        self.assertTrue(all(token == "Bearer base-test-token" for _, token in observed))

    @staticmethod
    def permission_error():
        return HTTPError("update-branch", 403, "Forbidden", {},
                         BytesIO(b'{"message":"Resource not accessible by integration"}'))

    def test_same_head_legacy_notice_recovers_without_replacing_pr_or_verdict(self):
        now = 1800000000
        comments = [self.decision(self.old), self.legacy_notice(now - 3600)]
        output = self.base_tree / "recheck-output"
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertTrue(self.refresh_with_recheck(output, initial_comments=deepcopy(comments), retry_state={}))
        self.assertEqual(self.comments, comments)
        self.assertEqual(len(self.update_attempts), 1)
        self.assertEqual(self.notice_writes, [])
        self.assertEqual(output.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")

    def test_worker_resumes_expired_notice_without_changing_verdict(self):
        now = 1800000000
        comments = [self.decision(self.old), self.legacy_notice(now - 3600)]
        output = self.base_tree / "recheck-output"
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertIsNone(self.refresh_with_recheck(output, initial_comments=deepcopy(comments),
                                                       retry_state={}, through_worker=True))
        self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])
        self.assertEqual(self.comments, comments)
        self.assertEqual(self.notice_writes, [])
        self.assertEqual(output.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")

    def test_worker_restores_future_notice_then_skips_repeated_legal_and_api_work(self):
        now = 1800000000
        state = {}
        comments = [self.decision(self.old), self.legacy_notice(now - 60)]
        output = self.base_tree / "recheck-output"
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertIsNone(self.refresh_with_recheck(output, initial_comments=deepcopy(comments),
                                                       retry_state=state, through_worker=True))
        self.assertEqual(state["sync"]["113"]["retry_at"], now - 60 + merge_approved.SYNC_DELAY)
        self.assertEqual(self.update_attempts, [])
        self.assertEqual(self.notice_writes, [])
        self.assertEqual(self.comments, comments)
        self.assertFalse(output.exists())
        with patch("merge_approved.time.time", return_value=now + 1), \
             patch.object(self.api, "request") as request, \
             patch("merge_approved.merge_candidate") as candidate, redirect_stdout(StringIO()):
            for base in (BASE, "9" * 40):
                self.assertIsNone(run_target(self.api, REPO, "main", "Owner", self.base_tree, 113,
                                             self.old, base, retry_state=state))
            request.assert_not_called()
            candidate.assert_not_called()

    def test_worker_capability_repair_can_resume_an_unexpired_permission_notice(self):
        now = 1800000000
        prior = dict(head=self.old, attempts=1, attempted_at=now - 60,
                     retry_at=now - 60 + merge_approved.SYNC_DELAY, reason="permission",
                     consent=True, capability="old-capability")
        notice = self.legacy_notice(now - 60)
        notice["body"] = ("Actualisation de la contribution. Refus de permission.\n\n"
                          "<!-- actualisation-reprise:" + json.dumps(prior) + " -->\n\n"
                          f"<!-- actualisation-fork:{self.old} -->")
        comments = [self.decision(self.old), notice]
        state = {"sync": {"113": deepcopy(prior)}}
        output = self.base_tree / "recheck-output"
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertIsNone(self.refresh_with_recheck(output, initial_comments=deepcopy(comments),
                                                       retry_state=state, capability="repaired-capability",
                                                       through_worker=True))
        self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])
        self.assertEqual(state["sync"]["113"]["capability"], "repaired-capability")
        self.assertEqual(self.comments, comments)
        self.assertEqual(self.notice_writes, [])
        self.assertEqual(output.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")

    def test_worker_expired_notice_does_not_override_missing_consent(self):
        now = 1800000000
        state = {}
        comments = [self.decision(self.old), self.legacy_notice(now - 3600)]
        self.pr["maintainer_can_modify"] = False
        output = self.base_tree / "recheck-output"
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertIsNone(self.refresh_with_recheck(output, initial_comments=deepcopy(comments),
                                                       retry_state=state, capability="repaired-capability",
                                                       through_worker=True))
        self.assertEqual(self.update_attempts, [])
        self.assertEqual(self.comments[0], comments[0])
        self.assertEqual(self.notice_writes, [("PATCH", "issues/comments/501")])
        self.assertEqual(state["sync"]["113"]["reason"], "consent")
        self.assertFalse(output.exists())

    def test_worker_requires_current_pair_and_acceptance_before_resuming_notice(self):
        now = 1800000000
        for changed in ("head", "base", "verdict"):
            with self.subTest(changed=changed), redirect_stdout(StringIO()):
                self.setUp()
                def change():
                    if changed == "head":
                        self.pr["head"]["sha"] = HEAD
                    elif changed == "base":
                        self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                    else:
                        self.comments.append(self.decision(self.old, "corriger"))
                comments = [self.decision(self.old), self.legacy_notice(now - 3600)]
                output = self.base_tree / "recheck-output"
                with patch("merge_approved.time.time", return_value=now):
                    self.assertIsNone(self.refresh_with_recheck(output, initial_comments=comments,
                                                               retry_state={}, through_worker=True,
                                                               before_refresh=change))
                self.assertEqual(self.update_attempts, [])
                self.assertEqual(self.notice_writes, [])
                if changed == "base":
                    # Only return the routing hint. No sync pair, merge or
                    # notice can proceed before the fresh acceptance check.
                    self.assertEqual(output.read_text(), "stale_merge=true\n")
                else:
                    self.assertFalse(output.exists())

    def test_recent_legacy_notice_has_utc_cooldown_even_without_cache(self):
        now = 1800000000
        notice = self.legacy_notice(now - 60)
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertFalse(self.refresh_with_recheck(None, initial_comments=[self.decision(self.old), notice], retry_state={}))
        self.assertEqual(self.update_attempts, [])
        for created in (None, "2026-12-05T00:00:00", "2026-12-05T00:00:00+02:00", "2026-99-05T00:00:00Z"):
            with self.subTest(created=created), redirect_stdout(StringIO()):
                notice["created_at"] = created
                with self.assertRaises(Invalid):
                    self.refresh_with_recheck(None, initial_comments=[self.decision(self.old), notice], retry_state={})
        self.assertEqual(self.update_attempts, [])

    def test_workflow_scope_denial_is_logged_and_deferred_for_fork_and_same_repo(self):
        now = 1800000000
        message = ("refusing to allow an OAuth App to create or update workflow "
                   ".github/workflows/merge-approved.yml without `workflow` scope")
        for same_repo in (False, True):
            with self.subTest(same_repo=same_repo):
                self.setUp()
                self.api = ProtectedMergeAPI(REPO, "base-test-token", "main", fork_sync_token="fork-test-token")
                if same_repo:
                    self.pr["head"]["repo"]["full_name"] = REPO
                state = {}
                output = StringIO()
                error = HTTPError("update-branch", 403, "Forbidden", {},
                                  BytesIO(json.dumps({"message": message}).encode()))
                with patch("merge_approved.time.time", return_value=now), redirect_stdout(output):
                    self.assertFalse(self.refresh_with_recheck(None, update_error=error, retry_state=state))
                self.assertEqual(state["sync"]["113"]["reason"], "permission")
                self.assertEqual(state["sync"]["113"]["retry_at"], now + merge_approved.SYNC_DELAY)
                self.assertEqual(len(self.update_attempts), 1)
                text = output.getvalue()
                self.assertIn("périmètre workflow manquant", text)
                self.assertIn("GH_TOKEN" if same_repo else "FORK_SYNC_TOKEN", text)
                self.assertNotIn("fork-test-token", text)
                self.assertNotIn("base-test-token", text)
                self.assertIn("périmètre", self.comments[-1]["body"])

    def test_same_repo_permission_denial_is_not_converted_into_a_cooldown(self):
        self.pr["head"]["repo"]["full_name"] = REPO
        error = HTTPError("update-branch", 403, "Forbidden", {},
                          BytesIO(b'{"message":"Resource not accessible by integration"}'))
        with self.assertRaises(HTTPError) as caught:
            self.refresh_with_recheck(None, update_error=error, retry_state={})
        self.assertIs(caught.exception, error)
        self.assertEqual(self.notice_writes, [])

    def test_permission_failures_back_off_durably_and_edit_only_one_notice(self):
        now = 1800000000
        state = {}
        comments = [self.decision(self.old)]
        for index, delay in enumerate((1800, 3600, 7200, 14400, 28800, 28800), 1):
            with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
                self.assertFalse(self.refresh_with_recheck(None, update_error=self.permission_error(),
                                 retry_state=state, initial_comments=deepcopy(comments)))
            self.assertEqual(len(self.update_attempts), index)
            self.assertEqual(state["sync"]["113"]["retry_at"], now + delay)
            comments = deepcopy(self.comments)
            # Cache eviction must not remove the most recent failure deadline.
            state = {}
            with patch("merge_approved.time.time", return_value=now + 1), redirect_stdout(StringIO()):
                self.assertFalse(self.refresh_with_recheck(None, update_error=self.permission_error(),
                                 retry_state=state, initial_comments=deepcopy(comments)))
            self.assertEqual(len(self.update_attempts), index)
            now += delay
        self.assertEqual([kind for kind, _ in self.notice_writes], ["POST"] + ["PATCH"] * 5)
        self.assertEqual(len([c for c in self.comments if c["user"]["login"] == "github-actions[bot]"]), 1)
        self.assertTrue(self.comments[-1]["body"].endswith(f"<!-- actualisation-fork:{self.old} -->"))
        self.assertEqual(self.writes, [])

    def test_new_consent_allows_one_retry_without_waiting_for_old_cooldown(self):
        now = 1800000000
        state = {}
        self.pr["maintainer_can_modify"] = False
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertFalse(self.refresh_with_recheck(None, retry_state=state))
        self.assertEqual(self.update_attempts, [])
        self.pr["maintainer_can_modify"] = True
        with patch("merge_approved.time.time", return_value=now + 1), redirect_stdout(StringIO()):
            self.assertTrue(self.refresh_with_recheck(None, retry_state=state, initial_comments=deepcopy(self.comments)))
        self.assertEqual(len(self.update_attempts), 1)
        self.assertEqual([kind for kind, _ in self.notice_writes], ["POST"])

    def test_capability_generation_changes_retry_once_but_default_does_not_reset(self):
        now = 1800000000
        state = {}
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertFalse(self.refresh_with_recheck(None, retry_state=state, update_error=self.permission_error(),
                                                      capability="original-capability"))
        comments = deepcopy(self.comments)
        with patch("merge_approved.time.time", return_value=now + 1), redirect_stdout(StringIO()):
            self.assertFalse(self.refresh_with_recheck(None, retry_state=state, initial_comments=deepcopy(comments)))
            self.assertFalse(self.refresh_with_recheck(None, retry_state=state, initial_comments=deepcopy(comments),
                                                      capability="original-capability"))
            self.assertTrue(self.refresh_with_recheck(None, retry_state=state, initial_comments=deepcopy(comments),
                                                     capability="credential-repaired-1"))
        self.assertEqual(len(self.update_attempts), 2)

    def test_forged_or_corrupt_notice_never_authorizes_an_update(self):
        now = 1800000000
        notice = self.legacy_notice(now - 3600)
        notice["body"] = notice["body"].replace("\n\n", "\n\n<!-- actualisation-reprise:{bad} -->\n\n")
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            with self.assertRaises(Invalid):
                self.refresh_with_recheck(None, retry_state={}, initial_comments=[self.decision(self.old), notice])
        self.assertEqual(self.update_attempts, [])
        # A participant cannot add a fake bot cooldown or substitute a decision.
        notice["user"] = {"login": "contributeur", "type": "User"}
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(StringIO()):
            self.assertTrue(self.refresh_with_recheck(None, retry_state={}, initial_comments=[self.decision(self.old), notice]))
        self.assertEqual(len(self.update_attempts), 1)

    def test_retry_recovery_cannot_bypass_current_verdict_head_or_base(self):
        now = 1800000000
        for changed in ("verdict", "head", "base", "lease"):
            with self.subTest(changed=changed), redirect_stdout(StringIO()):
                self.setUp()
                comments = [self.decision(self.old), self.legacy_notice(now - 3600)]
                def interrupt():
                    if changed == "verdict":
                        self.comments.append(self.decision(self.old, "corriger"))
                    elif changed == "head":
                        self.pr["head"]["sha"] = "9" * 40
                    elif changed == "base":
                        self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                    else:
                        self.routes["issues/111"]["state"] = "closed"
                with patch("merge_approved.time.time", return_value=now):
                    if changed == "lease":
                        with self.assertRaisesRegex(Invalid, "attribution est fermée"):
                            self.refresh_with_recheck(None, initial_comments=comments,
                                retry_state={}, capability="fixed", before_refresh=interrupt)
                    else:
                        self.assertFalse(self.refresh_with_recheck(None, initial_comments=comments,
                                         retry_state={}, capability="fixed", before_refresh=interrupt))
                self.assertEqual(self.update_attempts, [])
                self.assertEqual(self.notice_writes, [])

    def test_failed_notice_persistence_is_not_reported_as_durable(self):
        now = 1800000000
        failure = HTTPError("issues/comments/501", 503, "Unavailable", {}, None)
        output = StringIO()
        with patch("merge_approved.time.time", return_value=now), redirect_stdout(output):
            with self.assertRaises(HTTPError) as caught:
                self.refresh_with_recheck(None, retry_state={}, update_error=self.permission_error(),
                    notice_error=failure, initial_comments=[self.decision(self.old), self.legacy_notice(now - 3600)])
        self.assertIs(caught.exception, failure)
        self.assertNotIn("accès au fork refusé", output.getvalue())
        self.assertEqual(self.notice_writes, [])

    def test_verified_fork_and_same_repo_sync_export_only_exact_gate_target(self):
        for same_repo in (False, True):
            with self.subTest(same_repo=same_repo):
                self.setUp()
                if same_repo:
                    self.pr["head"]["repo"]["full_name"] = REPO
                    self.pr["maintainer_can_modify"] = False
                output = self.base_tree / "recheck-output"
                self.assertTrue(self.refresh_with_recheck(output))
                self.assertEqual(output.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")
                self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])

    def test_unverified_sync_or_permission_denial_never_exports_gate_target(self):
        for change in ("parents", "blob", "base", "pending", "fork-permission"):
            with self.subTest(change=change):
                self.setUp()
                output = self.base_tree / "recheck-output"
                error = None
                def interrupt():
                    if change == "parents":
                        self.commit["parents"][0]["sha"] = "9" * 40
                    elif change == "blob":
                        self.routes[f"compare/{BASE}...{HEAD}?per_page=1"]["files"][0]["sha"] = "9" * 40
                    elif change == "base":
                        self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                    elif change == "pending":
                        self.pr["head"]["sha"] = self.old
                if change == "fork-permission":
                    error = HTTPError("update-branch", 403, "Forbidden", {},
                                      BytesIO(b'{"message":"Resource not accessible by integration"}'))
                self.refresh_with_recheck(output, after_update=interrupt, update_error=error)
                self.assertFalse(output.exists())
                self.assertTrue(all(path == "pulls/113/update-branch" for path, _ in self.writes))

    def test_push_or_main_advance_after_verified_sync_suppresses_stale_recheck(self):
        for change in ("head", "base", "closed", "draft"):
            with self.subTest(change=change):
                self.setUp()
                output = self.base_tree / "recheck-output"
                def interrupt():
                    if change == "head":
                        self.pr["head"]["sha"] = "9" * 40
                    elif change == "base":
                        self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                    elif change == "closed":
                        self.pr["state"] = "closed"
                    else:
                        self.pr["draft"] = True
                self.assertTrue(self.refresh_with_recheck(output, after_proof=interrupt))
                self.assertFalse(output.exists())

    def test_unexplained_fork_403_does_not_create_notice_or_trigger_review(self):
        self.comments[:] = [self.decision(self.old)]
        original = self.transport
        error = HTTPError("pulls/113/update-branch", 403, "Forbidden", {},
                          BytesIO(b'{"message":"Forbidden"}'))

        def transport(client, path, payload=None, *, method=None):
            if path == "pulls/113/update-branch":
                raise error
            return original(client, path, payload, method=method)

        with patch("merge_approved.GitHub.request", autospec=True, side_effect=transport), \
             patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
             patch("subprocess.run") as wake:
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

    def test_legal_inputs_changed_during_protection_reads_never_merge(self):
        # Replay the real validator and authorization snapshot at the last
        # network boundary, after the earlier review/check reads passed.
        for change in ("verdict", "ticket", "assignment", "head", "base", "review"):
            with self.subTest(change=change):
                self.setUp()
                original = self.transport

                def transport(client, path, payload=None, *, method=None):
                    result = original(client, path, payload, method=method)
                    if path == "branches/main/protection":
                        if change == "verdict":
                            self.comments.append(self.decision(HEAD, "corriger"))
                        elif change == "ticket":
                            self.routes["issues/111"]["state"] = "closed"
                        elif change == "assignment":
                            ledger = json.loads(base64.b64decode(
                                self.routes["contents/queue/assignments.json?ref=agent-ledger"]["content"]))
                            ledger["assignments"]["111"]["status"] = "released"
                            self.routes["contents/queue/assignments.json?ref=agent-ledger"] = self.encoded(
                                json.dumps(ledger).encode())
                        elif change == "head":
                            self.pr["head"]["sha"] = "9" * 40
                        elif change == "base":
                            self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                        elif change == "review":
                            self.ready["reviewDecision"] = "CHANGES_REQUESTED"
                    return result

                with patch("merge_approved.GitHub.request", autospec=True, side_effect=transport), \
                     patch("orchestrator_gate.subprocess.check_output", return_value=BASE), \
                     patch("merge_approved.review_pages", side_effect=lambda *args: [deepcopy(self.ready)]):
                    with self.assertRaises(Invalid):
                        merge_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113)
                self.assertEqual(self.writes, [])

    def test_transient_protection_read_rechecks_legal_inputs_before_any_write(self):
        # Reproduce #495's final rules GET failure, including a concurrent
        # change during the wait. Retrying the read grants no authorization.
        for change in (None, "head", "base", "verdict", "gate", "protection"):
            with self.subTest(change=change):
                self.setUp()
                original = self.transport
                reads = 0

                def transport(client, path, payload=None, *, method=None):
                    nonlocal reads
                    if path == "rules/branches/main?per_page=100&page=1":
                        reads += 1
                        if reads == 1:
                            raise HTTPError(path, 502, "Bad Gateway", {}, None)
                    return original(client, path, payload, method=method)

                def during_wait(seconds):
                    self.assertEqual(seconds, 1)
                    if change == "head":
                        self.pr["head"]["sha"] = "9" * 40
                    elif change == "base":
                        self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                    elif change == "verdict":
                        self.comments.append(self.decision(HEAD, "corriger"))
                    elif change == "gate":
                        self.ready["commits"]["nodes"][0]["commit"]["status"]["context"]["state"] = "FAILURE"
                    elif change == "protection":
                        self.routes["branches/main/protection"]["required_status_checks"]["strict"] = False

                with patch.object(self, "transport", side_effect=transport), \
                     patch("merge_approved.time.sleep", side_effect=during_wait) as sleep:
                    if change is None:
                        self.assertEqual(self.merge(), MERGED)
                        self.assertEqual(self.writes, [("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"})])
                    else:
                        with self.assertRaises(RuntimeError if change == "protection" else Invalid):
                            self.merge()
                        self.assertEqual(self.writes, [])
                    sleep.assert_called_once_with(1)
                self.assertEqual(reads, 2)

    def test_double_503_on_verdict_still_requires_fresh_approval_and_revisions(self):
        for change in (None, "verdict", "head", "base"):
            with self.subTest(change=change):
                self.setUp()
                self.api.usage.remaining["core"] = "3607"
                original = self.transport
                reads = 0

                def transport(client, path, payload=None, *, method=None):
                    nonlocal reads
                    if path == "issues/113/comments?per_page=100&page=1":
                        reads += 1
                        if reads <= 2:
                            raise HTTPError(path, 503, "Unavailable", {}, None)
                    return original(client, path, payload, method=method)

                def during_wait(seconds):
                    if seconds == 4:
                        if change == "verdict":
                            self.comments.append(self.decision(HEAD, "corriger"))
                        elif change == "head":
                            self.pr["head"]["sha"] = "9" * 40
                        elif change == "base":
                            self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40

                with patch.object(self, "transport", side_effect=transport), \
                     patch("merge_approved.time.sleep", side_effect=during_wait) as sleep:
                    if change is None:
                        self.assertEqual(self.merge(), MERGED)
                        self.assertEqual(self.writes, [("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"})])
                    else:
                        with self.assertRaises(Invalid):
                            self.merge()
                        self.assertEqual(self.writes, [])
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 4])
                self.assertGreaterEqual(reads, 3)

    def test_corrected_dossier_waits_for_new_verdict_and_never_merges(self):
        from orchestrator_gate import CORRECTED_REVIEW
        self.comments[:] = [self.decision(self.old, "corriger")]
        with self.assertRaisesRegex(Invalid, CORRECTED_REVIEW):
            self.merge()
        self.comments[:] = [self.decision(HEAD, "corriger")]
        with self.assertRaisesRegex(Invalid, "Décision de l’orchestrateur : corriger"):
            self.merge()
        self.assertEqual(self.writes, [])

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


class TransientReadTests(unittest.TestCase):
    def test_second_comments_retry_is_bounded_and_charged_to_the_same_worker(self):
        api = ProtectedMergeAPI(REPO, "unused", "main")
        endpoint = "issues/113/comments?per_page=100&page=2"
        failures = [HTTPError(endpoint, 503, "Unavailable", {"X-RateLimit-Remaining": str(n)}, None)
                    for n in range(3000, 2996, -1)]
        with patch("orchestrator_gate.urlopen", side_effect=failures) as request, \
             patch("merge_approved.time.sleep") as sleep:
            with self.assertRaises(HTTPError) as caught:
                api.request(endpoint, method="GET")
            self.assertIs(caught.exception, failures[2])
            with self.assertRaises(HTTPError) as caught:
                api.request(endpoint)
            self.assertIs(caught.exception, failures[3])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 4])
        self.assertEqual([c.args[0].full_url for c in request.call_args_list], [api.url + endpoint] * 4)
        self.assertEqual(api.usage.calls["core"], 4)

    def test_second_comments_retry_stops_on_backoff_or_insufficient_budget(self):
        endpoint = "issues/113/comments?per_page=100&page=1"
        for code, headers, reserve in ((503, {}, 0), (503, {"x-ratelimit-remaining": "100"}, 0),
                                       (503, {"X-RateLimit-Remaining": "150"}, 150),
                                       (503, {"rEtry-aFter": "30", "X-RateLimit-Remaining": "500"}, 0),
                                       (429, {"X-RateLimit-Remaining": "500"}, 0)):
            with self.subTest(code=code, headers=headers):
                api = ProtectedMergeAPI(REPO, "unused", "main")
                api.reserve = reserve
                first = HTTPError(endpoint, 503, "Unavailable", {}, None)
                second = HTTPError(endpoint, code, "Unavailable", headers, None)
                with patch("merge_approved.GitHub.request", side_effect=[first, second]) as request, \
                     patch("merge_approved.time.sleep") as sleep:
                    with self.assertRaises(HTTPError) as caught:
                        api.request(endpoint)
                self.assertIs(caught.exception, second)
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once_with(1)

    def test_one_retry_is_shared_by_all_reads_in_the_worker(self):
        api = ProtectedMergeAPI(REPO, "unused", "main")
        first = HTTPError("pulls/113", 502, "Bad Gateway", {}, None)
        second = HTTPError("git/ref/heads/main", 503, "Unavailable", {}, None)
        with patch("merge_approved.GitHub.request", side_effect=[first, {"number": 113}, second]) as request, \
             patch("merge_approved.time.sleep") as sleep:
            self.assertEqual(api.request("pulls/113"), {"number": 113})
            with self.assertRaises(HTTPError) as caught:
                api.request("git/ref/heads/main")
            self.assertIs(caught.exception, second)
            self.assertEqual(request.call_count, 3)
            sleep.assert_called_once_with(1)

    def test_denials_provider_waits_and_exhausted_reserve_are_never_retried(self):
        failures = [(code, {}) for code in (401, 403, 404, 409, 422, 429)]
        failures += [(503, {"Retry-After": "30"}), (502, {"X-RateLimit-Remaining": "0"}),
                     (502, {"X-RateLimit-Remaining": "99"})]
        for code, headers in failures:
            with self.subTest(code=code, headers=headers):
                api = ProtectedMergeAPI(REPO, "unused", "main")
                api.reserve = 100
                error = HTTPError("pulls/113", code, "Unavailable", headers, None)
                with patch("merge_approved.GitHub.request", side_effect=error) as request, \
                     patch("merge_approved.time.sleep") as sleep:
                    with self.assertRaises(HTTPError) as caught:
                        api.request("pulls/113")
                    self.assertIs(caught.exception, error)
                    request.assert_called_once()
                    sleep.assert_not_called()

    def test_failed_read_retries_once_then_propagates_second_failure(self):
        api = ProtectedMergeAPI(REPO, "unused", "main")
        failure = HTTPError("pulls/113", 504, "Gateway Timeout", {}, None)
        with patch("merge_approved.GitHub.request", side_effect=failure) as request, \
             patch("merge_approved.time.sleep") as sleep:
            with self.assertRaises(HTTPError):
                api.request("pulls/113")
            self.assertEqual(request.call_count, 2)
            sleep.assert_called_once_with(1)

    def test_ambiguous_merge_or_branch_update_is_never_repeated(self):
        for endpoint, payload in (("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"}),
                                  ("pulls/113/update-branch", {"expected_head_sha": HEAD})):
            with self.subTest(endpoint=endpoint):
                api = ProtectedMergeAPI(REPO, "unused", "main")
                failure = HTTPError(endpoint, 502, "Bad Gateway", {}, None)
                with patch("merge_approved.GitHub.request", side_effect=failure) as request, \
                     patch("merge_approved.require_strict_gate"), patch("merge_approved.time.sleep") as sleep:
                    with self.assertRaises(HTTPError) as caught:
                        api.request(endpoint, payload, method="PUT")
                    self.assertIs(caught.exception, failure)
                    request.assert_called_once()
                    sleep.assert_not_called()

    def test_retry_keeps_failed_attempt_in_actual_rest_usage(self):
        api = ProtectedMergeAPI(REPO, "unused", "main")
        response = Mock()
        response.headers = {"X-RateLimit-Remaining": "3000"}
        response.read.return_value = b'{"number":113}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        error = HTTPError("pulls/113", 502, "Bad Gateway", {"X-RateLimit-Remaining": "3001"}, None)
        with patch("orchestrator_gate.urlopen", side_effect=[error, response]) as transport, \
             patch("merge_approved.time.sleep"):
            self.assertEqual(api.request("pulls/113"), {"number": 113})
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(api.usage.calls["core"], 2)


class CarriedProtectedMergeTests(unittest.TestCase):
    """Use a real fiche, validator, durable history, proof and protected write boundary."""

    encoded = staticmethod(SyncedContributionTests.encoded)
    decision = staticmethod(SyncedContributionTests.decision)

    def setUp(self):
        from orchestrator_gate import admin_tree, changed_tree_paths
        from verdict_proof import REVIEW_INPUTS
        SyncedContributionTests.setUp(self)
        self.source_base = "4" * 40
        self.checkout = self.source_base
        self.pr["user"]["id"] = 50
        self.pr["base"]["repo"].update(id=123, owner={"id": 99})
        self.pr["head"]["repo"].update(id=456, owner={"id": 50})
        self.pr["base"]["sha"] = self.source_base
        self.pr["head"]["sha"] = self.old
        self.routes["git/ref/heads/main"]["object"]["sha"] = self.source_base
        self.routes["issues/111"].update(id=1110, number=111, body="Attribution du lot",
                                          updated_at="2020-01-02T00:00:00Z")
        self.comments[:] = [self.rich_decision(self.old, self.source_base, identifier=1001)]
        self.ready.update(headRefOid=self.old, baseRefOid=self.source_base)
        self.ready["latestOpinionatedReviews"]["pageInfo"] = {"hasNextPage": False, "endCursor": None}
        self.ready["commits"]["nodes"][0]["commit"].update(oid=self.old)
        rollup = self.ready["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
        rollup["contexts"] = {"nodes": [dict(GATE_CONTEXT)], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        # A genuine legal dependency of the candidate: the red-team audit of its own lot.
        self.dependency_path = "contributions/red-team/lot-000036261982.json"
        repository = Path(__file__).resolve().parents[1]
        dependency = self.base_tree / self.dependency_path
        dependency.parent.mkdir(parents=True, exist_ok=True)
        dependency.write_bytes((repository / self.dependency_path).read_bytes())
        leaves = {}
        for path in [p for p in (repository / "corpus").rglob("*") if p.is_file()] + [repository / p for p in REVIEW_INPUTS]:
            leaves[path.relative_to(repository).as_posix()] = self.git_leaf(path.read_bytes())
        leaves[self.dependency_path] = self.git_leaf(dependency.read_bytes())
        self.trees = {self.source_base: deepcopy(leaves), BASE: deepcopy(leaves)}
        self.trees[BASE]["README.md"] = self.git_leaf(b"Unrelated project publication advance.\n")
        self.trees[self.old] = dict(deepcopy(leaves), **{self.path: self.git_leaf((repository / self.path).read_bytes())})
        self.trees[HEAD] = dict(deepcopy(self.trees[BASE]), **{self.path: deepcopy(self.trees[self.old][self.path])})
        self.object_trees = {}
        self.commit_trees = {sha: self.git_tree(tree) for sha, tree in self.trees.items()}
        self.parents = {self.old: [self.source_base], BASE: [self.source_base], HEAD: [self.old, BASE],
                        MERGED: [BASE, HEAD], self.source_base: []}
        self.common = {(self.source_base, self.old): self.source_base, (BASE, self.old): self.source_base,
                       (self.source_base, BASE): self.source_base, (self.old, HEAD): self.old,
                       (BASE, HEAD): BASE}
        self.statuses = {self.old: [], HEAD: []}
        self.runs, self.artifacts = {}, {}
        self.during_protection = None
        self.calls = []
        self.history_base_reads = []
        admin_tree.cache_clear()
        changed_tree_paths.cache_clear()
        self.addCleanup(admin_tree.cache_clear)
        self.addCleanup(changed_tree_paths.cache_clear)

    @staticmethod
    def git_leaf(content):
        sha = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()
        return {"type": "blob", "mode": "100644", "sha": sha, "size": len(content)}

    def git_tree(self, leaves):
        """Build consistent nested Git tree objects as well as complete recursive leaves."""
        groups = {}
        for path, leaf in leaves.items():
            first, _, rest = path.partition("/")
            if rest:
                groups.setdefault(first, {})[rest] = leaf
            else:
                groups[first] = leaf
        entries = []
        for name, value in groups.items():
            leaf = value if "type" in value else {"type": "tree", "mode": "040000", "sha": self.git_tree(value)}
            entries.append(dict(path=name, **leaf))
        entries.sort(key=lambda e: e["path"] + ("/" if e["type"] == "tree" else ""))
        body = b"".join(("40000" if e["type"] == "tree" else e["mode"]).encode() + b" " +
                        e["path"].encode() + b"\0" + bytes.fromhex(e["sha"]) for e in entries)
        sha = hashlib.sha1(b"tree " + str(len(body)).encode() + b"\0" + body).hexdigest()
        self.object_trees[sha] = {"truncated": False, "tree": entries}
        return sha

    @staticmethod
    def rich_decision(head, base, *, identifier=1001, action="accepter"):
        return {"id": identifier, "user": {"login": "Owner", "type": "User"},
                "created_at": "2020-01-02T12:00:00Z", "updated_at": "2020-01-02T12:00:00Z",
                "body": f"/orchestrateur {action} {head} {base}\n{REASON}"}

    def rich_transport(self, client, endpoint, payload=None, *, method=None):
        self.calls.append(endpoint)
        if endpoint == "pulls/113/update-branch":
            self.assertEqual((method, payload), ("PUT", {"expected_head_sha": self.old}))
            self.writes.append((endpoint, payload))
            self.pr["head"]["sha"] = HEAD
            self.ready["headRefOid"] = HEAD
            self.ready["commits"]["nodes"][0]["commit"]["oid"] = HEAD
            return {"message": "Updating pull request branch."}
        if method == "PUT":
            self.writes.append((endpoint, payload))
            return {"merged": True, "sha": MERGED}
        if endpoint.startswith("git/trees/") and endpoint.endswith("?recursive=1"):
            sha = endpoint.split("/")[2].split("?")[0]
            return {"truncated": False, "tree": [dict(path=p, **e) for p, e in self.trees[sha].items()]}
        if endpoint.startswith("git/trees/"):
            return deepcopy(self.object_trees[endpoint.rsplit("/", 1)[1]])
        if endpoint.startswith("git/commits/"):
            sha = endpoint.rsplit("/", 1)[1]
            return {"sha": sha, "tree": {"sha": self.commit_trees.get(sha, "f" * 40)},
                    "parents": [{"sha": p} for p in self.parents[sha]]}
        if endpoint.startswith("compare/"):
            left, right = endpoint.split("/")[1].split("?")[0].split("...")
            common = self.common[left, right]
            return {"merge_base_commit": {"sha": common}, "status": "ahead" if common == left else "diverged",
                    "files": deepcopy(self.routes["pulls/113/files?per_page=2"])}
        if endpoint.startswith("commits/"):
            return deepcopy(self.statuses[endpoint.split("/")[1]])
        if endpoint.startswith("actions/runs/"):
            identifier = int(endpoint.split("/")[2])
            if "/artifacts?" in endpoint:
                rows = self.artifacts[identifier]
                return {"total_count": len(rows), "artifacts": deepcopy(rows)}
            return deepcopy(self.runs[identifier])
        if endpoint == "branches/main/protection" and self.during_protection:
            callback, self.during_protection = self.during_protection, None
            callback()
        return deepcopy(self.routes[endpoint])

    def rich_graphql(self, client, query, variables):
        from verdict_proof import REVIEW_HISTORY
        if query == REVIEW_HISTORY:
            self.assertEqual(variables["base_ref"], "refs/heads/main")
            live_base = self.routes["git/ref/heads/main"]["object"]["sha"]
            # GitHub may retain the opening PR baseRefOid after main advances,
            # including while the live branch reference already identifies BASE.
            self.history_base_reads.append((self.source_base, live_base))
            nodes = [{"__typename": "IssueComment", "id": f"IC_{c['id']}", "fullDatabaseId": str(c["id"]),
                      "author": {"login": c["user"]["login"], "__typename": "User"}, "body": c["body"],
                      "createdAt": c["created_at"], "updatedAt": c["updated_at"], "lastEditedAt": None,
                      "includesCreatedEdit": False, "editor": None, "userContentEdits": {"totalCount": 0}}
                     for c in self.comments]
            row = {"headRefOid": self.pr["head"]["sha"], "baseRefOid": self.source_base, "baseRefName": "main",
                   "timelineItems": {"totalCount": len(nodes) + 2, "filteredCount": len(nodes),
                                     "pageCount": len(nodes), "nodes": nodes,
                                     "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        elif query == merge_approved.READY:
            row = deepcopy(self.ready)
            row["baseRefOid"] = self.source_base
        else:
            self.fail("Unexpected GraphQL query")
        repository = {"pullRequest": row}
        repository["ref"] = {"target": {"oid": self.routes["git/ref/heads/main"]["object"]["sha"]}}
        return {"data": {"repository": repository}}

    def bound_transport(self):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch("merge_approved.GitHub.request", autospec=True, side_effect=self.rich_transport))
        stack.enter_context(patch("merge_approved.GitHub.graphql", autospec=True, side_effect=self.rich_graphql))
        stack.enter_context(patch("orchestrator_gate.subprocess.check_output", side_effect=lambda *a, **k: self.checkout))
        return stack

    def hosted_gate(self, identifier, snapshot, message):
        from orchestrator_gate import CHECK
        from verdict_proof import artifact_name, digest
        head, base = self.pr["head"]["sha"], self.pr["base"]["sha"]
        fingerprint = digest(snapshot["proof"])
        self.runs[identifier] = {"id": identifier, "repository": deepcopy(self.pr["base"]["repo"]),
                                "head_sha": base, "head_branch": "main", "path": ".github/workflows/review.yml",
                                "display_title": f"revue #113 {head} {base}", "status": "completed",
                                "conclusion": "success", "run_attempt": 1}
        self.artifacts[identifier] = [{"id": identifier + 100, "expired": False, "size_in_bytes": 100,
                                     "name": artifact_name(113, head, base, fingerprint), "workflow_run": {
                                         "id": identifier, "head_sha": base, "head_branch": "main",
                                         "repository_id": 123, "head_repository_id": 123}}]
        url = f"https://github.com/{REPO}/actions/runs/{identifier}#base-{base}"
        self.statuses[head].insert(0, {"context": CHECK, "state": "success", "description": message,
                                      "creator": {"type": "Bot", "login": "github-actions[bot]"}, "target_url": url})
        gate = self.ready["commits"]["nodes"][0]["commit"]["status"]["context"]
        gate.update(state="SUCCESS", description=message, targetUrl=url)
        return fingerprint

    def seal_then_sync(self, recheck_output=None):
        from orchestrator_gate import evaluate
        source = {}
        state, message = evaluate(self.api, self.base_tree, self.pr, "Owner", for_merge=False,
                                  authorization_snapshot=source)
        self.assertEqual(state, "success")
        self.assertIn(self.dependency_path, source["proof"]["inputs"])
        original_fingerprint = self.hosted_gate(77, source, message)
        original_comments = deepcopy(self.comments)
        self.checkout = BASE
        self.pr["base"]["sha"] = BASE
        self.routes["git/ref/heads/main"]["object"]["sha"] = BASE
        self.ready["baseRefOid"] = BASE
        # The real worker first proves the old verdict on the advanced base,
        # performs the expected-head update and verifies actual merge parents.
        self.assertIsNone(run_target(self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE,
                                     publication_output=recheck_output))
        self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])
        self.assertEqual(self.pr["head"]["sha"], HEAD)
        if recheck_output is not None:
            self.assertEqual(recheck_output.read_text(), f"synced_pr=113\nsynced_head={HEAD}\nsynced_base={BASE}\n")
        carried = {}
        state, carried_message = evaluate(self.api, self.base_tree, self.pr, "Owner", for_merge=False,
                                          authorization_snapshot=carried)
        self.assertEqual((state, carried_message), ("success", message))
        self.assertEqual(self.hosted_gate(99, carried, carried_message), original_fingerprint)
        self.assertEqual(self.comments, original_comments)
        self.assertEqual(carried["source"], (self.old, self.source_base))
        return original_comments

    def test_original_verdict_survives_base_advance_sync_and_real_protected_merge(self):
        with self.bound_transport(), redirect_stdout(StringIO()):
            original_comments = self.seal_then_sync(self.base_tree / "recheck-output")
            self.assertEqual(merge_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113), MERGED)
        self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old}),
                                       ("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"})])
        self.assertEqual(self.comments, original_comments)
        self.assertIn("branches/main/protection", self.calls)
        self.assertIn("actions/runs/77/artifacts?per_page=100&page=1", self.calls)
        self.assertIn((self.source_base, BASE), self.history_base_reads)

    def test_conditional_transport_saves_sync_budget_without_hiding_live_revocation(self):
        from urllib.parse import urlparse
        from orchestrator_gate import evaluate
        reports = {}
        for conditional, mutation in ((False, None), (True, None), (True, "artifact"), (True, "verdict")):
            with self.subTest(conditional=conditional, mutation=mutation):
                self.setUp()
                events = []
                charged = 0

                def transport(request, timeout):
                    nonlocal charged
                    url, method = urlparse(request.full_url), request.get_method()
                    self.assertEqual(url.netloc, "api.github.com")
                    payload = json.loads(request.data) if request.data else None
                    if url.path == "/graphql":
                        data = self.rich_graphql(None, payload["query"], payload["variables"])
                        endpoint, rest = "graphql", False
                    else:
                        prefix = f"/repos/{REPO}/"
                        self.assertTrue(url.path.startswith(prefix))
                        endpoint = url.path[len(prefix):] + ("?" + url.query if url.query else "")
                        data = self.rich_transport(None, endpoint, payload, method=method)
                        rest = True
                    body = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
                    tag = '"' + hashlib.sha256(body).hexdigest() + '"'
                    headers = {"X-RateLimit-Remaining": str(5000 - charged)}
                    if conditional and rest and method == "GET":
                        headers["ETag"] = tag
                        if request.get_header("If-none-match") == tag:
                            events.append((endpoint, 304))
                            raise HTTPError(request.full_url, 304, "Not Modified", headers, BytesIO())
                    charged += rest
                    headers["X-RateLimit-Remaining"] = str(5000 - charged)
                    events.append((endpoint, 200))
                    response = BytesIO(body)
                    response.headers = headers
                    return response

                with patch("orchestrator_gate.urlopen", side_effect=transport), patch(
                    "orchestrator_gate.subprocess.check_output", side_effect=lambda *a, **k: self.checkout
                ), redirect_stdout(StringIO()):
                    source = {}
                    state, message = evaluate(self.api, self.base_tree, self.pr, "Owner", for_merge=False,
                                              authorization_snapshot=source)
                    self.assertEqual(state, "success")
                    self.hosted_gate(77, source, message)
                    self.checkout = BASE
                    self.routes["git/ref/heads/main"]["object"]["sha"] = BASE
                    # REST metadata deliberately retains the opening base. Normalizing
                    # live_pr's returned copy must never corrupt an ETag representation.
                    self.api = ProtectedMergeAPI(REPO, "fixture-base", "main", fork_sync_token="fixture-fork")
                    events.clear()
                    charged = 0
                    run_target(self.api, REPO, "main", "Owner", self.base_tree, 113, self.old, BASE,
                               publication_output=self.base_tree / "recheck-output")
                    self.assertEqual(self.writes, [("pulls/113/update-branch", {"expected_head_sha": self.old})])
                    if mutation is None:
                        reports[conditional] = (self.api.usage.calls["core"], charged,
                                                self.api.usage.calls["not_modified"])
                        continue
                    carried = {}
                    # evaluate expects the current normalized PR, as every real caller does.
                    current = merge_approved.live_pr(self.api, 113, "main")
                    state, message = evaluate(self.api, self.base_tree, current, "Owner", for_merge=False,
                                              authorization_snapshot=carried)
                    self.assertEqual(state, "success")
                    self.pr["base"]["sha"] = BASE
                    self.hosted_gate(99, carried, message)
                    self.api = ProtectedMergeAPI(REPO, "fixture-base", "main")
                    self.writes.clear()
                    if mutation == "artifact":
                        self.during_protection = lambda: self.artifacts[77].clear()
                    else:
                        def withdraw():
                            self.comments[0]["body"] = self.comments[0]["body"].replace(
                                "/orchestrateur accepter", "/orchestrateur corriger")
                            self.comments[0]["updated_at"] = "2020-01-02T13:00:00Z"
                        self.during_protection = withdraw
                    with self.assertRaises(Invalid):
                        merge_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113)
                    self.assertEqual(self.writes, [])
                    self.assertGreater(self.api.usage.calls["not_modified"], 0)
        self.assertEqual(reports[False][0], reports[True][0])  # Every live check still reaches the server.
        self.assertEqual(reports[False][1], reports[False][0])
        self.assertEqual(reports[True][1] + reports[True][2], reports[True][0])
        self.assertLess(reports[True][1], reports[False][1] // 2)

    def finishing_duplicate_gate(self):
        # Reproduce #576: a completed signal gate is replaced by the exact
        # post-sync dispatch while that duplicate run's final job still runs.
        self.runs[100] = dict(deepcopy(self.runs[99]), id=100, event="workflow_dispatch",
                              head_repository=deepcopy(self.pr["base"]["repo"]),
                              status="in_progress", conclusion=None)
        self.artifacts[100] = deepcopy(self.artifacts[99])
        self.artifacts[100][0].update(id=200)
        self.artifacts[100][0]["workflow_run"]["id"] = 100
        status = dict(self.statuses[HEAD][0],
                      target_url=f"https://github.com/{REPO}/actions/runs/100#base-{BASE}")
        self.statuses[HEAD].insert(0, status)
        self.ready["commits"]["nodes"][0]["commit"]["status"]["context"]["targetUrl"] = status["target_url"]

    def test_finishing_duplicate_gate_restarts_all_admission_before_one_merge(self):
        for stage in ("admission", "protected_write_boundary"):
            with self.subTest(stage=stage):
                self.setUp()
                with self.bound_transport(), redirect_stdout(StringIO()):
                    original_comments = self.seal_then_sync()
                    self.writes.clear()
                    self.calls.clear()
                    if stage == "admission":
                        self.finishing_duplicate_gate()
                    else:
                        self.during_protection = self.finishing_duplicate_gate
                    # The semantic retry must not reset either transport retry or quota accounting.
                    self.api._read_retry_used = True
                    usage = self.api.usage
                    def finish(seconds):
                        self.assertEqual(self.writes, [])
                        # Replay #1365. The replacement run is still in progress
                        # at eight seconds and completes before the next check.
                        if seconds >= 10:
                            self.runs[100].update(status="completed", conclusion="success")
                    with patch("merge_approved.time.sleep", side_effect=finish) as sleep, \
                         patch("merge_approved.merge_candidate", wraps=merge_candidate) as candidate:
                        self.assertEqual(run_target(self.api, REPO, "main", "Owner", self.base_tree,
                                                    113, HEAD, BASE), 113)
                    sleep.assert_called_once_with(25)
                    self.assertEqual(candidate.call_count, 2)
                    self.assertTrue(all(call.args[0] is self.api and call.kwargs["expected"] == (HEAD, BASE)
                                        for call in candidate.call_args_list))
                    self.assertIs(self.api.usage, usage)
                    self.assertTrue(self.api._read_retry_used)
                self.assertEqual(self.writes, [("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"})])
                self.assertEqual(self.comments, original_comments)
                self.assertGreaterEqual(self.calls.count("actions/runs/77/artifacts?per_page=100&page=1"), 2)
                self.assertIn("branches/main/protection", self.calls)

    def test_finishing_gate_wait_cannot_hide_changes_to_live_authority_or_protection(self):
        for change in ("head", "base", "verdict", "assignment", "issue", "gate", "run", "protection"):
            with self.subTest(change=change):
                self.setUp()
                with self.bound_transport(), redirect_stdout(StringIO()):
                    self.seal_then_sync()
                    self.writes.clear()
                    self.finishing_duplicate_gate()
                    def interrupt(seconds):
                        self.assertEqual(seconds, 25)
                        self.runs[100].update(status="completed", conclusion="success")
                        if change == "head":
                            self.pr["head"]["sha"] = "9" * 40
                        elif change == "base":
                            self.routes["git/ref/heads/main"]["object"]["sha"] = "9" * 40
                        elif change == "verdict":
                            self.comments.append(self.rich_decision(HEAD, BASE, identifier=1002, action="corriger"))
                        elif change == "assignment":
                            self.update_assignment(status="released")
                        elif change == "issue":
                            self.routes["issues/111"]["state"] = "closed"
                        elif change == "gate":
                            self.ready["commits"]["nodes"][0]["commit"]["status"]["context"]["state"] = "PENDING"
                        elif change == "run":
                            self.runs[100]["path"] = ".github/workflows/pages.yml"
                        else:
                            self.routes["branches/main/protection"]["required_status_checks"]["strict"] = False
                    with patch("merge_approved.time.sleep", side_effect=interrupt) as sleep:
                        if change == "protection":
                            with self.assertRaisesRegex(RuntimeError, "contrôle obligatoire strict"):
                                run_target(self.api, REPO, "main", "Owner", self.base_tree, 113, HEAD, BASE)
                        else:
                            self.assertIsNone(run_target(self.api, REPO, "main", "Owner", self.base_tree,
                                                         113, HEAD, BASE))
                    sleep.assert_called_once_with(25)
                self.assertEqual(self.writes, [])

    def test_gate_completion_retry_never_repeats_an_ambiguous_merge_write(self):
        with self.bound_transport(), redirect_stdout(StringIO()):
            self.seal_then_sync()
            self.writes.clear()
            self.finishing_duplicate_gate()
            original_transport = self.rich_transport
            attempted = []
            error = HTTPError("pulls/113/merge", 502, "Bad Gateway", {}, BytesIO(b"upstream failed"))
            def transport(client, endpoint, payload=None, *, method=None):
                if endpoint == "pulls/113/merge" and method == "PUT":
                    attempted.append((endpoint, payload))
                    raise error
                return original_transport(client, endpoint, payload, method=method)
            def finish(seconds):
                self.assertEqual(seconds, 25)
                self.runs[100].update(status="completed", conclusion="success")
            with patch("merge_approved.GitHub.request", new=transport), \
                 patch("merge_approved.time.sleep", side_effect=finish) as sleep, \
                 patch("merge_approved.merge_candidate", wraps=merge_candidate) as candidate:
                with self.assertRaises(HTTPError) as caught:
                    run_target(self.api, REPO, "main", "Owner", self.base_tree, 113, HEAD, BASE)
                self.assertIs(caught.exception, error)
            sleep.assert_called_once_with(25)
            self.assertEqual(candidate.call_count, 2)
        self.assertEqual(attempted, [("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"})])
        self.assertEqual(self.writes, [])

    def update_assignment(self, **changes):
        endpoint = "contents/queue/assignments.json?ref=agent-ledger"
        ledger = json.loads(base64.b64decode(self.routes[endpoint]["content"]))
        ledger["assignments"]["111"].update(changes)
        self.routes[endpoint] = self.encoded(json.dumps(ledger).encode())

    def test_assignment_cache_refresh_during_protection_preserves_carried_authorization(self):
        # Dispatch can finish inspecting the synced head between the worker's
        # proof reads and its final protected write. Neither cache is authority.
        for key, value in (("checked_head", HEAD), ("next_status_check", "2020-01-02T18:00:00Z")):
            with self.subTest(cache=key):
                self.setUp()
                self.update_assignment(checked_head=self.old, next_status_check="2020-01-02T12:00:00Z",
                                       file_matches=True)
                with self.bound_transport(), redirect_stdout(StringIO()):
                    original_comments = self.seal_then_sync()
                    self.writes.clear()
                    self.during_protection = lambda: self.update_assignment(**{key: value})
                    self.assertEqual(merge_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113), MERGED)
                self.assertEqual(self.writes, [("pulls/113/merge", {"sha": HEAD, "merge_method": "merge"})])
                self.assertEqual(self.comments, original_comments)
                self.assertIn("branches/main/protection", self.calls)

    def test_carried_authority_or_dependency_change_during_protection_prevents_merge_write(self):
        changes = {"owner": "other", "unit": "lot-other", "basis": "changed", "status": "released",
                   "expires_at": "2020-01-04T00:00:00Z", "file_matches": False,
                   "unknown_future_authority": "changed", "checked_head": "not-a-sha",
                   "next_status_check": "not-a-date"}
        for change in (*changes, "issue", "withdraw", "revoke", "dependency"):
            with self.subTest(change=change):
                self.setUp()
                self.update_assignment(checked_head=self.old, file_matches=True)
                with self.bound_transport(), redirect_stdout(StringIO()):
                    self.seal_then_sync()
                    self.writes.clear()
                    def interrupt():
                        if change in changes:
                            self.update_assignment(**{change: changes[change]})
                        elif change == "issue":
                            self.routes["issues/111"]["state"] = "closed"
                        elif change == "withdraw":
                            self.comments.clear()
                        elif change == "revoke":
                            self.comments.append(self.rich_decision(HEAD, BASE, identifier=1002, action="corriger"))
                        else:
                            newer = "9" * 40
                            self.trees[newer] = deepcopy(self.trees[BASE])
                            self.trees[newer][self.dependency_path] = self.git_leaf(b"Changed accepted legal dependency.")
                            self.routes["git/ref/heads/main"]["object"]["sha"] = newer
                    self.during_protection = interrupt
                    with self.assertRaises(Invalid):
                        merge_candidate(self.api, REPO, "main", "Owner", self.base_tree, 113)
                self.assertIn("branches/main/protection", self.calls)
                self.assertEqual(self.writes, [])


class MergeQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cursor = root / "cursor.json"
        self.sync = root / "sync.json"
        self.output = root / "out"
        self.api = Mock()
        self.api.reserve = 0
        self.api._reserve_stop = None
        self.api.quota_preflight = Mock()

    def node(self, number=8, head=HEAD, gate=None):
        body = {
            "number": number, "isDraft": False, "headRefOid": head, "changedFiles": 1,
            "files": {"nodes": [{"path": "contributions/simplify/lot-a.json"}]},
            "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [{
                "author": {"login": "Alex"},
                "body": f"/orchestrateur accepter {head} {BASE}\n{REASON}",
            }]},
        }
        if gate is not None:
            body["commits"] = {"nodes": [{"commit": {"oid": head, "status": {"context": gate}}}]}
        return body

    def page(self, nodes, *, more=False):
        edges = [{"cursor": f"c{node['number']}", "node": node} for node in nodes]
        return {"data": {"repository": {
            "defaultBranchRef": {"target": {"oid": BASE}},
            "pullRequests": {
                "pageInfo": {"hasNextPage": more, "endCursor": edges[-1]["cursor"] if edges else None},
                "edges": edges}}}}

    def execute(self, event_name="workflow_dispatch"):
        return run_queue(self.api, REPO, "main", "Alex", Path("."), self.cursor, self.sync,
                         event_name=event_name, output=self.output)

    def test_schedule_does_not_duplicate_a_live_chain_or_spend_quota(self):
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0,
            "last_mutation_at": int(time.time()), "scan_runs": 0, "pending": None, "skips": {}}))
        result = self.execute("schedule")
        self.assertFalse(result["continue"])
        self.api.quota_preflight.assert_not_called()
        self.api.graphql.assert_not_called()

    def test_pause_and_one_sync_dispatch_a_single_exact_gate(self):
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": int(time.time()) + 600, "dry_runs": 0,
            "last_mutation_at": 0, "scan_runs": 0, "pending": None, "skips": {}}))
        self.assertFalse(self.execute()["continue"])
        self.api.graphql.assert_not_called()
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0,
            "last_mutation_at": 0, "scan_runs": 0, "pending": None, "skips": {}}))
        self.api.graphql.return_value = self.page([self.node(8), self.node(9, head="5" * 40)])
        current = {"state": "open", "draft": False, "changed_files": 1, "number": 8,
                   "base": {"ref": "main", "sha": BASE}, "head": {"sha": HEAD, "ref": "simplify/lot-a"}}
        synced = dict(current, head={"sha": "4" * 40, "ref": "simplify/lot-a"})
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        calls = []

        def request(endpoint, payload=None, **kwargs):
            calls.append(endpoint)
            if endpoint.startswith("git/commits/"):
                return {"parents": [{"sha": HEAD}, {"sha": BASE}]}
            return {}

        self.api.request.side_effect = request
        with patch("merge_approved.live_pr", side_effect=[current, synced]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")) as evaluate, \
                patch("merge_approved.run_target", return_value=None), \
                patch("merge_approved.base_tip", return_value=BASE):
            result = self.execute()
        self.assertEqual(result["gate"], (8, "4" * 40, BASE))
        self.assertTrue(result["continue"])
        self.assertEqual(evaluate.call_count, 1)
        self.assertFalse(any("review-sweep" in call for call in calls))
        text = self.output.read_text()
        self.assertIn("gate_pr=8\n", text)
        self.assertNotIn("merged_pr=", text)

    def test_an_active_exact_gate_is_not_dispatched_again(self):
        pending = {"pr": 8, "head": HEAD, "base": BASE, "attempts": 1}
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0,
            "last_mutation_at": 0, "scan_runs": 0, "pending": pending, "skips": {}}))
        current = {"state": "open", "draft": False, "changed_files": 1, "number": 8,
                   "base": {"ref": "main", "sha": BASE}, "head": {"sha": HEAD, "ref": "simplify/lot-a"}}
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]

        def request(endpoint, payload=None, **kwargs):
            if endpoint.startswith("commits/"):
                return []
            if endpoint.startswith("actions/workflows/review.yml/runs"):
                return {"workflow_runs": [{
                    "display_title": f"revue #8 {HEAD} {BASE}", "head_sha": BASE, "head_branch": "main",
                    "path": ".github/workflows/review.yml", "status": "in_progress", "conclusion": None}]}
            return {}

        self.api.request.side_effect = request
        with patch("merge_approved.live_pr", return_value=current), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")), \
                patch("merge_approved.run_target", return_value=None):
            result = self.execute()
        self.assertIsNone(result.get("gate"))
        self.assertTrue(result["continue"])
        self.api.graphql.assert_not_called()

    def pending_pair(self, attempts, dispatched_at=0):
        pending = {"pr": 8, "head": HEAD, "base": BASE, "attempts": attempts}
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0,
            "last_mutation_at": dispatched_at, "scan_runs": 0, "pending": pending, "skips": {}}))
        return pending

    def test_terminal_or_missing_gate_yields_the_next_passage_without_retrying_a_write(self):
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        now = 1_800_000_000
        for activity, attempts, cooldown in (("failed", 2, 3600), ("success", 1, 300), ("none", 1, 300)):
            with self.subTest(activity=activity), patch("merge_approved.time.time", return_value=now), \
                    patch("merge_approved.live_pr", side_effect=[self.open_pr(8), self.open_pr(8), self.open_pr(9)]), \
                    patch("merge_approved.all_comments", return_value=comments), \
                    patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")), \
                    patch("merge_approved.run_target", side_effect=[None, 9]) as target, \
                    patch("merge_approved.gate_green", return_value=False), \
                    patch("merge_approved.gate_activity", return_value=activity):
                self.pending_pair(attempts, now - 90)
                self.api.graphql.return_value = self.page([self.node(8), self.node(9)])
                result = self.execute()
                self.assertTrue(result["continue"])
                self.assertIsNone(result.get("gate"))
                self.assertIsNone(result.get("merged"))
                self.assertEqual([call.args[5] for call in target.call_args_list], [8])
                state = json.loads(self.cursor.read_text())
                self.assertIsNone(state["pending"])
                self.assertEqual(state["skips"]["8"], {"head": HEAD, "until": now + cooldown})
                self.assertEqual(merge_approved.page_kind(self.node(8), "Alex", state["skips"], now + cooldown),
                                 "candidate")
                self.assertEqual(merge_approved.page_kind(self.node(8, "4" * 40), "Alex", state["skips"], now),
                                 "candidate")
                self.assertEqual(self.execute()["merged"], (9, HEAD, BASE))
                self.assertEqual([call.args[5] for call in target.call_args_list], [8, 9])

    def test_missing_just_dispatched_gate_gets_one_bounded_grace_period(self):
        now = 1_800_000_000
        pending = self.pending_pair(1, now)
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        with patch("merge_approved.time.time", return_value=now + 89) as clock, \
                patch("merge_approved.live_pr", return_value=self.open_pr(8)), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")), \
                patch("merge_approved.run_target", return_value=None), \
                patch("merge_approved.gate_green", return_value=False), \
                patch("merge_approved.gate_activity", return_value="none"):
            result = self.execute()
            self.assertTrue(result["continue"])
            self.assertIsNone(result.get("gate"))
            state = json.loads(self.cursor.read_text())
            self.assertEqual(state["pending"], pending)
            self.assertEqual(state["last_mutation_at"], now)
            clock.return_value = now + 90
            self.assertTrue(self.execute()["continue"])
            self.assertIsNone(json.loads(self.cursor.read_text())["pending"])
        self.api.graphql.assert_not_called()

    def test_hidden_pending_pr_yields_without_a_write_or_dropping_other_work(self):
        self.pending_pair(1)
        self.api.graphql.return_value = self.page([self.node(9)])
        hidden = HTTPError(f"https://api.github.com/repos/{REPO}/pulls/8", 404, "Not Found", {}, None)
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        with patch("merge_approved.live_pr", side_effect=[hidden, self.open_pr(9)]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")), \
                patch("merge_approved.run_target", return_value=9) as target:
            self.assertEqual(self.execute()["merged"], (9, HEAD, BASE))
        self.assertEqual([call.args[5] for call in target.call_args_list], [9])
        state = json.loads(self.cursor.read_text())
        self.assertIsNone(state["pending"])
        self.assertNotIn("8", state["skips"])

    def test_ambiguous_merge_response_does_not_permit_a_second_write(self):
        self.pending_pair(1)
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        self.api.graphql.return_value = self.page([self.node(9)])
        error = HTTPError(f"https://api.github.com/repos/{REPO}/pulls/8/merge", 502, "Bad Gateway", {}, None)
        with patch("merge_approved.live_pr", return_value=self.open_pr(8)), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")), \
                patch("merge_approved.run_target", side_effect=error) as target:
            result = self.execute()
        target.assert_called_once()
        self.assertTrue(result["continue"])
        self.assertIsNone(result.get("merged"))
        self.assertIsNone(result.get("gate"))
        self.api.graphql.assert_not_called()
        self.assertIsNone(json.loads(self.cursor.read_text())["pending"])

    def test_hidden_pr_cannot_mask_shared_quota_backoff(self):
        pending = self.pending_pair(1)
        error = HTTPError(f"https://api.github.com/repos/{REPO}/pulls/8", 404, "Not Found", {}, None)
        self.api._reserve_stop = merge_approved.GitHubRateLimit("Réserve GitHub atteinte.")
        with patch("merge_approved.live_pr", side_effect=error):
            self.assertFalse(self.execute()["continue"])
        state = json.loads(self.cursor.read_text())
        self.assertEqual(state["pending"], pending)
        self.assertEqual(state["resume_at"], self.api._reserve_stop.retry_at)
        self.api.graphql.assert_not_called()

    def test_unrelated_or_throttled_reads_are_not_treated_as_hidden_prs(self):
        for endpoint, code, headers in (("git/ref/heads/main", 404, {}), ("pulls/9", 404, {}),
                                        ("pulls/8", 403, {}), ("pulls/8", 503, {}),
                                        ("pulls/8", 404, {"Retry-After": "30"}),
                                        ("pulls/8", 404, {"X-RateLimit-Remaining": "0"})):
            error = HTTPError(f"https://api.github.com/repos/{REPO}/{endpoint}", code, "Unavailable", headers, None)
            pending = self.pending_pair(1)
            with self.subTest(endpoint=endpoint, code=code, headers=headers), \
                    patch("merge_approved.live_pr", side_effect=error), self.assertRaises(HTTPError):
                self.execute()
            self.assertEqual(json.loads(self.cursor.read_text())["pending"], pending)
        self.api.graphql.assert_not_called()

    def test_workflow_keeps_one_serialized_gate_and_does_not_loop(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/merge-approved.yml").read_text()
        self.assertIn("group: fusion-des-contributions\n", workflow)
        self.assertIn("cancel-in-progress: false\n", workflow)
        passage = workflow.split("  passage:\n", 1)[1].split("  reveil:\n", 1)[0]
        reveil = workflow.split("  reveil:\n", 1)[1].split("  publier-passage:\n", 1)[0]
        merge = workflow.split("  merge:\n", 1)[1].split("  recheck:\n", 1)[0]
        self.assertIn("inputs.mode == 'queue'", passage)
        self.assertIn("github.event_name == 'schedule'", passage)
        self.assertIn("inputs.mode != 'queue'", merge)
        self.assertIn("inputs.pr != ''", merge)
        self.assertEqual(reveil.count("workflows/review.yml/dispatches"), 1)
        self.assertEqual(reveil.count("workflows/merge-approved.yml/dispatches"), 1)
        self.assertNotIn("review-sweep", reveil)
        self.assertNotIn("while ", reveil)
        self.assertNotIn("for ", reveil)
        post_sync = workflow.split("  recheck:\n", 1)[1].split("  publish:\n", 1)[0]
        self.assertNotIn("workflows/review.yml/dispatches", post_sync)

    def open_pr(self, number, head=HEAD):
        return {"state": "open", "draft": False, "changed_files": 1, "number": number,
                "base": {"ref": "main", "sha": BASE}, "head": {"sha": head, "ref": "simplify/lot-a"}}

    def test_passage_skips_pending_semantic_reviews_and_reaches_the_favorable_one(self):
        from orchestrator_gate import FIRST_REVIEW
        pending = {"state": "PENDING", "description": FIRST_REVIEW,
                   "creator": {"login": "github-actions", "__typename": "Bot"}}
        favorable = {"state": "SUCCESS",
                     "description": "Dossier conforme. Équivalence ou constat vérifié par l’orchestrateur.",
                     "creator": {"login": "github-actions", "__typename": "Bot"}}
        nodes = [self.node(number, gate=pending) for number in (1090, 1369, 1457)]
        nodes.append(self.node(1417, gate=favorable))
        self.api.graphql.return_value = self.page(nodes)
        current, synced = self.open_pr(1417), self.open_pr(1417, "4" * 40)
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]

        def request(endpoint, payload=None, **kwargs):
            if endpoint.startswith("git/commits/"):
                return {"parents": [{"sha": HEAD}, {"sha": BASE}]}
            return {}

        self.api.request.side_effect = request
        with patch("merge_approved.live_pr", side_effect=[current, synced]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")) as evaluate, \
                patch("merge_approved.run_target", return_value=None), \
                patch("merge_approved.base_tip", return_value=BASE):
            result = self.execute()
        self.assertEqual(result["gate"], (1417, "4" * 40, BASE))
        self.assertTrue(result["continue"])
        self.assertEqual(evaluate.call_count, 1)
        state = json.loads(self.cursor.read_text())
        self.assertEqual(set(state["skips"]), {"1090", "1369", "1457"})
        self.assertEqual(state["dry_runs"], 0)
        self.assertEqual(state["resume_at"], 0)

    def test_nontransferable_evaluations_do_not_pause_before_an_actionable_pr(self):
        nodes = [self.node(number) for number in (1090, 1369, 1457, 1417)]
        self.api.graphql.return_value = self.page(nodes)
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        seen = []

        def evaluate(api, root, pr, reviewer, for_merge=False):
            seen.append(pr["number"])
            if pr["number"] == 1417:
                return ("success", "Dossier conforme.")
            return ("pending", "pending")

        def request(endpoint, payload=None, **kwargs):
            if endpoint.startswith("git/commits/"):
                return {"parents": [{"sha": HEAD}, {"sha": BASE}]}
            return {}

        self.api.request.side_effect = request
        with patch("merge_approved.live_pr", side_effect=[
                    self.open_pr(1090), self.open_pr(1369), self.open_pr(1457),
                    self.open_pr(1417), self.open_pr(1417, "4" * 40)]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", side_effect=evaluate), \
                patch("merge_approved.run_target", return_value=None) as target, \
                patch("merge_approved.base_tip", return_value=BASE):
            result = self.execute()
        self.assertEqual(seen, [1090, 1369, 1457, 1417])
        self.assertEqual(target.call_count, 1)
        self.assertEqual(result["gate"], (1417, "4" * 40, BASE))
        self.assertTrue(result["continue"])
        state = json.loads(self.cursor.read_text())
        self.assertEqual(state["dry_runs"], 0)
        self.assertEqual(state["resume_at"], 0)
        self.assertEqual(set(state["skips"]), {"1090", "1369", "1457"})

    def test_favorable_status_still_requires_evaluate_before_any_gate(self):
        favorable = {"state": "SUCCESS", "description": "Dossier conforme. Équivalence vérifiée.",
                     "creator": {"login": "github-actions", "__typename": "Bot"}}
        self.api.graphql.return_value = self.page([self.node(1090, gate=favorable), self.node(1417)])
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]

        def evaluate(api, root, pr, reviewer, for_merge=False):
            if pr["number"] == 1090:
                return ("pending", "pending")
            return ("success", "Dossier conforme.")

        def request(endpoint, payload=None, **kwargs):
            if endpoint.startswith("git/commits/"):
                return {"parents": [{"sha": HEAD}, {"sha": BASE}]}
            return {}

        self.api.request.side_effect = request
        with patch("merge_approved.live_pr", side_effect=[
                    self.open_pr(1090), self.open_pr(1417), self.open_pr(1417, "4" * 40)]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", side_effect=evaluate) as evaluated, \
                patch("merge_approved.run_target", return_value=None) as target, \
                patch("merge_approved.base_tip", return_value=BASE):
            result = self.execute()
        self.assertEqual(evaluated.call_args_list[0].args[2]["number"], 1090)
        self.assertEqual(target.call_count, 1)
        self.assertEqual(result["gate"], (1417, "4" * 40, BASE))
        self.assertNotIn("1090", json.loads(self.cursor.read_text())["pending"] or {})

    def test_a_full_lap_of_nontransferable_prs_pauses_once_without_stopping_at_three(self):
        numbers = (1090, 1369, 1457, 1500, 1600)
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        self.api.graphql.return_value = self.page([self.node(number) for number in numbers])
        with patch("merge_approved.live_pr", side_effect=[self.open_pr(number) for number in numbers]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("pending", "pending")) as evaluate:
            result = self.execute()
        state = json.loads(self.cursor.read_text())
        self.assertEqual(evaluate.call_count, 5)
        self.assertEqual(set(state["skips"]), {str(number) for number in numbers})
        self.assertEqual(state["dry_runs"], 0)
        self.assertFalse(result["continue"])
        self.assertGreater(state["resume_at"], int(time.time()))

    def test_settle_budget_chains_while_later_pages_remain(self):
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]
        self.api.graphql.return_value = self.page([self.node(number) for number in range(20, 30)], more=True)
        with patch("merge_approved.live_pr", side_effect=[self.open_pr(20 + index) for index in range(8)]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("pending", "pending")) as evaluate:
            result = self.execute()
        state = json.loads(self.cursor.read_text())
        self.assertEqual(evaluate.call_count, merge_approved.QUEUE_SETTLE_LIMIT)
        self.assertTrue(result["continue"])
        self.assertEqual(state["resume_at"], 0)
        self.assertEqual(state["dry_runs"], 0)
        self.assertLessEqual(self.api.graphql.call_count, merge_approved.QUEUE_PAGE_LIMIT)

    def test_sync_refusal_does_not_camp_ahead_of_the_next_pr(self):
        self.api.graphql.return_value = self.page([self.node(1090), self.node(1417)])
        comments = [{"id": 1, "user": {"login": "Alex"}, "created_at": "t", "updated_at": "t",
                     "body": f"/orchestrateur accepter {HEAD} {BASE}\n{REASON}"}]

        def target(*args, **kwargs):
            number = args[5]
            if number != 1090:
                return None
            now = int(time.time())
            kwargs["retry_state"]["sync"][str(number)] = {
                "head": args[6], "attempts": 1, "attempted_at": now, "retry_at": now + 1800,
                "reason": "permission", "consent": True, "capability": ""}
            return None

        def request(endpoint, payload=None, **kwargs):
            if endpoint.startswith("git/commits/"):
                return {"parents": [{"sha": HEAD}, {"sha": BASE}]}
            return {}

        self.api.request.side_effect = request
        with patch("merge_approved.live_pr", side_effect=[
                    self.open_pr(1090), self.open_pr(1417), self.open_pr(1417, "4" * 40)]), \
                patch("merge_approved.all_comments", return_value=comments), \
                patch("merge_approved.evaluate", return_value=("success", "Dossier conforme.")), \
                patch("merge_approved.run_target", side_effect=target), \
                patch("merge_approved.base_tip", return_value=BASE):
            result = self.execute()
        self.assertEqual(result["gate"], (1417, "4" * 40, BASE))
        self.assertTrue(result["continue"])
        self.assertIn("1090", json.loads(self.cursor.read_text())["skips"])

    def _pending_gate(self, created_at, description=None):
        from orchestrator_gate import CORRECTED_REVIEW
        return {"state": "PENDING", "description": description or CORRECTED_REVIEW, "createdAt": created_at,
                "creator": {"login": "github-actions", "__typename": "Bot"}}

    def _stamp(self, node, created_at, updated_at=None, body=None):
        comment = node["comments"]["nodes"][0]
        comment["createdAt"] = created_at
        comment["updatedAt"] = updated_at or created_at
        if body is not None:
            comment["body"] = body
        return node

    def test_stale_pending_does_not_hide_a_newer_acceptance_on_the_same_head(self):
        # PR #2432: pending « nouvelle tête » from 2026-12-11, accepter on that head the next day.
        # The acceptance names an older base; the exact gate must use the current tip.
        older_base = "9" * 40
        node = self._stamp(
            self.node(2432, gate=self._pending_gate("2026-12-11T07:06:16Z")),
            "2026-12-12T18:52:19Z",
            body=f"/orchestrateur accepter {HEAD} {older_base}\n{REASON}")
        self.api.graphql.return_value = self.page([node])
        calls = []

        def request(endpoint, payload=None, **kwargs):
            calls.append(endpoint)
            if endpoint.startswith("actions/workflows/review.yml/runs"):
                return {"workflow_runs": []}
            raise AssertionError(endpoint)

        self.api.request.side_effect = request
        with patch("merge_approved.evaluate", side_effect=AssertionError("evaluate")), \
                patch("merge_approved.all_comments", side_effect=AssertionError("comments")), \
                patch("merge_approved.live_pr", side_effect=AssertionError("live_pr")), \
                patch("merge_approved.base_tip", side_effect=AssertionError("base_tip")):
            result = self.execute()
        self.assertEqual(result["gate"], (2432, HEAD, BASE))
        self.assertTrue(result["continue"])
        self.assertEqual(calls, ["actions/workflows/review.yml/runs?per_page=30"])
        self.assertEqual(self.api.graphql.call_count, 1)
        state = json.loads(self.cursor.read_text())
        self.assertNotIn("2432", state["skips"])
        self.assertEqual(state["pending"], {"pr": 2432, "head": HEAD, "base": BASE, "attempts": 1, "reverify": True})

    def test_a_pending_status_newer_than_the_acceptance_stays_set_aside(self):
        node = self._stamp(self.node(2432, gate=self._pending_gate("2026-12-12T19:00:00Z")),
                           "2026-12-12T18:52:19Z")
        self.api.graphql.return_value = self.page([node])
        with patch("merge_approved.evaluate", side_effect=AssertionError("evaluate")), \
                patch("merge_approved.exact_reverify", side_effect=AssertionError("reverify")):
            result = self.execute()
        self.assertIsNone(result.get("gate"))
        self.assertIn("2432", json.loads(self.cursor.read_text())["skips"])
        self.api.request.assert_not_called()

    def test_an_acceptance_for_another_head_does_not_wake_a_pending_review(self):
        node = self._stamp(
            self.node(2432, gate=self._pending_gate("2026-12-11T07:06:16Z")),
            "2026-12-12T18:52:19Z",
            body=f"/orchestrateur accepter {'9' * 40} {BASE}\n{REASON}")
        self.api.graphql.return_value = self.page([node])
        with patch("merge_approved.evaluate", side_effect=AssertionError("evaluate")):
            result = self.execute()
        self.assertIsNone(result.get("gate"))
        self.assertIn("2432", json.loads(self.cursor.read_text())["skips"])

    def test_missing_status_date_does_not_dispatch_a_gate(self):
        gate = self._pending_gate("2026-12-11T07:06:16Z")
        del gate["createdAt"]
        node = self._stamp(self.node(2432, gate=gate), "2026-12-12T18:52:19Z")
        self.api.graphql.return_value = self.page([node])
        with patch("merge_approved.evaluate", side_effect=AssertionError("evaluate")):
            result = self.execute()
        self.assertIsNone(result.get("gate"))
        self.assertIn("2432", json.loads(self.cursor.read_text())["skips"])
        self.api.request.assert_not_called()

    def test_an_in_progress_exact_gate_is_not_dispatched_again(self):
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0, "last_mutation_at": 0,
            "scan_runs": 0, "pending": {"pr": 2432, "head": HEAD, "base": BASE, "attempts": 1, "reverify": True},
            "skips": {}}))

        def request(endpoint, payload=None, **kwargs):
            self.assertTrue(endpoint.startswith("actions/workflows/review.yml/runs"))
            return {"workflow_runs": [{
                "display_title": f"revue #2432 {HEAD} {BASE}", "head_sha": BASE, "head_branch": "main",
                "path": ".github/workflows/review.yml", "status": "in_progress", "conclusion": None}]}

        self.api.request.side_effect = request
        with patch("merge_approved.evaluate", side_effect=AssertionError("evaluate")):
            result = self.execute()
        self.assertIsNone(result.get("gate"))
        self.assertTrue(result["continue"])
        self.api.graphql.assert_not_called()
        pending = json.loads(self.cursor.read_text())["pending"]
        self.assertEqual(pending["attempts"], 1)
        self.assertTrue(pending["reverify"])

    def test_two_failed_exact_gates_set_the_pr_aside_without_a_legal_reread(self):
        self.cursor.write_text(json.dumps({
            "version": 1, "cursor": None, "resume_at": 0, "dry_runs": 0, "last_mutation_at": 0,
            "scan_runs": 0, "pending": {"pr": 2432, "head": HEAD, "base": BASE, "attempts": 2, "reverify": True},
            "skips": {}}))

        def request(endpoint, payload=None, **kwargs):
            return {"workflow_runs": [{
                "display_title": f"revue #2432 {HEAD} {BASE}", "head_sha": BASE, "head_branch": "main",
                "path": ".github/workflows/review.yml", "status": "completed", "conclusion": "timed_out"}]}

        self.api.request.side_effect = request
        self.api.graphql.return_value = self.page([])
        with patch("merge_approved.evaluate", side_effect=AssertionError("evaluate")):
            result = self.execute()
        self.assertIsNone(result.get("gate"))
        state = json.loads(self.cursor.read_text())
        self.assertIsNone(state["pending"])
        self.assertEqual(state["skips"]["2432"]["head"], HEAD)
        self.assertFalse(result["continue"])
        self.assertEqual(self.api.graphql.call_count, 1)

    def test_issue_clock_wakes_the_merge_queue_without_reading_the_ticket(self):
        clock = (Path(__file__).resolve().parents[1] / ".github/workflows/dispatch.yml").read_text().split(
            "  heartbeat:")[1].split("  reconcile:")[0]
        for guard in ("github.event.action == 'edited'", "github.event.issue.id == 6804947235",
                      "github.event.repository.id == 1483092486", "github.event.sender.id == 26338480"):
            self.assertIn(guard, clock)
        self.assertIn("-f mode=heartbeat", clock)
        self.assertIn('inputs[mode]=queue', clock)
        self.assertIn('display_title=="File de fusion"', clock)
        self.assertNotIn("github.event.issue.body", clock)
        self.assertNotIn("inputs[pr]", clock)
        self.assertNotIn("inputs[head]", clock)
        self.assertNotIn("inputs[base]", clock)
        self.assertNotIn("checkout@", clock)
