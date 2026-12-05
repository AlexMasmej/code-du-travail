"""Regression tests for short-lived overlap between a PR signal and a recovery sweep."""

import sys
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from orchestrator_gate import GitHubRateLimit
from review_sweep import MARKER, NATIVE_REQUEST, candidates, direct_gate_pending, run_event, sweep


REPO = {"id": 1, "full_name": "owner/project"}
FORK = {"id": 2, "full_name": "contributor/project"}
HEAD, BASE = "a" * 40, "b" * 40
NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)
DISPATCH = "actions/workflows/review.yml/dispatches"


def stamp(seconds):
    return (NOW + timedelta(seconds=seconds)).isoformat()


def fixture(number=9, *, source=FORK):
    pr = {"number": number, "isDraft": False, "state": "OPEN", "title": "Simplifier",
          "baseRefName": "main", "headRefOid": HEAD, "baseRefOid": BASE, "updatedAt": stamp(-45),
          "author": {"login": "contributor"}, "headRepository": {"nameWithOwner": source["full_name"]},
          "changedFiles": 1, "files": {"pageInfo": {"hasNextPage": False},
              "nodes": [{"path": "contributions/simplify/lot.json", "changeType": "ADDED"}]},
          "commits": {"nodes": [{"commit": {"oid": HEAD, "status": None}}]},
          "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [
              {"body": NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD, base=BASE),
               "createdAt": stamp(-45), "updatedAt": stamp(-45),
               "author": {"login": "github-actions", "__typename": "Bot"}}]}}
    signal = {"id": 100 + number, "path": ".github/workflows/pr-signal.yml", "name": "Signal de contribution",
              "event": "pull_request", "head_sha": HEAD, "head_branch": "lot",
              "repository": REPO, "head_repository": source, "status": "in_progress", "conclusion": None,
              "created_at": stamp(-40), "updated_at": stamp(-35), "run_attempt": 1,
              "pull_requests": [{"number": number, "base": {"ref": "main", "sha": BASE, "repo": {"id": REPO["id"]}},
                                 "head": {"ref": "lot", "sha": HEAD, "repo": {"id": source["id"]}}}]}
    title = f"revue #{number}"
    gate = {"id": 200 + number, "path": ".github/workflows/review.yml", "display_title": title,
            "name": title, "event": "workflow_run", "head_sha": BASE, "head_branch": "main",
            "repository": REPO, "head_repository": REPO, "status": "in_progress", "conclusion": None,
            "created_at": stamp(-25), "updated_at": stamp(-10), "run_attempt": 1}
    return pr, signal, gate


