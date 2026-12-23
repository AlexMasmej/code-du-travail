import copy
import io
import urllib.error
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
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


class ShorteningStartTests(unittest.TestCase):
    def setUp(self):
        self.unit = "lot-000035653297"
        self.ticket = dict(issue(11609, "simplify", "agent"), state="open",
                           url="https://api.github.com/repos/AlexMasmej/code-du-travail/issues/11609")
        self.draft = dict(mission="simplify", unit=self.unit, sections=[{"text": "Droit constant"}])
        self.ledger = dict(version=1, assignments={}, updated_at=dispatch.utc_string(START))
        self.ledger["open_contributions"] = dict(schema=1, complete=True, entries=[], observed_at=dispatch.utc_string(START))
        tasks = [("simplify", self.unit, "shorten-" + dispatch.digest(self.draft["sections"]))]
        self.grant = apply(self.ledger, [self.ticket], tasks=tasks)["11609"]

    def check(self, **overrides):
        args = dict(ledger=self.ledger, login="Agent", ticket=self.ticket, unit=self.unit,
                    draft=self.draft, now=START + timedelta(minutes=1))
        return dispatch.check_shortening_start(**{**args, **overrides})

    def test_only_the_issued_lot_may_start(self):
        self.assertEqual(self.check(), self.grant["basis"])
        for args in (dict(login="another"), dict(unit="lot-000028699416"),
                     dict(ticket=dict(self.ticket, number=11610)), dict(ticket=dict(self.ticket, state="closed")),
                     dict(ticket=dict(self.ticket, user={"login": "another"})),
                     dict(ticket=dict(self.ticket, pull_request={})), dict(draft=dict(self.draft, sections=[]))):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.check(**args)
        # A fresh vacancy is still not authority to start. An old free-list snapshot is even less so.
        self.ledger["assignments"].clear()
        with self.assertRaises(ValueError):
            self.check()

    def test_expired_review_wrong_round_and_conflicting_grants(self):
        for changes in (dict(status="review"), dict(status="released"), dict(status="done"), dict(pr=17),
                        dict(basis="initial"), dict(mission="red-team"), dict(owner="someone"),
                        dict(expires_at="2026-09-01T10:01:00Z"), dict(assigned_at="2026-09-01T10:02:00Z")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(ledger=dict(self.ledger, assignments={"11609": dict(self.grant, **changes)}))
        self.ledger["assignments"]["2"] = dict(self.grant, status="review")
        with self.assertRaises(ValueError):
            self.check()
        self.ledger["assignments"]["2"]["unit"] = "lot-000028699416"
        self.assertEqual(self.check(), self.grant["basis"])

    def test_live_inventory_including_unassigned_prs(self):
        index = self.ledger["open_contributions"]
        stale = dispatch.utc_string(START - timedelta(minutes=45))
        future = dispatch.utc_string(START + timedelta(minutes=3))
        for changes in (dict(complete=False), dict(observed_at=stale), dict(observed_at=future),
                        dict(entries=[{}]), dict(schema=2)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(ledger=dict(self.ledger, open_contributions=dict(index, **changes)))
        with self.assertRaises(ValueError):
            self.check(ledger=dict(self.ledger, updated_at=stale))
        index["entries"].append(dict(pr=101, head="a"*40, owner="someone", mission="red-team", unit=self.unit))
        self.assertEqual(self.check(), self.grant["basis"])
        index["entries"][0]["mission"] = "simplify"
        with self.assertRaises(ValueError):
            self.check()

    @patch("scripts.dispatch.run")
    def test_unknown_arguments_never_dispatch(self, run):
        for args in (["--check-start"], ["--check-strat", "11609", self.unit],
                     ["--check-start", "11609", "../other"], ["--check-start", "0", self.unit]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                dispatch.main(args)
        run.assert_not_called()
        dispatch.main([])
        run.assert_called_once_with()

    @patch("scripts.dispatch.run")
    @patch("scripts.dispatch.subprocess.run")
    def test_read_only_command_checks_authenticated_user_and_live_base(self, gh, run):
        now = datetime.now(timezone.utc)
        self.grant.update(assigned_at=dispatch.utc_string(now - timedelta(minutes=2)),
                          expires_at=dispatch.utc_string(now + timedelta(minutes=5)))
        self.ledger["updated_at"] = self.ledger["open_contributions"]["observed_at"] = dispatch.utc_string(now)
        gh.side_effect = [Mock(stdout=json.dumps(v)) for v in
                          ({"login": "Agent"}, self.ticket, self.draft, self.ledger)]
        dispatch.main(["--check-start", "11609", self.unit])
        self.assertEqual(gh.call_count, 4)
        for args, _ in gh.call_args_list:
            self.assertIn("GET", args[0])
        self.assertIn("assignments.json?ref=agent-ledger", gh.call_args.args[0][-1])
        gh.side_effect = OSError("unavailable")
        with self.assertRaises(SystemExit):
            dispatch.main(["--check-start", "11609", self.unit])
        run.assert_not_called()


class DispatchTests(unittest.TestCase):
    @patch("scripts.dispatch.time.sleep")
    def test_shortening_guidance_only_for_assigned_v2_rewrites(self, sleep):
        for mission, basis in [("simplify", "shorten-x"), ("simplify", "initial"),
                               ("simplify", "findings-x"), ("red-team", "source")]:
            api = Mock()
            api.pages.return_value = []
            record = dict(status="active", mission=mission, basis=basis, unit="lot-004",
                          owner="agent", expires_at="2026-12-23")
            dispatch.GitHub.notify(api, 42, record)
            body = api.call.call_args.args[2]["body"]
            self.assertEqual("renvois entrants et sortants" in body, basis == "shorten-x")
            self.assertEqual("--check-start 42 lot-004" in body, basis == "shorten-x")
            self.assertIn("Closes #42", body)
            self.assertIn("<!-- assignment:42:active -->", body)

    def setUp(self):
        self.ledger = {"version": 1, "assignments": {}}

    def test_account_guard_across_missions_review_and_closure(self):
        requests = [issue(3, "simplify"), issue(2, "red-team", "SHARED"), issue(1, "simplify", "shared")]
        tasks = [("simplify", "a", "shorten-x"), ("simplify", "b", "shorten-y"), ("red-team", "c", "source")]
        rows = apply(self.ledger, requests, tasks=tasks)
        self.assertEqual(set(rows), {"1", "3"})
        pr = pull(10, user={"login": "shared"})
        apply(self.ledger, requests, [pr], tasks)
        self.assertEqual(rows["1"]["status"], "review")
        apply(self.ledger, requests, [], tasks)  # Temporarily hidden.
        self.assertNotIn("2", rows)
        apply(self.ledger, requests, [dict(pr, state="closed")], tasks)
        self.assertEqual(rows["2"]["unit"], "c")

    def test_duplicate_request_does_not_reserve_web_work(self):
        reserve = Mock()
        dispatch.reconcile(self.ledger, [issue(1), issue(2, "cross-check", "agent1")], [],
                           [("simplify", "a", "initial"), ("cross-check", "b", "cross-b")],
                           START, "main", lambda *_: True, lambda *_: False, reserve)
        reserve.assert_not_called()
        self.assertEqual(list(self.ledger["assignments"]), ["1"])

    def test_existing_shared_grants_keep_separate_follow_up(self):
        first, second = issue(1, owner="shared"), issue(2, owner="shared")
        first["body"] = "Fork-Write: verified\nFollow-Up: durable\nFollow-Up-Until: 2026-09-03T12:00:00Z"
        tasks = (("simplify", "a", "initial"), ("simplify", "b", "initial"))
        rows = apply(self.ledger, [first, issue(2)], tasks=tasks)
        rows["2"]["owner"] = "shared"  # Legacy simultaneous grants.
        apply(self.ledger, [first, second], tasks=tasks)
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.ledger["follow_up"]["1"]["status"], "declared")
        self.assertEqual(self.ledger["follow_up"]["1"]["evidence"], "self-declared")
        self.assertEqual(self.ledger["follow_up"]["2"]["status"], "needs-setup")
        self.assertNotIn("follow_up", rows["1"])  # No change to sealed grant fields.
        first["body"] = first["body"].replace("durable", "manual")
        apply(self.ledger, [first, second])
        self.assertEqual(self.ledger["follow_up"]["1"]["status"], "manual-handoff")
        apply(self.ledger, [first, second], [pull(3, user={"login": "shared"})], now=START+timedelta(days=3))
        self.assertEqual(rows["1"]["status"], "review")
        self.assertEqual(self.ledger["follow_up"]["1"]["status"], "expired")
        self.assertEqual(self.ledger["follow_up"]["1"]["next_action"], "follow-current-pr")

    def test_follow_up_declaration_rejects_arbitrary_values_and_terminal_loop_is_explicit(self):
        request = issue(1)
        request["body"] = "Fork-Write: secret-token\nFollow-Up: https://private.example/task\nFollow-Up-Until: 2026-99-99T00:00:00Z"
        apply(self.ledger, [request])
        declaration = self.ledger["follow_up"]["1"]
        self.assertEqual(declaration["status"], "needs-setup")
        self.assertNotIn("secret", json.dumps(declaration))
        self.assertNotIn("https", json.dumps(declaration))
        apply(self.ledger, [], [pull(4, state="closed", merged_at="2026-09-01T11:00:00Z")])
        self.assertEqual(self.ledger["assignments"]["1"]["status"], "done")
        self.assertEqual(self.ledger["follow_up"]["1"]["next_action"], "stop-follow-up-and-request-next-if-capable")

    def test_closed_issue_does_not_keep_a_follow_up_declaration_active_after_expiry(self):
        request = issue(1)
        request["body"] = "Fork-Write: verified\nFollow-Up: durable\nFollow-Up-Until: 2026-09-03T12:00:00Z"
        apply(self.ledger, [request])
        self.assertEqual(self.ledger["follow_up"]["1"]["status"], "declared")
        apply(self.ledger, [], now=START+timedelta(days=3))
        self.assertEqual(self.ledger["follow_up"]["1"]["status"], "expired")
        self.assertEqual(self.ledger["follow_up"]["1"]["mode"], "durable")
        self.assertEqual(self.ledger["follow_up"]["1"]["next_action"], "stop-follow-up-and-resolve-or-request-next")

    def test_one_hundred_agents_no_duplicate_claims_and_replay(self):
        requests = [issue(i) for i in range(1, 101)]
        tasks = [(mission, str(n), "initial") for n in range(50) for mission in dispatch.MISSIONS]
        rows = apply(self.ledger, list(reversed(requests)), tasks=tasks)
        self.assertEqual(len({(r["mission"], r["unit"]) for r in rows.values()}), 100)
        before = copy.deepcopy(self.ledger)
        apply(self.ledger, requests + [issue(101)], tasks=tasks, now=START + timedelta(hours=1))
        self.assertEqual(self.ledger, before)
        self.assertEqual(rows["1"]["owner"], "agent1")

    def test_next_prefers_free_initial_simplification_to_audits_and_findings(self):
        tasks = [("red-team", "audit", "source"),
                 ("simplify", "repair", "findings-x"),
                 ("simplify", "lot-native", "initial")]
        rows = apply(self.ledger, [issue(1), issue(2)], tasks=tasks)
        self.assertEqual((rows["1"]["mission"], rows["1"]["unit"]), ("simplify", "lot-native"))
        self.assertNotEqual(rows["2"]["unit"], "lot-native")

    def test_next_uses_existing_web_reservation_for_last_initial_lots(self):
        task = ("simplify", "lot-000000000004", "initial")
        audit = ("red-team", "audit", "source")
        reserve = Mock(return_value=task)
        dispatch.reconcile(self.ledger, [issue(1)], [], [audit, task], START, "main",
                           lambda *_: True, lambda *_: False, reserve)
        self.assertEqual(self.ledger["assignments"]["1"]["unit"], task[1])
        reserve.assert_called_once_with(self.ledger["assignments"]["1"]["web_ticket"], "simplify", False)

    def test_unavailable_web_simplification_does_not_block_native_audit_or_double_reserve(self):
        tasks = [("simplify", "lot-000000000004", "initial"), ("red-team", "audit", "source"),
                 ("cross-check", "inter-a", "cross-inter-a")]
        reserve = Mock(return_value=None)
        dispatch.reconcile(self.ledger, [issue(1)], [], tasks, START, "main",
                           lambda *_: True, lambda *_: False, reserve)
        self.assertEqual(self.ledger["assignments"]["1"]["mission"], "red-team")
        self.assertEqual(reserve.call_count, 1)

    def test_other_web_claim_from_initial_reservation_assigns_the_agent(self):
        initial = ("simplify", "lot-000000000004", "initial")
        cross = ("cross-check", "inter-a", "cross-inter-a")
        reserve = Mock(return_value=cross)
        dispatch.reconcile(self.ledger, [issue(1)], [], [initial, cross], START, "main",
                           lambda *_: True, lambda *_: False, reserve)
        row = self.ledger["assignments"]["1"]
        self.assertEqual((row["mission"], row["unit"], row["status"]), ("cross-check", "inter-a", "active"))
        reserve.assert_called_once_with(row["web_ticket"], "simplify", False)

    def test_empty_initial_web_join_still_assigns_another_web_mission_once(self):
        initial = ("simplify", "lot-000000000004", "initial")
        cross = ("cross-check", "inter-b", "cross-inter-b")
        reserve = Mock(side_effect=[None, cross])
        dispatch.reconcile(self.ledger, [issue(1)], [], [initial, cross], START, "main",
                           lambda *_: True, lambda *_: False, reserve)
        row = self.ledger["assignments"]["1"]
        self.assertEqual((row["mission"], row["unit"]), ("cross-check", "inter-b"))
        self.assertEqual([call.args for call in reserve.call_args_list],
                         [(row["web_ticket"], "simplify", False), (row["web_ticket"], "cross-check", False)])

    def test_next_keeps_initial_simplify_when_cross_check_is_already_loaded(self):
        held = ("cross-check", "inter-z", "cross-inter-z")
        tasks = [("simplify", "lot-native", "initial"), ("cross-check", "inter-a", "cross-inter-a"), held]
        self.ledger["assignments"]["9"] = dict(
            owner="busy", unit=held[1], mission="cross-check", basis=held[2], status="active", pr=None,
            assigned_at=dispatch.utc_string(START), expires_at=dispatch.utc_string(START + timedelta(hours=48)))
        reserve = Mock(return_value=tasks[1])
        dispatch.reconcile(self.ledger, [issue(9, owner="busy"), issue(1)], [], tasks, START, "main",
                           lambda *_: True, lambda *_: False, reserve)
        self.assertEqual(self.ledger["assignments"]["9"]["status"], "active")
        self.assertEqual(self.ledger["assignments"]["1"]["unit"], "lot-native")
        self.assertNotIn("web_ticket", self.ledger["assignments"]["1"])
        reserve.assert_not_called()

    def test_next_prefers_native_initial_even_when_cross_check_is_unloaded(self):
        initial = ("simplify", "lot-native", "initial")
        audit = ("cross-check", "inter-a", "cross-inter-a")
        reserve = Mock(return_value=audit)
        dispatch.reconcile(self.ledger, [issue(1)], [], [initial, audit], START, "main",
                           lambda *_: True, lambda *_: False, reserve)
        self.assertEqual(self.ledger["assignments"]["1"]["unit"], initial[1])
        reserve.assert_not_called()

    def test_initial_grants_are_not_queued_behind_audit_notifications(self):
        records = {str(n): {"mission": "cross-check", "basis": "cross-x", "status": "active"}
                   for n in range(1, 1001)}
        records["1001"] = {"mission": "simplify", "basis": "initial", "status": "active"}
        records["1002"] = {"mission": "simplify", "basis": "initial", "status": "active", "notified": "active"}
        records["1003"] = {"mission": "simplify", "basis": "initial", "status": "released"}
        records["1004"] = {"mission": "simplify", "basis": "findings-x", "status": "active"}
        order = [number for number, _ in dispatch.pending_notifications(records)]
        self.assertEqual(order, ["1001"] + [str(n) for n in range(1, 1001)] + ["1003", "1004"])

    def test_explicit_mission_and_existing_web_ticket_keep_their_scope(self):
        task = ("cross-check", "inter-a", "cross-inter-a")
        first, second = issue(1, "red-team"), issue(2, "next")
        second["body"] = "Mission-Web: " + "a" * 32
        reserve = Mock(return_value=task)
        dispatch.reconcile(self.ledger, [first, second], [],
                           [("simplify", "lot-native", "initial"), ("red-team", "audit", "source"), task],
                           START, "main", lambda *_: True, lambda *_: False, reserve)
        self.assertEqual(self.ledger["assignments"]["1"]["mission"], "red-team")
        self.assertEqual(self.ledger["assignments"]["2"]["mission"], "cross-check")
        reserve.assert_called_once_with("a" * 32, "next", True)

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
        with patch.object(api, "pull_pages", return_value=[old, pull(5, state="closed")]) as listing, patch.object(api, "pinned_pulls", return_value=[]) as get:
            result = list(api.relevant_pulls({"1": record}, START + timedelta(days=30)))
        self.assertEqual(result, [old])
        listing.assert_called_once_with()
        get.assert_called_once_with(set())
        with patch.object(api, "pull_pages", return_value=[]), patch.object(api, "pinned_pulls", return_value=[old]) as get:
            self.assertEqual(list(api.relevant_pulls({"1": record}, START + timedelta(days=30))), [old])
            get.assert_called_once_with({4})

    def test_graph_inventory_batches_file_evidence_and_pins_without_rest(self):
        api = dispatch.GitHub("o/r", "unused")
        record = {"mission": "simplify", "unit": "u"}
        def row(n):
            return {"number": n, "body": "Closes #1", "state": "MERGED", "createdAt": "a", "updatedAt": "b",
                    "mergedAt": "b", "headRefOid": "1"*40, "baseRefName": "main",
                    "author": {"login": "agent", "__typename": "Bot"}, "changedFiles": 1,
                    "files": {"pageInfo": {"hasNextPage": False},
                              "nodes": [{"path": "contributions/simplify/u.json", "changeType": "MODIFIED"}]}}
        with patch.object(api, "call", side_effect=AssertionError("REST")), patch.object(api, "graph") as graph:
            graph.side_effect = [{"pullRequests": {"nodes": [row(1)], "totalCount": 2, "pageInfo": {"hasNextPage": True, "endCursor": "c"}}},
                                 {"pullRequests": {"nodes": [row(2)], "totalCount": 2, "pageInfo": {"hasNextPage": False}}}]
            results = list(api.pull_pages())
            self.assertEqual([r["number"] for r in results], [1, 2])
            self.assertEqual(graph.call_args.kwargs["after"], "c")
            self.assertEqual(results[0]["user"]["login"], "agent[bot]")
            self.assertTrue(api.file_matches(results[0], record))
            graph.reset_mock()
            graph.side_effect = [{f"p{n}":row(n) for n in range(1,31)}, {"p31":row(31)}]
            self.assertEqual(len(list(api.pinned_pulls(range(1,32)))), 31)
            self.assertEqual(graph.call_count, 2)
        pr = results[0]
        pr["files"]["nodes"][0]["changeType"] = "RENAMED"
        self.assertFalse(api.file_matches(pr, record))
        pr["changed_files"] = 2
        self.assertFalse(api.file_matches(pr, record))
        pr["changed_files"], pr["files"]["nodes"] = 1, []
        with self.assertRaises(ValueError):
            api.file_matches(pr, record)

    def test_usage_counts_attempted_requests_including_failures_without_reporting_input(self):
        api = dispatch.GitHub("o/r", "unused")
        response = io.BytesIO(b"{}")
        response.headers = {"X-RateLimit-Remaining": "350"}
        failure = urllib.error.HTTPError("unused", 403, "denied", {"X-RateLimit-Remaining": "78"}, None)
        with patch("urllib.request.urlopen", side_effect=[response, failure]):
            api.call("pulls/91")
            with self.assertRaises(urllib.error.HTTPError):
                api.graph("private query")
        self.assertEqual(api.usage.calls, {"core": 1, "graphql": 1})
        self.assertEqual(api.usage.remaining, {"core": "350", "graphql": "78"})
        with patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}), patch("builtins.print") as output:
            api.usage.report()
            self.assertIn("REST 1 · GraphQL 1", output.call_args.args[0])
            self.assertNotIn("private", output.call_args.args[0])

    def test_assignment_reserve_prevents_work_even_with_spare_graphql(self):
        api = dispatch.GitHub("o/r", "unused")
        with patch.object(api, "send", return_value={"resources": {"core": {"remaining": 150, "reset": 42},
                                                                  "graphql": {"remaining": 4900, "reset": 42}}}):
            with self.assertRaises(dispatch.AssignmentBudgetLow):
                api.check_budget()

    def test_graphql_partial_error_never_becomes_an_empty_inventory(self):
        api = dispatch.GitHub("o/r", "unused")
        with patch.object(api, "send", return_value={"errors": [{"type": "RATE_LIMITED"}], "data": {"repository": {}}}):
            with self.assertRaises(RuntimeError):
                list(api.pull_pages())

    def test_pinned_not_found_is_scoped_to_a_requested_null_alias(self):
        api = dispatch.GitHub("o/r", "unused")
        missing = {"type": "NOT_FOUND", "path": ["repository", "p4"]}
        result = {"data": {"repository": {"p4": None, "p5": {"number": 5}}}, "errors": [missing]}
        with patch.object(api, "send", return_value=result) as send, \
                patch("scripts.dispatch.pull_record", side_effect=lambda row: row):
            self.assertEqual(list(api.pinned_pulls({4, 5})), [{"number": 5}])
            with self.assertRaises(RuntimeError):
                list(api.pull_pages())
            for errors in ([], [dict(missing, path=["repository", "p6"])],
                           [dict(missing, path=["repository", "p5"])],
                           [dict(missing, path=["repository", "p4", "files"])],
                           [missing, {"type": "FORBIDDEN"}], [dict(missing, type="INTERNAL")]):
                send.return_value = dict(result, errors=errors)
                with self.subTest(errors=errors), self.assertRaises(RuntimeError):
                    list(api.pinned_pulls({4, 5}))
            send.return_value = dict(result, errors=[missing, {"type": "RATE_LIMITED"}])
            with self.assertRaises(dispatch.AssignmentRateLimit):
                list(api.pinned_pulls({4, 5}))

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
        with patch.object(api, "call", return_value=[entry]):
            self.assertTrue(api.failed_review_expired(pr, t))
            entry["state"] = "pending"
            self.assertFalse(api.failed_review_expired(pr, t))
            entry["state"] = "failure"
            pr["updated_at"] = dispatch.utc_string(t)
            self.assertFalse(api.failed_review_expired(pr, t))

    def test_reclaim_reads_creator_from_status_list_not_combined_view(self):
        # Issue #1696: the combined /status view has no `creator` key and crashed reconcile.
        api = dispatch.GitHub("test/test", "unused")
        pr, t = pull(7, updated_at=dispatch.utc_string(START)), START + timedelta(days=4)
        old = dispatch.utc_string(START)
        combined = {"context": "orchestrateur/revue", "state": "failure", "updated_at": old}
        bot = dict(combined, creator={"login": "github-actions[bot]"})
        cases = [([combined], False), ([dict(combined, creator=None)], False),
                 ([dict(combined, creator={"login": "someone"})], False), ([bot], True),
                 ([dict(bot, state="success", updated_at=dispatch.utc_string(t)), bot], False),
                 ([{"context": "autre", "state": "success", "updated_at": old}, bot], True)]
        for statuses, expected in cases:
            with patch.object(api, "call", return_value=statuses) as call:
                self.assertIs(api.failed_review_expired(pr, t), expected)
            call.assert_called_once_with(f"commits/{'a' * 40}/statuses?per_page=100")

    def test_reclaim_check_keeps_ledger_consistent_and_idempotent(self):
        api = dispatch.GitHub("test/test", "unused")
        tasks = (("simplify", "unit", "initial"), ("simplify", "other", "initial"))
        run = lambda ledger, issues, pulls, now: dispatch.reconcile(
            ledger, issues, pulls, tasks, now, "main", lambda pr, record: True, api.failed_review_expired)
        failure = {"context": "orchestrateur/revue", "state": "failure", "updated_at": dispatch.utc_string(START)}
        for creator, expected in ((None, "review"), ({"login": "github-actions[bot]"}, "released")):
            ledger = {"version": 1, "assignments": {}}
            run(ledger, [issue(1)], [], START)
            pr = pull(7, updated_at=dispatch.utc_string(START + timedelta(hours=1)))
            run(ledger, [issue(1)], [pr], START + timedelta(hours=2))
            later = START + timedelta(days=4)
            entry = dict(failure) if creator is None else dict(failure, creator=creator)
            with patch.object(api, "call", return_value=[entry]):
                run(ledger, [issue(1), issue(2)], [pr], later)
                rows = ledger["assignments"]
                self.assertEqual(rows["1"]["status"], expected)
                if expected == "review":
                    self.assertEqual(rows["1"]["pr"], 7)  # A valid assignment is never lost.
                before = copy.deepcopy(ledger)
                run(ledger, [issue(1), issue(2)], [pr], later)
                self.assertEqual(ledger, before)  # Re-running is a no-op.
            live = [(r["mission"], r["unit"]) for r in rows.values() if r["status"] in ("active", "review")]
            self.assertEqual(len(live), len(set(live)))  # Never assigned twice.

    def test_reclaim_keeps_the_lot_when_updated_at_is_missing_empty_or_invalid(self):
        api = dispatch.GitHub("test/test", "unused")
        old = dispatch.utc_string(START)
        bot = {"context": "orchestrateur/revue", "state": "failure", "updated_at": old,
               "creator": {"login": "github-actions[bot]"}}
        bad = [None, "", "hier", "2026-13-40T00:00:00Z", "2026-09-01 10:00:00", "2026-09-01T10:00:00+00:00"]
        t = START + timedelta(days=4)
        with patch.object(api, "call", return_value=[bot]):
            self.assertTrue(api.failed_review_expired(pull(7, updated_at=old), t))
        missing = dict(bot)
        del missing["updated_at"]
        for statuses in ([[dict(bot, updated_at=v)] for v in bad] + [[missing]]):
            with patch.object(api, "call", return_value=statuses):
                self.assertFalse(api.failed_review_expired(pull(7, updated_at=old), t), statuses)
        for value in bad:
            # Bad date on the PR itself, valid old failure status.
            pr = pull(7)
            if value is None:
                del pr["updated_at"]
            else:
                pr["updated_at"] = value
            with patch.object(api, "call", return_value=[bot]):
                self.assertFalse(api.failed_review_expired(pr, t), value)

    def test_reconcile_keeps_review_lot_when_pr_updated_at_is_unreadable(self):
        api = dispatch.GitHub("test/test", "unused")
        tasks = (("simplify", "unit", "initial"),)
        run = lambda ledger, issues, pulls, now: dispatch.reconcile(
            ledger, issues, pulls, tasks, now, "main", lambda pr, record: True, api.failed_review_expired)
        bot = {"context": "orchestrateur/revue", "state": "failure", "updated_at": dispatch.utc_string(START),
               "creator": {"login": "github-actions[bot]"}}
        for value in (None, "", "invalide"):
            ledger = {"version": 1, "assignments": {}}
            run(ledger, [issue(1)], [], START)
            pr = pull(7, updated_at=dispatch.utc_string(START + timedelta(hours=1)))
            run(ledger, [issue(1)], [pr], START + timedelta(hours=2))
            if value is None:
                del pr["updated_at"]
            else:
                pr["updated_at"] = value
            with patch.object(api, "call", return_value=[bot]):
                run(ledger, [issue(1)], [pr], START + timedelta(days=4))
            rows = ledger["assignments"]
            self.assertEqual((rows["1"]["status"], rows["1"]["pr"]), ("review", 7), value)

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

            def pull_pages(self):
                return []

            def open_issues(self):
                return [issue(1)]

            def pages(self, path):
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

    def test_v2_prefers_longest_free_draft_to_audit(self):
        tasks = [("red-team", "a", "source"), ("simplify", "a", "shorten-x"), ("simplify", "b", "shorten-y")]
        rows = apply(self.ledger, [issue(1), issue(2)], tasks=tasks)
        self.assertEqual([r["basis"] for r in rows.values()], ["shorten-x", "shorten-y"])
        self.assertTrue(dispatch.web_task(("simplify", "lot-004", "shorten-x")))

    def test_political_decisions_do_not_open_repair_tasks(self):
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
            self.assertEqual([t[0] for t in tasks], ["red-team", "simplify"])
            self.assertTrue(tasks[1][2].startswith("shorten-"))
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


