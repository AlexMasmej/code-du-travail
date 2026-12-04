import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from scripts import dispatch

START = datetime(2026, 9, 1, 10, tzinfo=timezone.utc)


def issue(number, target="next", owner=None):
    return {"number": number, "title": "[agent] " + target, "user": {"login": owner or f"agent{number}"}}


def pull(number, **overrides):
    return dict({"number": number, "body": "Closes #1", "base": {"ref": "main"}, "head": {"sha": "a" * 40}, "user": {"login": "agent1"},
                 "created_at": dispatch.utc_string(START + timedelta(hours=1)), "updated_at": dispatch.utc_string(START + timedelta(hours=1)), "state": "open"}, **overrides)


def apply(ledger, issues, pulls=(), tasks=(("simplify", "unit", "initial"),), now=START, files_ok=True):
    dispatch.reconcile(ledger, issues, pulls, tasks, now, "main", lambda pr, record: files_ok, lambda pr, now: False)
    return ledger["assignments"]


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.ledger = {"version": 1, "assignments": {}}

    def test_one_hundred_agents_no_duplicate_claims_and_replay(self):
        requests = [issue(i, owner="shared" if i % 2 else None) for i in range(1, 101)]
        tasks = [(mission, str(n), "initial") for n in range(50) for mission in dispatch.MISSIONS]
        rows = apply(self.ledger, list(reversed(requests)), tasks=tasks)
        self.assertEqual(len({(r["mission"], r["unit"]) for r in rows.values()}), 100)
        before = copy.deepcopy(self.ledger)
        apply(self.ledger, requests + [issue(101)], tasks=tasks, now=START + timedelta(hours=1))
        self.assertEqual(self.ledger, before)
        self.assertEqual(rows["1"]["owner"], "shared")

    def test_expired_claim_reassigned_once(self):
        apply(self.ledger, [issue(1)])
        rows = apply(self.ledger, [issue(1), issue(2)], now=START + timedelta(hours=49))
        self.assertEqual([rows[str(i)]["status"] for i in (1, 2)], ["released", "active"])

    def test_submitted_before_expiry_can_be_reviewed_after_48_hours(self):
        apply(self.ledger, [issue(1)])
        rows = apply(self.ledger, [issue(1), issue(2)], [pull(4)], now=START + timedelta(days=3))
        self.assertEqual(rows["1"]["status"], "review")
        self.assertNotIn("2", rows)
        rows = apply(self.ledger, [issue(2)], [pull(4, state="closed", merged_at="y")], now=START + timedelta(days=4))
        self.assertEqual(rows["1"]["status"], "done")
        self.assertNotIn("2", rows)

    def test_no_hijack_by_another_owner_or_base_or_ambiguous_reference(self):
        apply(self.ledger, [issue(1)])
        invalid = [pull(11, user={"login": "else"}), pull(12, base={"ref": "other"}),
                   pull(13, body="Closes #1\nCloses #2"), pull(14, body="prose Closes #1"),
                   pull(15, created_at=dispatch.utc_string(START + timedelta(days=3)))]
        rows = apply(self.ledger, [issue(1)], invalid, now=START + timedelta(hours=4))
        self.assertEqual(rows["1"]["status"], "active")

    def test_closed_or_mutated_pr_releases_and_only_exact_merged_file_earns_credit(self):
        apply(self.ledger, [issue(1)], [])
        apply(self.ledger, [issue(1)], [pull(8)])
        rows = apply(self.ledger, [issue(1), issue(2)], [pull(8, body="")])
        self.assertEqual(rows["1"]["status"], "released")
        self.assertEqual(rows["2"]["status"], "active")
        bad = pull(9, user={"login": "agent2"}, body="Closes #2", state="closed", merged_at="y")
        rows = apply(self.ledger, [issue(2)], [bad], files_ok=False)
        self.assertEqual(rows["2"]["status"], "released")

    def test_long_running_review_recovers_a_missed_closure_without_replaying_old_prs(self):
        api = dispatch.GitHub("test/test", "unused")
        old = pull(4, state="closed")
        record = {"status": "review", "pr": 4, "assigned_at": dispatch.utc_string(START)}
        with patch.object(api, "pages", side_effect=[[], [old]]) as listing, patch.object(api, "call", return_value=old) as get:
            result = list(api.relevant_pulls({"1": record}, START + timedelta(days=30)))
        self.assertEqual(result, [old])
        self.assertEqual(listing.call_count, 2)
        get.assert_called_once_with("pulls/4")

    def test_unrelated_pr_cannot_hold_slot_in_review(self):
        apply(self.ledger, [issue(1)])
        rows = apply(self.ledger, [issue(1), issue(2)], [pull(8)], files_ok=False)
        self.assertEqual(rows["1"]["status"], "active")
        rows = apply(self.ledger, [issue(1), issue(2)], [pull(8)], files_ok=False, now=START + timedelta(days=3))
        self.assertEqual(rows["1"]["status"], "released")
        self.assertEqual(rows["2"]["status"], "active")

    def test_reclaim_requires_old_failed_verdict_and_an_inactive_pr(self):
        api = dispatch.GitHub("test/test", "unused")
        pr = pull(7, updated_at=dispatch.utc_string(START))
        t = START + timedelta(days=4)
        entry = {"context": "orchestrateur/revue", "state": "failure", "updated_at": dispatch.utc_string(START),
                 "creator": {"login": "github-actions[bot]"}}
        with patch.object(api, "call", return_value={"statuses": [entry]}):
            self.assertTrue(api.failed_review_expired(pr, t))
            entry["state"] = "pending"
            self.assertFalse(api.failed_review_expired(pr, t))
            entry["state"] = "failure"
            pr["updated_at"] = dispatch.utc_string(t)
            self.assertFalse(api.failed_review_expired(pr, t))

    def test_red_team_review_released_if_the_reviewed_draft_changes(self):
        initial = [("red-team", "unit", "draft-a")]
        apply(self.ledger, [issue(1)], tasks=initial)
        apply(self.ledger, [issue(1)], [pull(2)], tasks=initial)
        rows = apply(self.ledger, [issue(1), issue(3)], [pull(2)], tasks=[("red-team", "unit", "draft-b")])
        self.assertEqual(rows["1"]["status"], "released")
        self.assertEqual(rows["3"]["basis"], "draft-b")

    def test_crash_after_notifications_does_not_duplicate_a_lease_or_a_comment(self):
        # The receipt is committed only after delivery; recovery finds the signed prior comment.
        class SimulatedAPI(dispatch.GitHub):
            def __init__(self):
                self.ledger = {"version": 1, "assignments": {}}
                self.comments = []
                self.writes = 0

            def ensure_branch(self, branch):
                self.assert_main = branch

            def load(self):
                return copy.deepcopy(self.ledger), str(self.writes) if self.writes else None

            def save(self, ledger, sha, message):
                self.ledger = copy.deepcopy(ledger)
                self.writes += 1
                return str(self.writes)

            def pages(self, path):
                if path.startswith("issues?"):
                    return [issue(1)]
                if path == "issues/1/comments":
                    return self.comments
                if path.startswith("pulls?"):
                    return []
                raise AssertionError(path)

            def call(self, path, method="GET", data=None):
                if path == "issues/1/comments" and method == "POST":
                    self.comments.append({"body": data["body"], "user": {"login": "github-actions[bot]"}})
                    raise ConnectionError("lost receipt")
                raise AssertionError((method, path))

        api = SimulatedAPI()
        with tempfile.TemporaryDirectory() as folder, patch("builtins.print"):
            root = Path(folder)
            (root / "corpus").mkdir()
            (root / "corpus/units.json").write_text('[{"id":"unit"}]')
            with self.assertRaises(ConnectionError):
                dispatch.run_once(api, "main", root)
            self.assertEqual(len(api.ledger["assignments"]), 1)
            self.assertNotIn("notified", api.ledger["assignments"]["1"])
            dispatch.run_once(api, "main", root)
            self.assertEqual(len(api.comments), 1)
            self.assertEqual(api.ledger["assignments"]["1"]["notified"], "active")

    def test_partial_repairs_requeue_only_outstanding_findings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            units = [{"id": "lot"}]
            draft = root / "contributions/simplify/lot.json"
            audit = root / "contributions/red-team/lot.json"
            draft.parent.mkdir(parents=True)
            audit.parent.mkdir(parents=True)
            first = {"target": "draft", "disposition": "constat", "facts": "A"}
            second = {"target": "draft", "disposition": "constat", "facts": "B"}
            audit.write_text(json.dumps({"findings": [first, {"target": "source", "disposition": "constat"}, second]}))
            draft.write_text(json.dumps({"sections": [{"text": "texte"}]}))
            old = ("simplify", "lot", "findings-" + dispatch.digest([first, second]))
            self.assertIn(old, dispatch.unit_tasks(units, root))
            apply(self.ledger, [issue(1)], tasks=[old])
            draft.write_text(json.dumps({"sections": [{"text": "texte"}], "addresses": [1]}))
            fresh = dispatch.unit_tasks(units, root)
            expected = ("simplify", "lot", "findings-" + dispatch.digest([second]))
            self.assertIn(expected, fresh)
            self.assertNotIn(old, fresh)
            rows = apply(self.ledger, [issue(1), issue(2, "simplify")], tasks=fresh)
            self.assertEqual(rows["1"]["status"], "released")
            self.assertEqual(rows["2"]["basis"], expected[2])
            draft.write_text(json.dumps({"sections": [{"text": "texte"}], "addresses": [1, 3]}))
            self.assertFalse(any(t[2].startswith("findings-") for t in dispatch.unit_tasks(units, root)))

    def test_political_decisions_do_not_open_simplification_tasks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = [{"id": "lot"}, {"id": "autre"}]
            draft = root / "contributions/simplify/lot.json"
            audit = root / "contributions/red-team/lot.json"
            draft.parent.mkdir(parents=True)
            audit.parent.mkdir(parents=True)
            self.assertEqual(len(dispatch.unit_tasks(units, root)), 4)
            audit.write_text(json.dumps({"findings": [{"target": "draft", "disposition": "arbitrage-requis"}]}))
            draft.write_text(json.dumps({"sections": [{"text": "a"}]}))
            tasks = [t for t in dispatch.unit_tasks(units, root) if t[1] == "lot"]
            self.assertEqual([t[0] for t in tasks], ["red-team"])
            audit.write_text(json.dumps({"findings": [{"target": "draft", "disposition": "constat"}]}))
            self.assertEqual([t[0] for t in dispatch.unit_tasks(units, root) if t[1] == "lot"], ["simplify", "red-team"])
            draft.write_text(json.dumps({"sections": [{"text": "b"}]}))
            self.assertNotEqual(tasks[0][2], dispatch.unit_tasks(units, root)[1][2])
            (draft.parent / "autre.json").write_text(json.dumps({"sections": [{"text": "c"}]}))
            tasks = dispatch.unit_tasks(units, root)
            self.assertTrue(any(t[2].startswith("shorten-") for t in tasks))
            rows = apply(self.ledger, [issue(i, "simplify") for i in range(1, 4)], tasks=tasks)
            self.assertEqual(len(rows), 2)
            self.assertEqual(len({r["unit"] for r in rows.values()}), 2)


if __name__ == "__main__":
    unittest.main()