class DirectGateAdmissionTests(unittest.TestCase):
    def pending(self, runs, *, pr=None, decided_at=None, now=NOW):
        return direct_gate_pending(runs, REPO["full_name"], "main", pr or fixture()[0], BASE, decided_at, now)

    def test_active_signal_delivery_gap_and_active_gate_each_defer_recovery(self):
        for source in (REPO, FORK):
            with self.subTest(source=source):
                pr, signal, gate = fixture(source=source)
                for state in ("queued", "in_progress"):
                    self.assertTrue(self.pending([dict(signal, status=state)], pr=pr))
                completed = dict(signal, status="completed", conclusion="success", updated_at=stamp(-30))
                self.assertTrue(self.pending([dict(completed, updated_at=stamp(-2))], pr=pr))
                self.assertFalse(self.pending([completed], pr=pr))  # no gate delivered
                for state in ("queued", "in_progress"):
                    self.assertTrue(self.pending([dict(gate, status=state), completed], pr=pr))
                self.assertFalse(self.pending([gate], pr=pr))  # generic run title has no PR head

    def test_requires_trusted_signal_and_explicit_link_to_exact_pair(self):
        _, signal, _ = fixture()
        for changes in (dict(path=".github/workflows/other.yml"), dict(event="push"), dict(repository=FORK),
                        dict(head_repository=REPO), dict(repository=dict(REPO, id=None)),
                        dict(head_repository=dict(FORK, id=None)), dict(head_sha="c" * 40),
                        dict(pull_requests=[]), dict(pull_requests=None), dict(pull_requests=signal["pull_requests"] * 2),
                        dict(created_at=None),
                        dict(created_at="unexpected"), dict(created_at=stamp(1)),
                        dict(status="waiting"), dict(status="completed", conclusion="cancelled")):
            with self.subTest(changes=changes):
                self.assertFalse(self.pending([dict(signal, **changes)]))
        for side, field, value in (("head", "sha", "c" * 40), ("base", "sha", "c" * 40), ("head", "ref", "other"),
                                   ("base", "ref", "other"), ("base", "repo", {"id": FORK["id"]}),
                                   ("head", "repo", {"id": REPO["id"]})):
            row = deepcopy(signal)
            row["pull_requests"][0][side][field] = value
            with self.subTest(side=side, field=field):
                self.assertFalse(self.pending([row]))
        self.assertFalse(self.pending([fixture(10)[1]]))  # different PR, same commits
        self.assertFalse(self.pending([signal], pr=dict(fixture()[0], headRepository=None)))

    def test_after_delivery_gap_only_current_active_direct_gate_can_defer(self):
        _, signal, gate = fixture()
        completed = dict(signal, status="completed", conclusion="success", updated_at=stamp(-30))
        for changes in (dict(path=signal["path"]), dict(event="workflow_dispatch"),
                        dict(event="issue_comment"), dict(repository=FORK), dict(head_repository=FORK),
                        dict(head_sha=HEAD), dict(head_branch="other"), dict(display_title="revue #99"),
                        dict(display_title="revue #signal"), dict(created_at=stamp(-60)),
                        dict(status="completed", conclusion="success"), dict(status="completed", conclusion="failure"),
                        dict(status="completed", conclusion="cancelled")):
            with self.subTest(changes=changes):
                self.assertFalse(self.pending([dict(gate, **changes), completed]))

    def test_decision_at_or_after_signal_and_overdue_runs_are_immediately_repairable(self):
        _, signal, gate = fixture()
        completed = dict(signal, status="completed", conclusion="success", updated_at=stamp(-30))
        for runs in ([signal], [gate, completed]):
            with self.subTest(runs=len(runs)):
                self.assertTrue(self.pending(runs, decided_at=NOW - timedelta(seconds=41)))
                for seconds in (40, 1):
                    self.assertFalse(self.pending(runs, decided_at=NOW - timedelta(seconds=seconds)))
                self.assertFalse(self.pending(runs, now=NOW + timedelta(seconds=81)))

    def test_newer_completed_or_failed_run_ends_deferral_even_with_old_active_peers(self):
        _, signal, gate = fixture()
        failed = dict(signal, id=123, created_at=stamp(-2), updated_at=stamp(-1), status="completed", conclusion="failure")
        self.assertFalse(self.pending([signal, failed]))
        completed = dict(signal, status="completed", conclusion="success", updated_at=stamp(-30))
        latest = dict(gate, id=321, created_at=stamp(-4), updated_at=stamp(-1), status="completed", conclusion="cancelled")
        self.assertFalse(self.pending([completed, gate, latest]))


class SweepAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.runs = [], []
        self.reads, self.writes, self.state = [], [], {}
        self.api = Mock()
        self.api.request.side_effect = self.request
        self.clock = self.enterContext(patch("review_sweep.datetime", wraps=datetime))
        self.clock.now.return_value = NOW
        self.enterContext(patch("review_sweep.time.sleep"))

    def add(self, number):
        pr, signal, _ = fixture(number)
        self.rows.append(pr)
        self.runs.append(signal)
        return pr

    def request(self, endpoint, payload=None):
        if payload is not None:
            self.writes.append((endpoint, payload))
            return
        self.reads.append(endpoint)
        if endpoint.startswith("actions/runs?"):
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if endpoint.startswith("pulls/"):
            return {"state": "open", "draft": False, "title": "Simplifier",
                    "head": {"sha": HEAD}, "base": {"sha": BASE, "ref": "main"}}
        if endpoint.startswith("issues/") and "/comments?" in endpoint:
            return []
        if endpoint == "git/ref/heads/main":
            return {"object": {"sha": BASE}}
        self.fail(endpoint)

    def inspect(self, **kwargs):
        return sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                     state=self.state, base=BASE, **kwargs)

    def test_single_probe_replaces_multiple_repairs_and_sets_no_dispatch_lease(self):
        self.add(9)
        self.add(10)
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [])
        self.assertFalse(self.state.get("dispatches"))
        self.assertEqual(len(self.reads), 1)
        self.assertTrue(self.reads[0].startswith("actions/runs?"))
        # Lost/cancelled signal: next pass re-reads runs and dispatches an ordinary pinned gate.
        self.runs[0].update(status="completed", conclusion="cancelled")
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {"pr": "9", "head": HEAD, "base": BASE}})])

    def test_independent_reminder_runs_despite_signal_overlap(self):
        self.add(9)["comments"]["nodes"].clear()
        self.assertEqual(self.inspect(), [])
        self.assertEqual([p for p, _ in self.writes], ["issues/9/comments"])
        self.assertTrue(self.writes[0][1]["body"].startswith(NATIVE_REQUEST + "\n"))
        self.assertFalse(self.state.get("dispatches"))

    def test_deferred_row_remains_a_priority_when_direct_gate_disappears(self):
        row = self.add(9)
        def query(_, variables):
            # No help from the fair cursor. The next priority slice must recover the row.
            priority = variables["order"]["field"] == "UPDATED_AT"
            edges = [{"cursor": "9", "node": row}] if priority else []
            return {"data": {"repository": {"pullRequests": {
                "edges": edges, "pageInfo": {"hasNextPage": False}}}}}
        self.api.graphql.side_effect = query
        def inspect():
            self.rows = candidates(self.api, REPO["full_name"], "main", self.state, BASE)
            self.assertEqual(self.inspect(), [])
        inspect()
        self.assertFalse(self.writes)
        self.assertNotIn("9", self.state["recent"])
        self.runs.clear()
        inspect()
        self.assertEqual([p for p, _ in self.writes], [DISPATCH])

    def test_old_row_does_not_probe_and_recovers_even_if_run_remains_active(self):
        self.add(9)
        self.clock.now.return_value = NOW + timedelta(seconds=180)
        self.assertEqual(self.inspect(), [])
        self.assertFalse(any(p.startswith("actions/runs?") for p in self.reads))
        self.assertEqual([p for p, _ in self.writes], [DISPATCH])

    def test_new_verdict_bypasses_active_signal_on_same_commits(self):
        row = self.add(9)
        self.assertEqual(self.inspect(), [])
        row["comments"]["nodes"].append({"createdAt": stamp(-1), "updatedAt": stamp(-1),
            "author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur corriger {HEAD} {BASE}\nL’exception décisive a été omise dans le nouveau texte."})
        self.assertEqual(self.inspect(), [])
        self.assertEqual([p for p, _ in self.writes], [DISPATCH])

    def test_quota_from_admission_probe_stops_sweep_without_writes(self):
        self.add(9)
        self.api.request.side_effect = GitHubRateLimit("quota")
        with self.assertRaises(GitHubRateLimit):
            self.inspect()
        self.assertFalse(self.state.get("dispatches"))
        self.api.request.assert_called_once()
        self.assertTrue(self.api.request.call_args.args[0].startswith("actions/runs?"))

    def test_missing_probe_response_falls_back_to_normal_repair(self):
        self.add(9)
        def request(endpoint, payload=None):
            if endpoint.startswith("actions/runs?"):
                return {"workflow_runs": None}
            return self.request(endpoint, payload)
        self.api.request.side_effect = request
        self.assertEqual(self.inspect(), [])
        self.assertEqual([p for p, _ in self.writes], [DISPATCH])

    def test_pinned_post_sync_recheck_proceeds_without_an_admission_probe(self):
        row = self.add(9)
        def query(_, variables):
            data = {"pullRequest": row} if "number" in variables else {
                "pullRequests": {"edges": [], "pageInfo": {"hasNextPage": False}}}
            return {"data": {"repository": data}}
        self.api.graphql.side_effect = query
        event = {"inputs": {"mode": "recheck", "pr": "9", "head": HEAD, "base": BASE}}
        with TemporaryDirectory() as folder:
            self.assertEqual(run_event(self.api, REPO["full_name"], "main", "owner", Path(folder) / "checkpoint",
                                       [], "workflow_dispatch", event), [])
        self.assertFalse(any(p.startswith("actions/runs?") for p in self.reads))
        self.assertEqual([p for p, _ in self.writes], [DISPATCH])