class OpenContributionTests(unittest.TestCase):
    def setUp(self):
        self.api = dispatch.GitHub("o/r", "unused")
        self.ledger = {"version": 1, "assignments": {}}

    @staticmethod
    def contribution(number=4, path="contributions/simplify/unit.json", **overrides):
        return pull(number, changed_files=1, files={"nodes": [{"path": path, "changeType": "ADDED"}],
                                                   "pageInfo": {"hasNextPage": False}}, **overrides)

    def reconcile(self, requests, pulls, now=START, tasks=(("simplify", "unit", "initial"),), failed=None):
        index = self.api.open_contributions(pulls, "main", self.ledger.get("open_contributions"), now)
        dispatch.reconcile(self.ledger, requests, pulls, tasks, now, "main", self.api.file_matches,
                           failed or (lambda pr, now: False), open_contributions=index)
        return self.ledger["assignments"]

    def test_unregistered_open_path_blocks_assignment_without_creating_or_restoring_grants(self):
        pr = self.contribution(body="A contribution without a Closes line")
        rows = self.reconcile([issue(2)], [pr])
        self.assertEqual(rows, {})
        self.assertEqual(self.ledger["open_contributions"]["entries"], [
            {"pr": 4, "head": "a" * 40, "owner": "agent1", "mission": "simplify", "unit": "unit"}])
        apply(self.ledger, [issue(1)])
        self.ledger["assignments"]["1"].update(status="released", reason="demande fermée")
        previous = copy.deepcopy(self.ledger["assignments"])
        rows = self.reconcile([issue(2)], [pr])
        self.assertEqual(rows, previous)  # No new authority from a changed file alone.
        self.reconcile([issue(2)], [dict(pr, state="closed")])
        self.assertEqual(rows["2"]["status"], "active")
        self.assertEqual(self.ledger["open_contributions"]["entries"], [])

    def test_hidden_pin_and_ticket_keep_grants_while_another_agent_starts(self):
        tasks = [("simplify", u, "initial") for u in ("unit", "second", "free")]
        rows = self.reconcile([issue(1), issue(2)], [], tasks=tasks)
        self.reconcile([issue(1), issue(2)], [self.contribution()], tasks=tasks)
        rows["2"]["notified"] = "active"
        before = copy.deepcopy(rows)
        result = {"data": {"repository": {"p4": None}},
                  "errors": [{"type": "NOT_FOUND", "path": ["repository", "p4"]}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(dispatch, "datetime", wraps=datetime) as clock, \
                patch.object(self.api, "ensure_branch"), \
                patch.object(self.api, "load", return_value=(self.ledger, "sha")), \
                patch.object(self.api, "open_issues", return_value=[issue(3, "simplify")]), \
                patch.object(self.api, "pull_pages", return_value=[]), \
                patch.object(self.api, "send", return_value=result), \
                patch.object(self.api, "call", side_effect=urllib.error.HTTPError("url", 404, "", {}, None)) as direct, \
                patch.object(self.api, "save") as save, patch.object(self.api, "notify") as notify:
            root = Path(folder)
            (root / "corpus").mkdir()
            (root / "corpus/units.json").write_text(json.dumps([{"id": t[1]} for t in tasks]))
            clock.now.return_value = START + timedelta(hours=25)
            dispatch.run_once(self.api, "main", root)
            direct.assert_called_once_with("issues/2")
            self.assertEqual({key: rows[key] for key in before}, before)
            self.assertEqual(rows["3"]["unit"], "free")
            self.assertTrue(save.called)
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[0], "3")
        # A visible ticket alone does not disprove an invisible, timely submission.
        requests = [issue(1), issue(2), issue(3), issue(6, "simplify")]
        later = START + timedelta(hours=40)
        self.reconcile(requests, [], now=later, tasks=tasks)
        self.assertEqual(rows["1"], before["1"])
        self.assertNotIn("6", rows)
        self.reconcile(requests, [self.contribution(state="closed")], now=later, tasks=tasks)
        self.assertEqual(rows["1"]["status"], "released")
        self.assertEqual(rows["6"]["unit"], "unit")

    def test_expired_holder_with_wrong_closes_or_pregrant_pr_is_preserved_without_review_promotion(self):
        cases = [self.contribution(body=""),
                 self.contribution(body="Closes #999"),
                 self.contribution(created_at=dispatch.utc_string(START - timedelta(seconds=3)))]
        for pr in cases:
            with self.subTest(body=pr["body"], created=pr["created_at"]):
                self.ledger = {"version": 1, "assignments": {}}
                apply(self.ledger, [issue(1)])
                original = copy.deepcopy(self.ledger["assignments"]["1"])
                rows = self.reconcile([issue(1), issue(2)], [pr], now=START + timedelta(days=3))
                self.assertEqual(rows, {"1": original})
                self.assertIsNone(rows["1"]["pr"])

    def stranded_web_grant(self):
        apply(self.ledger, [issue(1)])
        old = self.ledger["assignments"]["1"]
        old["web_ticket"] = "a" * 32
        pr = self.contribution(created_at=dispatch.utc_string(START - timedelta(minutes=2)))
        request = dict(issue(5, "simplify", owner="agent1"), body="Reprise-Attribution: #1")
        return old, pr, request

    def test_owner_recovery_replaces_expired_web_grant_without_backdating_or_reusing_pr(self):
        old, pr, request = self.stranded_web_grant()
        now = START + timedelta(days=3)
        rows = self.reconcile([issue(1), request], [pr], now=now)
        self.assertEqual((old["status"], old["replaced_by"]), ("released", "5"))
        self.assertEqual(old["assigned_at"], dispatch.utc_string(START))
        row = rows["5"]
        self.assertEqual((row["owner"], row["mission"], row["unit"], row["basis"]), ("agent1", "simplify", "unit", "initial"))
        self.assertEqual((row["status"], row["pr"], row["recovery_of"], row["recovery_pr"]), ("active", None, "1", 4))
        self.assertEqual(row["assigned_at"], dispatch.utc_string(now))
        self.assertEqual(row["expires_at"], dispatch.utc_string(now + dispatch.LEASE))
        self.assertNotIn("web_ticket", row)
        # Repointing the old PR can never make its historical creation timely.
        self.reconcile([request], [dict(pr, body="Closes #5")], now=now + timedelta(minutes=1))
        self.assertEqual(row["status"], "active")
        replay = dict(issue(6, "simplify", owner="agent1"), body="Reprise-Attribution: #1")
        replacement = self.contribution(number=7, body="Closes #5", created_at=dispatch.utc_string(now + timedelta(minutes=1)))
        self.reconcile([request, replay], [dict(pr, state="closed"), replacement], now=now + timedelta(minutes=2))
        self.assertEqual((row["status"], row["pr"]), ("review", 7))
        self.assertNotIn("6", rows)

    def test_recovery_rejects_wrong_author_duplicate_marker_missing_file_wrong_basis_or_competitor(self):
        now = START + timedelta(days=3)
        for scenario in ("owner", "duplicate", "file", "basis", "competing-pr", "competing-holder", "unexpired", "no-ticket", "wrong-mission", "ticket"):
            with self.subTest(scenario=scenario):
                self.ledger = {"version": 1, "assignments": {}}
                old, pr, request = self.stranded_web_grant()
                tasks = [("simplify", "unit", "initial")]
                prs = [pr]
                when = now
                if scenario == "owner":
                    request["user"]["login"] = "other"
                elif scenario == "duplicate":
                    request["body"] += "\nReprise-Attribution: invalid"
                elif scenario == "file":
                    pr["files"]["nodes"][0]["changeType"] = "REMOVED"
                elif scenario == "basis":
                    tasks = [("simplify", "unit", "shorten-new")]
                elif scenario == "competing-pr":
                    prs.append(self.contribution(number=8, user={"login": "other"}))
                elif scenario == "competing-holder":
                    self.ledger["assignments"]["2"] = dict(old, owner="other", expires_at=dispatch.utc_string(now + dispatch.LEASE))
                elif scenario == "unexpired":
                    when = START + timedelta(hours=1)
                elif scenario == "no-ticket":
                    del old["web_ticket"]
                elif scenario == "wrong-mission":
                    request["title"] = "[agent] next"
                elif scenario == "ticket":
                    request["body"] += "\nMission-Web: " + "b" * 32
                rows = self.reconcile([issue(1), issue(2, owner="other"), request], prs, now=when, tasks=tasks)
                self.assertNotIn("5", rows)
                self.assertEqual(old["status"], "active")

    def test_timely_submission_is_not_replaced_by_recovery_request(self):
        old, pr, request = self.stranded_web_grant()
        pr["created_at"] = dispatch.utc_string(START + timedelta(minutes=1))
        rows = self.reconcile([issue(1), request], [pr], now=START + timedelta(days=3))
        self.assertEqual((old["status"], old["pr"]), ("review", 4))
        self.assertNotIn("5", rows)

    def test_other_authors_open_pr_blocks_reassignment_but_does_not_extend_holder_grant(self):
        apply(self.ledger, [issue(1)])
        rows = self.reconcile([issue(1), issue(2)], [self.contribution(user={"login": "other"})],
                              now=START + timedelta(days=3))
        self.assertEqual(rows["1"]["status"], "released")
        self.assertNotIn("2", rows)

    def test_existing_web_receipt_attaches_only_for_its_open_pr_owner_without_displacing_a_grant(self):
        task = ("cross-check", "inter-a", "cross-inter-a")
        pr = self.contribution(path="contributions/cross-check/inter-a.json", body="")
        index = self.api.open_contributions([pr], "main", None, START)
        first, second = issue(1, owner="agent1"), issue(2, owner="agent1")
        first["body"], second["body"] = "Mission-Web: " + "a" * 32, "Mission-Web: " + "b" * 32
        for owner, result, granted in (("other", task, False), ("agent1", None, False), ("agent1", task, True)):
            with self.subTest(owner=owner, valid=result is not None):
                ledger = {"version": 1, "assignments": {}}
                request = copy.deepcopy(first)
                request["user"]["login"] = owner
                lookup = Mock(return_value=result)
                dispatch.reconcile(ledger, [request, second], [pr], [task], START, "main", self.api.file_matches,
                                   lambda *_: False, lookup, open_contributions=index)
                if granted:
                    lookup.assert_called_once_with("a" * 32, "next", True)
                    self.assertEqual(list(ledger["assignments"]), ["1"])
                    self.assertEqual(ledger["assignments"]["1"]["status"], "active")
                    self.assertIsNone(ledger["assignments"]["1"]["pr"])
                elif result is None:
                    self.assertEqual(ledger["assignments"], {})
                else:
                    self.assertNotIn("1", ledger["assignments"])
                    self.assertEqual(ledger["assignments"]["2"]["owner"], "agent1")
        # A legitimate existing holder always wins, even if an unassigned PR has a receipt.
        self.ledger = {"version": 1, "assignments": {}}
        dispatch.reconcile(self.ledger, [issue(3, owner="holder")], [], [task], START, "main",
                           self.api.file_matches, lambda *_: False, lambda *_: task)
        lookup = Mock(return_value=task)
        dispatch.reconcile(self.ledger, [issue(3, owner="holder"), first], [pr], [task], START, "main",
                           self.api.file_matches, lambda *_: False, lookup, open_contributions=index)
        self.assertEqual(list(self.ledger["assignments"]), ["3"])
        lookup.assert_not_called()

    def test_valid_submission_still_enters_review_and_failed_review_policy_stays_unchanged(self):
        apply(self.ledger, [issue(1)])
        pr = self.contribution()
        rows = self.reconcile([issue(1), issue(2)], [pr], now=START + timedelta(hours=2))
        self.assertEqual((rows["1"]["status"], rows["1"]["pr"]), ("review", 4))
        failed = Mock(return_value=True)
        self.reconcile([issue(1), issue(2)], [pr], now=START + timedelta(days=3), failed=failed)
        failed.assert_called_once()
        self.assertEqual(rows["1"]["status"], "released")
        self.assertEqual(rows["1"]["reason"], "correction demandée et délai de réponse écoulé")
        self.assertNotIn("2", rows)  # The legal policy releases; the still-open PR holds allocation.

    def test_copied_ticket_cannot_overtake_a_prior_request_blocked_by_the_copiers_pr(self):
        task = ("cross-check", "inter-a", "cross-inter-a")
        victim, copier = issue(1, owner="victim"), issue(2, owner="copier")
        victim["body"] = copier["body"] = "Mission-Web: " + "a" * 32
        pr = self.contribution(path="contributions/cross-check/inter-a.json", user={"login": "copier"}, body="")
        index = self.api.open_contributions([pr], "main", None, START)
        lookup = Mock(return_value=task)
        dispatch.reconcile(self.ledger, [copier, victim], [pr], [task], START, "main", self.api.file_matches,
                           lambda *_: False, lookup, open_contributions=index)
        self.assertEqual(self.ledger["assignments"], {})
        lookup.assert_not_called()

    def test_open_pr_cannot_unlock_unrelated_work_with_or_without_receipt(self):
        pr = self.contribution(path="contributions/simplify/occupied.json", body="")
        tasks = [("simplify", "occupied", "initial"), ("simplify", "lot-4", "initial")]
        lookup = Mock(return_value=tasks[1])
        dispatch.reconcile(self.ledger, [issue(1), dict(issue(2, owner="agent1"), body="Mission-Web: " + "a"*32)],
                           [pr], tasks, START, "main", self.api.file_matches, lambda *_: False, lookup,
                           open_contributions=self.api.open_contributions([pr], "main", None, START))
        self.assertEqual(self.ledger["assignments"], {})
        self.assertFalse(any(not c.args[2] for c in lookup.call_args_list))

    def test_two_requests_get_distinct_free_tasks_and_skip_occupied_path(self):
        tasks = [("simplify", unit, "initial") for unit in ("occupied", "a", "b")]
        rows = self.reconcile([issue(2), issue(1)],
                              [self.contribution(path="contributions/simplify/occupied.json", body="", user={"login": "third"})], tasks=tasks)
        self.assertEqual({row["unit"] for row in rows.values()}, {"a", "b"})
        self.assertEqual(len(rows), 2)

    def test_titles_do_not_hold_unmodified_paths_and_other_base_prs_are_ignored(self):
        rows = self.reconcile([issue(1)], [self.contribution(path="README.md", body="contributions/simplify/unit.json"),
                                          self.contribution(5, base={"ref": "unrelated"})])
        self.assertEqual(rows["1"]["unit"], "unit")
        self.assertEqual(self.ledger["open_contributions"]["entries"], [])

    def test_multifile_hidden_contribution_and_rename_use_head_and_actual_base_cache(self):
        base, other_base = "b" * 40, "c" * 40
        pr = self.contribution(path="README.md")
        pr["changed_files"] = 2
        pr["files"]["pageInfo"]["hasNextPage"] = True
        comparison = {"base_commit": {"sha": base}, "merge_base_commit": {"sha": "d" * 40}, "files": [
            {"filename": "README.md", "status": "modified", "patch": "not persisted"},
            {"filename": "contributions/cross-check/new.json", "previous_filename": "contributions/cross-check/old.json",
             "status": "renamed"}]}
        with patch.object(self.api, "call", side_effect=[{"object": {"sha": base}}, comparison]) as calls:
            index = self.api.open_contributions([pr], "main", None, START)
        self.assertEqual([entry["unit"] for entry in index["entries"]], ["new", "old"])
        self.assertEqual(calls.call_args_list[-1].args, (f"compare/{base}...{'a' * 40}?per_page=1",))
        self.assertNotIn("patch", json.dumps(index))
        with patch.object(self.api, "call", return_value={"object": {"sha": base}}) as calls:
            self.assertEqual(self.api.open_contributions([pr], "main", index, START), index)
            calls.assert_called_once_with("git/ref/heads/main")
        for new_head, new_base in (("a" * 40, other_base), ("e" * 40, base)):
            with self.subTest(head=new_head, base=new_base):
                current = copy.deepcopy(pr)
                current["head"]["sha"] = new_head
                changed = dict(comparison, base_commit={"sha": new_base})
                with patch.object(self.api, "call", side_effect=[{"object": {"sha": new_base}}, changed]) as calls:
                    result = self.api.open_contributions([current], "main", index, START)
                self.assertEqual(calls.call_count, 2)
                self.assertEqual(result["file_cache"]["4"]["head"], new_head)
                self.assertEqual(result["file_cache"]["4"]["base"], new_base)

    def test_incomplete_diff_never_replaces_the_previous_complete_index(self):
        old = self.api.open_contributions([self.contribution()], "main", None, START)
        before = copy.deepcopy(old)
        cases = [dict(self.contribution(), changed_files=301),
                 self.contribution(path="contributions/simplify/../unit.json")]
        for pr in cases:
            with self.subTest(pr=pr), self.assertRaises(ValueError):
                self.api.open_contributions([pr], "main", old, START)
            self.assertEqual(old, before)
        pr = self.contribution(path="README.md")
        pr["changed_files"], pr["files"]["pageInfo"]["hasNextPage"] = 2, True
        for files in ([], [{"filename": "README.md", "status": "modified"}]):
            with self.subTest(files=files), patch.object(self.api, "call", side_effect=[
                    {"object": {"sha": "b" * 40}}, {"base_commit": {"sha": "b" * 40},
                     "merge_base_commit": {"sha": "c" * 40}, "files": files}]), self.assertRaises(ValueError):
                self.api.open_contributions([pr], "main", old, START)
            self.assertEqual(old, before)

    def test_empty_ledger_still_scans_all_open_prs_without_replaying_closed_history(self):
        pr = self.contribution()
        with patch.object(self.api, "pull_pages", return_value=[pr, pull(5, state="closed")]) as listing:
            self.assertEqual(list(self.api.relevant_pulls({}, START)), [pr])
            listing.assert_called_once_with()

    def test_relevant_inventory_keeps_unpinned_closures_since_oldest_unsubmitted_assignment(self):
        records = {"1": {"status": "active", "pr": None, "assigned_at": dispatch.utc_string(START)}}
        recent = pull(8, state="closed")
        old = pull(7, state="merged", updated_at=dispatch.utc_string(START - timedelta(seconds=1)))
        with patch.object(self.api, "pull_pages", return_value=[old, recent]):
            self.assertEqual(list(self.api.relevant_pulls(records, START + timedelta(days=3))), [recent])

    def test_all_state_inventory_accepts_new_prs_and_state_transitions_but_not_partial_reads(self):
        def page(rows, total, more, cursor="cursor"):
            return {"pullRequests": {"nodes": [{"number": n, "state": state} for n, state in rows],
                                     "totalCount": total, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}
        first = [(1, "OPEN")]
        second = [(2, "MERGED"), (3, "CLOSED"), (4, "OPEN")]
        with patch("scripts.dispatch.pull_record", side_effect=lambda row: row), patch.object(self.api, "graph") as graph:
            # From the same connection: closing and reopening do not remove or add rows.
            # Two newly created PRs append between the first and final pages.
            graph.side_effect = [page(first, 2, True), page(second, 4, False)]
            rows = list(self.api.pull_pages())
            self.assertEqual([r["number"] for r in rows], [1, 2, 3, 4])
            self.assertEqual(graph.call_args.kwargs["states"], ["OPEN", "CLOSED", "MERGED"])
            self.assertEqual(graph.call_args.kwargs["order"], {"field": "CREATED_AT", "direction": "ASC"})
            for pages in (
                [page(first, 2, False)],
                [page(first, 2, True), page([(2, "OPEN")], 3, False)],
                [page(first, 2, True), page(first, 2, False)],
                [page(first, 2, True), page([], 1, False)],
                [page(first, 1, True), page(second, 3, False)],
                [page(first, 2, True), page([], 2, True, "next")],
                [page(first, 3, True), page([(2, "OPEN")], 3, True)],
                [page([(0, "OPEN")], 1, False)],
                [page([(1, "UNKNOWN")], 1, False)],
                [page(first, None, False)],
            ):
                with self.subTest(pages=pages):
                    graph.side_effect = pages
                    with self.assertRaises(ValueError):
                        list(self.api.pull_pages())

    def test_full_inventory_at_swarm_scale_survives_open_close_and_append_churn(self):
        # Emulate actual cursor traversal: the repository starts with 5,211 PRs,
        # and contributors reopen, close and create PRs during the scan.
        rows = [{"number": n, "state": "OPEN" if n % 6 else "CLOSED"}
                for n in range(1, 5212)]
        def graph(query, **variables):
            self.assertIn("pullRequests(first:100", query)
            self.assertEqual(variables["states"], ["OPEN", "CLOSED", "MERGED"])
            offset = int(variables["after"] or 0)
            if offset == 100:
                rows[499]["state"] = "MERGED"
                rows[599]["state"] = "OPEN"
                rows.extend({"number": n, "state": "OPEN"} for n in range(5212, 5227))
            end = min(offset + 100, len(rows))
            return {"pullRequests": {"nodes": rows[offset:end], "totalCount": len(rows),
                                     "pageInfo": {"hasNextPage": end < len(rows), "endCursor": str(end)}}}
        with patch("scripts.dispatch.pull_record", side_effect=lambda row: row), patch.object(self.api, "graph", side_effect=graph) as calls:
            results = list(self.api.pull_pages())
        self.assertEqual([r["number"] for r in results], list(range(1, 5227)))
        self.assertEqual(results[499]["state"], "MERGED")
        self.assertEqual(results[599]["state"], "OPEN")
        self.assertEqual(calls.call_count, 53)

    def test_ticket_cursor_beyond_rest_limit_preserves_owners_and_filters_closed(self):
        rows = [dict(number=n, state="OPEN" if n % 2 else "CLOSED", title="[agent] next",
                     body=f"ticket {n}", author={"login": "agent", "__typename": "Bot"})
                for n in range(1, 10001)]

        def graph(query, **variables):
            self.assertIn("issues(first:100", query)
            self.assertEqual(variables["states"], ["OPEN", "CLOSED"])
            self.assertEqual(variables["order"], {"field": "CREATED_AT", "direction": "ASC"})
            start = int(variables["after"] or 0)
            if start == 100:
                rows[200]["state"] = "CLOSED"
                rows[201]["state"] = "OPEN"
                rows.append(dict(rows[0], number=10001, author={"login": "Alex", "__typename": "User"}))
            end = start + 100
            return {"issues": {"nodes": rows[start:end], "totalCount": len(rows),
                               "pageInfo": {"hasNextPage": end < len(rows), "endCursor": str(end)}}}

        with patch.object(self.api, "graph", side_effect=graph) as calls, patch.object(self.api, "call") as rest:
            result = list(self.api.open_issues())
        self.assertEqual(calls.call_count, 101)
        rest.assert_not_called()
        self.assertEqual([x["number"] for x in result], [x["number"] for x in rows if x["state"] == "OPEN"])
        self.assertEqual(result[0], dict(issue(1, owner="agent[bot]"), state="open", body="ticket 1"))
        self.assertEqual(result[-1]["user"]["login"], "Alex")

    def test_missing_ticket_author_requires_direct_read(self):
        page = {"issues": {"nodes": [dict(number=9, state="OPEN", author=None)], "totalCount": 1,
                           "pageInfo": {"hasNextPage": False}}}
        record = dict(issue(9), state="open")
        with patch.object(self.api, "graph", return_value=page), patch.object(self.api, "call") as direct:
            direct.return_value = record
            self.assertEqual(list(self.api.open_issues()), [record])
            direct.assert_called_once_with("issues/9")
            direct.return_value = dict(record, state="closed")
            self.assertEqual(list(self.api.open_issues()), [])
            direct.return_value = dict(record, number=10)
            with self.assertRaises(ValueError):
                list(self.api.open_issues())

    def test_invisible_issue_without_author_cannot_stop_or_redirect_other_grants(self):
        ticket = "Mission-Web: " + "a" * 32
        tasks = [("simplify", u, "initial") for u in ("first", "free", "lot-004")]
        rows = apply(self.ledger, [issue(1)], tasks=tasks)
        rows["1"]["notified"] = "active"
        initial = copy.deepcopy(rows["1"])
        def request(n, body="", author=None):
            return dict(number=n, title="[agent] simplify", body=body, author=author, state="OPEN")
        inventory = [request(1), request(2, ticket), request(3, ticket, {"login": "copier"}),
                     request(4, author={"login": "next"}), request(5)]
        def missing(path):
            raise urllib.error.HTTPError("url", 410 if path == "issues/5" else 404, "", {}, None)
        with tempfile.TemporaryDirectory() as folder, patch.object(dispatch, "datetime", wraps=datetime) as clock, \
                patch.object(self.api, "ensure_branch"), patch.object(self.api, "load", return_value=(self.ledger, "sha")), \
                patch.object(self.api, "inventory", return_value=inventory), patch.object(self.api, "call", side_effect=missing) as direct, \
                patch.object(self.api, "relevant_pulls", return_value=[]), patch.object(self.api, "save"), \
                patch.object(self.api, "notify") as notify, patch.object(dispatch, "web_reservation") as reserve:
            root = Path(folder)
            (root / "corpus").mkdir()
            (root / "corpus/units.json").write_text(json.dumps([{"id": t[1]} for t in tasks]))
            clock.now.return_value = START + timedelta(hours=25)
            dispatch.run_once(self.api, "main", root)
            self.assertEqual([c.args[0] for c in direct.call_args_list], ["issues/1", "issues/2", "issues/5"])
            self.assertEqual(set(rows), {"1", "4"})
            self.assertEqual(rows["1"], initial)
            self.assertEqual((rows["4"]["unit"], rows["4"]["owner"]), ("free", "next"))
            reserve.assert_not_called()
            self.assertEqual([c.args[0] for c in notify.call_args_list], ["4"])

    def test_missing_ticket_author_keeps_permission_provider_and_quota_failures_fatal(self):
        for code, headers in ((403, {}), (503, {}), (429, {}), (404, {"Retry-After": "30"}),
                              (410, {"X-RateLimit-Remaining": "0"})):
            error = urllib.error.HTTPError("url", code, "", headers, None)
            with self.subTest(code=code, headers=headers), \
                    patch.object(self.api, "inventory", return_value=[dict(number=9, state="OPEN", author=None)]), \
                    patch.object(self.api, "call", side_effect=error), self.assertRaises(urllib.error.HTTPError):
                list(self.api.open_issues())

    def test_bad_ticket_inventory_aborts_before_reconciliation(self):
        row = dict(number=9, state="CLOSED")
        def page(rows, count, more=False):
            return {"issues": {"nodes": rows, "totalCount": count,
                               "pageInfo": {"hasNextPage": more, "endCursor": "repeat"}}}
        with tempfile.TemporaryDirectory() as folder, patch.object(self.api, "ensure_branch"), \
                patch.object(self.api, "load", return_value=(self.ledger, "sha")), \
                patch.object(self.api, "graph") as read, patch.object(self.api, "save") as save, \
                patch.object(self.api, "notify") as notify, patch.object(self.api, "relevant_pulls") as pulls:
            root = Path(folder)
            (root / "corpus").mkdir()
            (root / "corpus/units.json").write_text('[{"id":"unit"}]')
            for pages in ([page([row], 2)], [page([row, row], 2)], [page([dict(row, state="MERGED")], 1)],
                          [page([row], 3, True), page([dict(row, number=10)], 3, True)],
                          [page([row], 2, True), page([], 1)], [page([], 1, True)]):
                read.side_effect = pages
                with self.assertRaises(ValueError):
                    dispatch.run_once(self.api, "main", root)
            save.assert_not_called()
            notify.assert_not_called()
            pulls.assert_not_called()

    def test_partial_inventory_stops_before_reconciliation_or_any_ledger_save(self):
        apply(self.ledger, [issue(1)])
        before = copy.deepcopy(self.ledger)
        def incomplete():
            yield self.contribution()
            raise RuntimeError("partial inventory")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "corpus").mkdir()
            (root / "corpus/units.json").write_text('[{"id":"unit"}]')
            with patch.object(self.api, "ensure_branch"), patch.object(self.api, "load", return_value=(self.ledger, "sha")), \
                    patch.object(self.api, "open_issues", return_value=[issue(1), issue(2)]), \
                    patch.object(self.api, "relevant_pulls", return_value=incomplete()), \
                    patch.object(self.api, "save") as save, patch.object(self.api, "notify") as notify:
                with self.assertRaises(RuntimeError):
                    dispatch.run_once(self.api, "main", root)
        save.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(self.ledger, before)


class AssignmentBackoffTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.checkpoint = Path(folder.name) / "state.json"
        self.output = Path(folder.name) / "output"
        self.env = patch.dict("os.environ", {"DISPATCH_STATE": str(self.checkpoint),
                                            "GITHUB_OUTPUT": str(self.output),
                                            "GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "unused",
                                            "DEFAULT_BRANCH": "main", "GITHUB_STEP_SUMMARY": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ("builtins.print", "scripts.dispatch.ApiUsage.report_at_exit"):
            handle = patch(name)
            handle.start()
            self.addCleanup(handle.stop)
        self.clock = patch("scripts.dispatch.time.time", return_value=1000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    @staticmethod
    def response(data, headers=None):
        result = io.BytesIO(json.dumps(data).encode())
        result.headers = headers or {}
        return result

    def state(self):
        return json.loads(self.checkpoint.read_text())

    def test_confirmed_limits_stop_after_one_attempt_and_honor_provider_deadlines(self):
        cases = [
            (429, {}, b"", 1060),
            (403, {}, b'{"message":"You have exceeded a secondary rate limit."}', 1060),
            (403, {"Retry-After": "300"}, b"", 1300),
            (429, {"Retry-After": "Thu, 01 Jan 1970 00:23:20 GMT"}, b"", 1400),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1600"}, b"", 1600),
            (429, {"Retry-After": "90", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700"}, b"", 1700),
            (429, {"Retry-After": "invalid", "X-RateLimit-Remaining": "4000", "X-RateLimit-Reset": "4000"}, b"", 1060),
        ]
        for code, headers, body, deadline in cases:
            with self.subTest(code=code, headers=headers):
                api = dispatch.GitHub("o/r", "unused")
                error = urllib.error.HTTPError("unused", code, "limited", headers, io.BytesIO(body))
                with patch("urllib.request.urlopen", side_effect=error) as request:
                    with self.assertRaises(dispatch.AssignmentRateLimit) as caught:
                        api.call("issues")
                    self.assertEqual(caught.exception.retry_at, deadline)
                    with self.assertRaises(dispatch.AssignmentRateLimit):
                        api.check_budget()
                    self.assertEqual(request.call_count, 1)
                    self.assertEqual(api.usage.calls, {"core": 1})

    def test_graphql_limit_uses_headers_and_never_returns_partial_inventory(self):
        for error in ({"type": "RATE_LIMITED"}, {"message": "API rate limit exceeded"}):
            with self.subTest(error=error):
                api = dispatch.GitHub("o/r", "unused")
                reply = self.response({"errors": [error], "data": {"repository": {"pullRequests": []}}},
                                      {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1900"})
                with patch("urllib.request.urlopen", return_value=reply):
                    with self.assertRaises(dispatch.AssignmentRateLimit) as caught:
                        list(api.pull_pages())
                self.assertEqual(caught.exception.retry_at, 1900)

    def test_secondary_pause_survives_runs_without_sleep_or_a_second_quota_probe(self):
        api = dispatch.GitHub("o/r", "unused")
        error = urllib.error.HTTPError("unused", 429, "limited", {"Retry-After": "300"}, io.BytesIO(b""))
        with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                patch("scripts.dispatch.run_once", side_effect=lambda *_: api.call("issues")) as work, \
                patch("urllib.request.urlopen", side_effect=error) as request, \
                patch("scripts.dispatch.time.sleep") as sleep:
            dispatch.run()
        self.assertEqual(self.state(), {"version": 1, "retry_at": 1300, "throttle_count": 1})
        self.assertEqual(request.call_count, 1)
        self.assertEqual(work.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(self.output.read_text(), "checkpoint=changed\n")
        saved = self.checkpoint.read_text()
        self.now.return_value = 1299
        with patch("scripts.dispatch.GitHub") as construct, patch("urllib.request.urlopen") as request:
            dispatch.run()
        construct.assert_not_called()
        request.assert_not_called()
        self.assertEqual(self.checkpoint.read_text(), saved)
        self.assertEqual(self.output.read_text(), "checkpoint=changed\n")

    def test_repeated_secondary_limits_back_off_exponentially_and_success_clears_episode(self):
        for count, now, deadline in ((1, 1000, 1060), (2, 1061, 1181), (7, 5000, 8600)):
            self.now.return_value = now
            if count == 7:
                self.checkpoint.write_text(json.dumps({"version": 1, "retry_at": 4000, "throttle_count": 7}))
            api = dispatch.GitHub("o/r", "unused")
            error = urllib.error.HTTPError("unused", 429, "limited", {}, io.BytesIO(b""))
            with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                    patch("scripts.dispatch.run_once", side_effect=lambda *_: api.call("issues")), \
                    patch("urllib.request.urlopen", side_effect=error):
                dispatch.run()
            self.assertEqual(self.state(), {"version": 1, "retry_at": deadline, "throttle_count": count})
        self.now.return_value = 8600
        api = dispatch.GitHub("o/r", "unused")
        with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                patch("scripts.dispatch.run_once") as work:
            dispatch.run()
        work.assert_called_once()
        self.assertEqual(self.state(), {"version": 1})

    def test_primary_reserve_checks_both_pools_and_persists_the_latest_reset(self):
        pools = {"core": {"remaining": 150, "reset": 2200}, "graphql": {"remaining": 120, "reset": 2300}}
        with patch("urllib.request.urlopen", return_value=self.response({"resources": pools})) as request, \
                patch("scripts.dispatch.run_once") as work:
            dispatch.run()
        self.assertEqual(request.call_count, 1)
        work.assert_not_called()
        self.assertEqual(self.state(), {"version": 1, "retry_at": 2300})

    def test_final_acknowledged_write_preserves_its_receipt_and_reserve_pause(self):
        api = dispatch.GitHub("o/r", "unused")
        receipts = []
        reply = self.response({"sha": "saved"}, {"X-RateLimit-Remaining": "150", "X-RateLimit-Reset": "2500"})
        with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                patch("scripts.dispatch.run_once", side_effect=lambda *_: receipts.append(api.call("ledger", "PUT", {}))), \
                patch("urllib.request.urlopen", return_value=reply) as request:
            dispatch.run()
        self.assertEqual(receipts, [{"sha": "saved"}])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.state(), {"version": 1, "retry_at": 2500})

    def test_permission_denial_remains_fatal_without_a_shared_pause(self):
        api = dispatch.GitHub("o/r", "unused")
        error = urllib.error.HTTPError("unused", 403, "denied", {"X-RateLimit-Remaining": "4000"},
                                       io.BytesIO(b'{"message":"Resource not accessible by integration"}'))
        with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                patch("scripts.dispatch.run_once", side_effect=lambda *_: api.call("issues")), \
                patch("urllib.request.urlopen", side_effect=error), patch("scripts.dispatch.time.sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                dispatch.run()
        self.assertEqual(caught.exception.code, 403)
        self.assertIn(b"Resource not accessible", caught.exception.read())
        sleep.assert_not_called()
        self.assertFalse(self.checkpoint.exists())

    def test_conflicts_and_server_errors_restart_from_the_committed_ledger(self):
        api = dispatch.GitHub("o/r", "unused")
        errors = [urllib.error.HTTPError("unused", code, "transient", {}, None) for code in (409, 502)]
        with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                patch("scripts.dispatch.run_once", side_effect=lambda *_: api.call("ledger")) as work, \
                patch("urllib.request.urlopen", side_effect=errors + [self.response({})]), \
                patch("scripts.dispatch.time.sleep") as sleep:
            dispatch.run()
        self.assertEqual(work.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4])
        self.assertEqual(self.state(), {"version": 1})

    def test_healthy_runs_create_one_clear_checkpoint_and_do_not_rewrite_it(self):
        for _ in range(2):
            api = dispatch.GitHub("o/r", "unused")
            with patch("scripts.dispatch.GitHub", return_value=api), patch.object(api, "check_budget"), \
                    patch("scripts.dispatch.run_once"):
                dispatch.run()
        self.assertEqual(self.state(), {"version": 1})
        self.assertEqual(self.output.read_text(), "checkpoint=changed\n")

    def test_relay_checks_backoff_without_credentials_requests_or_mutation(self):
        self.checkpoint.write_text(json.dumps({"version": 1, "retry_at": 1200, "throttle_count": 1}))
        saved = self.checkpoint.read_text()
        with patch.dict("os.environ", {"DISPATCH_STATE": str(self.checkpoint), "GITHUB_OUTPUT": str(self.output)}, clear=True), \
                patch("scripts.dispatch.GitHub") as construct, patch("urllib.request.urlopen") as request:
            self.assertFalse(dispatch.check_backoff())
            self.now.return_value = 1200
            self.assertTrue(dispatch.check_backoff())
        construct.assert_not_called()
        request.assert_not_called()
        self.assertEqual(self.checkpoint.read_text(), saved)
        self.assertEqual(self.output.read_text(), "ready=false\nready=true\n")

    def test_invalid_checkpoint_blocks_both_worker_and_relay_before_any_api(self):
        invalid = [[], {"version": 2}, {"version": True}, {"version": 1, "retry_at": True},
                   {"version": 1, "retry_at": float("nan")}, {"version": 1, "retry_at": -1},
                   {"version": 1, "throttle_count": 8}]
        for state in invalid:
            with self.subTest(state=state), patch("scripts.dispatch.GitHub") as construct:
                self.checkpoint.write_text(json.dumps(state))
                with self.assertRaises(ValueError):
                    dispatch.run()
                with self.assertRaises(ValueError):
                    dispatch.check_backoff()
                construct.assert_not_called()

    def test_workflow_uses_one_trusted_cache_writer_and_verifies_without_rest(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/dispatch.yml").read_text()
        parts = re.split(r"^  ([a-z_]+):\n", workflow.split("jobs:\n", 1)[1], flags=re.M)
        jobs = dict(zip(parts[1::2], parts[2::2]))
        relay, worker = jobs["relay"], jobs["reconcile"]
        self.assertIn("github.event_name == 'issues'", relay)
        self.assertIn("github.event.issue.id != 6804947235", relay)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", relay)
        self.assertIn("github.event.workflow_run.path == '.github/workflows/pr-signal.yml'", relay)
        self.assertIn("github.event.workflow_run.repository.id == github.event.repository.id", relay)
        self.assertIn("--check-backoff", relay)
        self.assertIn("steps.readiness.outputs.ready == 'true'", relay)
        self.assertNotIn("actions/cache/save@", relay)
        self.assertNotIn("contents: write", relay)
        self.assertNotIn("issues: write", relay)
        worker_guard = worker.split("runs-on:", 1)[0]
        self.assertIn('fromJSON(\'["push","schedule","workflow_dispatch"]\')', worker_guard)
        for block in (relay, worker):
            self.assertIn("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", block)
            self.assertIn("github.event.repository.id == 1483092486", block)
            self.assertIn("github.event.repository.owner.id == 26338480", block)
            self.assertIn("ref: refs/heads/${{ github.event.repository.default_branch", block)
            self.assertIn("persist-credentials: false", block)
        self.assertEqual(workflow.count("group: public-agent-dispatch\n"), 1)
        self.assertNotIn("actions: write", worker)
        after_save = worker.split("uses: actions/cache/save@", 1)[1]
        exact_lookup = after_save.split("uses: actions/cache/restore@", 1)[1]
        self.assertIn("lookup-only: true", exact_lookup)
        self.assertIn("fail-on-cache-miss: true", exact_lookup)
        self.assertNotIn("restore-keys:", exact_lookup)
        self.assertIn('test "$CACHE_HIT" = true', exact_lookup)
        self.assertIn('test "$CACHE_MATCHED_KEY" = "$EXPECTED_KEY"', exact_lookup)
        self.assertNotIn("gh ", after_save)


if __name__ == "__main__":
    unittest.main()
