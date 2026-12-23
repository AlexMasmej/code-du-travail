"""Regression tests for periodic, revision-bound reviewer recovery."""
import io
import hashlib
import json
import os
import runpy
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.client import RemoteDisconnected
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from review_sweep import filing_signal, direct_gate_pending, BOT, MARKER, NATIVE_REQUEST, candidates, dispatch_once, reconcile, pull_requests, review_state, stale_gate, start_missing_admin_tests, sweep, wake_target, run_event, verify_checkpoint, quota_kind, single_filing, observe_review, review_worklist, save_review_worklist
from review_sweep import reviewer_lease_transition, reviewer_lease_json, reviewer_lease_confirm, reviewer_verdict_preflight, REVIEWER_LEASE_CHECK_AGE, REVIEWER_LEASE_MAX_GENERATION, REVIEWER_LEASE_RETRY_LIMIT
from review_sweep import simplify_admission_candidate, simplify_lane_matches
from orchestrator_gate import (GitHub, GitHubRateLimit, ADMIN_APPROVED, ADMIN_CLASSIFICATION, ADMIN_FAILED, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE,
                               ADMIN_WAITING_TESTS, CORRECTED_REVIEW, FIRST_REVIEW, OWNER_APPROVED, WEBSITE_STATUS)


HEAD, BASE = "1" * 40, "2" * 40
NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


class ReviewerLeaseTests(unittest.TestCase):
    def stamp(self, seconds=0):
        return (NOW + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def setUp(self):
        self.state = reviewer_lease_transition({"operation": "seed", "now": self.stamp()})["state"]
        self.sha = self.blob(self.state)

    def blob(self, state):
        data = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()

    def plan(self, operation, seconds=0, actor="hourly", nonce="1" * 32, **extra):
        return reviewer_lease_transition({"operation": operation, "state": self.state, "sha": self.sha,
            "run_id": actor, "nonce": nonce, "now": self.stamp(seconds), **extra})

    def cas(self, plan):
        self.assertEqual(plan["action"], "write")
        if plan["expected_sha"] != self.sha:
            return False
        self.assertEqual(json.loads(plan["content"]), plan["state"])
        self.state = deepcopy(plan["state"])
        self.sha = self.blob(self.state)
        return True

    def test_competing_acquisitions_have_one_cas_winner_and_no_plan_authorizes_publication(self):
        original = deepcopy(self.state)
        hourly = self.plan("acquire")
        event = self.plan("acquire", actor="event", nonce="2" * 32)
        self.assertEqual(self.state, original)
        self.assertFalse(hourly["can_publish"])
        self.assertFalse(event["can_publish"])
        self.assertTrue(self.cas(event))
        self.assertFalse(self.cas(hourly))
        self.assertEqual(self.plan("check", expected_generation=1)["reason"], "not-holder")
        self.assertTrue(self.plan("check", actor="event", nonce="2" * 32,
                                 expected_generation=1)["can_publish"])

    def test_foreign_holder_cannot_renew_release_or_check_even_with_matching_run_id(self):
        self.cas(self.plan("acquire"))
        for actor, nonce in (("event", "1" * 32), ("hourly", "2" * 32)):
            for operation in ("renew", "release", "check"):
                with self.subTest(actor=actor, operation=operation):
                    extra = {"expected_generation": 1} if operation == "check" else {}
                    outcome = self.plan(operation, actor=actor, nonce=nonce, **extra)
                    self.assertEqual(outcome["action"], "stop")
                    self.assertEqual(outcome["reason"], "not-holder")
                    self.assertFalse(outcome["can_publish"])

    def test_expiry_requires_clock_skew_grace_and_a_fresh_nonce(self):
        self.cas(self.plan("acquire"))
        self.assertEqual(self.plan("acquire", 1229, "event", "2" * 32)["reason"], "held")
        self.assertEqual(self.plan("acquire", 1230)["reason"], "fresh-nonce-required")
        next_owner = self.plan("acquire", 1230, "event", "2" * 32)
        self.assertTrue(self.cas(next_owner))
        self.assertEqual(self.state["generation"], 2)
        self.assertEqual(self.plan("renew", 1231)["reason"], "not-holder")

    def test_expired_owner_cannot_extend_release_or_publish(self):
        self.cas(self.plan("acquire"))
        for operation in ("renew", "release", "check"):
            extra = {"expected_generation": 1} if operation == "check" else {}
            self.assertEqual(self.plan(operation, 1170, **extra)["reason"], "expired-or-uncertain")

    def test_renewal_and_release_increment_generation_and_prevent_aba(self):
        initial_sha = self.sha
        stale_acquire = self.plan("acquire", actor="event", nonce="2" * 32)
        self.cas(self.plan("acquire"))
        self.cas(self.plan("renew"))
        self.assertEqual(self.state["generation"], 2)
        self.assertEqual(self.state["holder"]["acquired_at"], self.stamp())
        self.cas(self.plan("release"))  # Even equal timestamps cannot recreate the initial blob.
        self.assertIsNone(self.state["holder"])
        self.assertEqual(self.state["generation"], 3)
        self.assertNotEqual(self.sha, initial_sha)
        self.assertFalse(self.cas(stale_acquire))
        self.cas(self.plan("acquire", actor="event", nonce="2" * 32))
        self.assertEqual(self.state["generation"], 4)

    def test_check_requires_confirmed_generation_and_recent_renewal(self):
        self.cas(self.plan("acquire"))
        self.assertEqual(self.plan("check")["action"], "stop")
        self.assertFalse(self.plan("check")["can_publish"])
        changed = self.plan("check", expected_generation=0)
        self.assertEqual(changed["action"], "stop")
        self.assertEqual(changed["reason"], "generation-changed")
        self.assertFalse(changed["can_publish"])
        inside = self.plan("check", REVIEWER_LEASE_CHECK_AGE - 1, expected_generation=1)
        self.assertEqual(inside["action"], "checked")
        self.assertTrue(inside["can_publish"])
        missed = self.plan("check", REVIEWER_LEASE_CHECK_AGE, expected_generation=1)
        self.assertEqual(missed["action"], "retry")
        self.assertEqual(missed["reason"], "renew-required")
        self.assertFalse(missed["can_publish"])
        self.cas(self.plan("renew", REVIEWER_LEASE_CHECK_AGE + 1))
        stale = self.plan("check", REVIEWER_LEASE_CHECK_AGE + 1, expected_generation=1)
        self.assertEqual(stale["action"], "stop")
        self.assertEqual(stale["reason"], "generation-changed")
        self.assertFalse(stale["can_publish"])
        self.assertTrue(self.plan("check", REVIEWER_LEASE_CHECK_AGE + 1, expected_generation=2)["can_publish"])

    def test_recoverable_timing_miss_asks_for_a_bounded_renew_not_a_stop(self):
        self.assertEqual(REVIEWER_LEASE_CHECK_AGE, 90)
        self.assertEqual(REVIEWER_LEASE_RETRY_LIMIT, 2)
        self.cas(self.plan("acquire"))
        inside = self.plan("check", REVIEWER_LEASE_CHECK_AGE - 1, expected_generation=1)
        self.assertEqual(inside["action"], "checked")
        self.assertTrue(inside["can_publish"])
        self.assertEqual(inside["recheck_by"], self.stamp(REVIEWER_LEASE_CHECK_AGE))
        for seconds in (REVIEWER_LEASE_CHECK_AGE, REVIEWER_LEASE_CHECK_AGE + 1):
            missed = self.plan("check", seconds, expected_generation=1)
            self.assertEqual(missed["action"], "retry")
            self.assertNotEqual(missed["action"], "stop")
            self.assertEqual(missed["reason"], "renew-required")
            self.assertFalse(missed["can_publish"])
            self.assertEqual(missed["retry_limit"], 2)
            self.assertNotIn("content", missed)
            self.assertNotIn("expected_sha", missed)
        renewed = self.plan("renew", REVIEWER_LEASE_CHECK_AGE + 1)
        self.assertEqual(renewed["action"], "write")
        self.assertFalse(renewed["can_publish"])
        self.cas(renewed)
        recovered = self.plan("check", REVIEWER_LEASE_CHECK_AGE + 1, expected_generation=2)
        self.assertEqual(recovered["action"], "checked")
        self.assertTrue(recovered["can_publish"])
        lost = self.plan("check", REVIEWER_LEASE_CHECK_AGE + 1, "other", "2" * 32,
                         expected_generation=2)
        self.assertEqual(lost["action"], "stop")
        self.assertEqual(lost["reason"], "not-holder")
        self.assertFalse(lost["can_publish"])
        # A generation change stays a stop even when the renew is also too old.
        both = self.plan("check", 2 * REVIEWER_LEASE_CHECK_AGE + 1, expected_generation=1)
        self.assertEqual(both["action"], "stop")
        self.assertEqual(both["reason"], "generation-changed")
        self.assertFalse(both["can_publish"])

    def test_publication_margin_includes_two_minutes_plus_clock_skew(self):
        self.cas(self.plan("acquire", ttl_seconds=180))
        check = self.plan("check", 29, expected_generation=1)
        self.assertEqual(check["action"], "checked")
        self.assertTrue(check["can_publish"])
        # The short lease binds recheck_by to the margin, not the wider age window.
        self.assertEqual(check["recheck_by"], self.stamp(30))
        self.assertLess(30, REVIEWER_LEASE_CHECK_AGE)
        missed = self.plan("check", 30, expected_generation=1)
        self.assertEqual(missed["action"], "retry")
        self.assertEqual(missed["reason"], "renew-required")
        self.assertFalse(missed["can_publish"])
        self.assertEqual(missed["retry_limit"], REVIEWER_LEASE_RETRY_LIMIT)
        expired = self.plan("check", 150, expected_generation=1)
        self.assertEqual(expired["action"], "stop")
        self.assertEqual(expired["reason"], "expired-or-uncertain")
        self.assertFalse(expired["can_publish"])

    def test_bad_ttl_is_rejected_without_changing_state(self):
        for ttl in (179, 1201, True, 1200.0, "1200", None, -1):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.plan("acquire", ttl_seconds=ttl)
        self.assertEqual(self.state["generation"], 0)

    def test_future_and_regressed_clocks_fail_closed(self):
        self.cas(self.plan("acquire", 20))
        self.assertEqual(self.plan("renew", 0)["reason"], "clock-regressed")
        regressed = self.plan("check", 0, expected_generation=1)
        self.assertEqual(regressed["action"], "stop")
        self.assertEqual(regressed["reason"], "clock-regressed")
        self.assertFalse(regressed["can_publish"])
        with self.assertRaises(ValueError):
            self.plan("acquire", -11, "event", "2" * 32)

    def test_unknown_or_malformed_state_is_never_treated_as_an_unlocked_file(self):
        good = deepcopy(self.state)
        invalid = [None, {}, [], {**good, "schema": 2}, {**good, "schema": True},
                   {**good, "generation": True}, {**good, "generation": -1},
                   {**good, "generation": REVIEWER_LEASE_MAX_GENERATION + 1},
                   {**good, "updated_at": "2026-12-04T00:00:00+00:00"},
                   {**good, "updated_at": "2026-99-04T00:00:00Z"},
                   {**good, "unknown": "value"}, {**good, "holder": {}}]
        for state in invalid:
            with self.subTest(state=state), self.assertRaises(ValueError):
                self.state = state
                self.plan("acquire")

    def test_malformed_holder_chronology_and_unbounded_ttl_are_rejected(self):
        self.cas(self.plan("acquire"))
        original = deepcopy(self.state)
        for changes in ({"expires_at": self.stamp(1201)}, {"expires_at": self.stamp(0)},
                        {"renewed_at": self.stamp(1)}, {"acquired_at": self.stamp(1)},
                        {"nonce": "not-random"}, {"run_id": ""}, {"unknown": True}):
            self.state = deepcopy(original)
            self.state["holder"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.plan("renew")

    def test_generation_cannot_wrap(self):
        self.state["generation"] = REVIEWER_LEASE_MAX_GENERATION
        with self.assertRaises(ValueError):
            self.plan("acquire")

    def test_invalid_request_or_sha_cannot_produce_write(self):
        for changes in ({"sha": None}, {"sha": "a" * 39}, {"nonce": "secret"},
                        {"run_id": "contains spaces"}, {"operation": []}, {"unexpected": True}):
            request = {"operation": "acquire", "state": self.state, "sha": self.sha,
                       "run_id": "hourly", "nonce": "1" * 32, "now": self.stamp()}
            request.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                reviewer_lease_transition(request)

    def test_stdin_adapter_rejects_ambiguous_json_and_performs_no_remote_call(self):
        for raw in ('{"operation":"seed","operation":"check","now":"' + self.stamp() + '"}',
                    '{"operation":"seed","now":NaN}', "[]", " " * 16385):
            with self.subTest(raw=raw[:80]), self.assertRaises(ValueError):
                reviewer_lease_json(raw)
        with patch("review_sweep.GitHub", side_effect=AssertionError("network access")), \
             patch("review_sweep.subprocess.check_output", side_effect=AssertionError("CLI access")):
            result = json.loads(reviewer_lease_json(json.dumps({"operation": "seed", "now": self.stamp()})))
        self.assertEqual(result["branch"], "review-control")
        self.assertEqual(result["path"], "queue/reviewer-lease.json")
        self.assertFalse(result["can_publish"])

    def test_stdin_adapter_returns_a_retryable_timing_miss_without_network(self):
        self.cas(self.plan("acquire"))
        request = {"operation": "check", "state": self.state, "sha": self.sha,
                   "run_id": "hourly", "nonce": "1" * 32,
                   "now": self.stamp(REVIEWER_LEASE_CHECK_AGE), "expected_generation": 1}
        with patch("review_sweep.GitHub", side_effect=AssertionError("network access")), \
             patch("review_sweep.subprocess.check_output", side_effect=AssertionError("CLI access")):
            result = json.loads(reviewer_lease_json(json.dumps(request)))
        self.assertEqual(result["action"], "retry")
        self.assertEqual(result["reason"], "renew-required")
        self.assertEqual(result["retry_limit"], 2)
        self.assertFalse(result["can_publish"])

    def confirmation(self):
        plan = self.plan("acquire")
        return {"state": plan["state"], "content": plan["content"],
                "expected_sha": self.blob(plan["state"]), "sha": self.blob(plan["state"]),
                "expected_ref": "c" * 40, "ref": "c" * 40, "now": self.stamp()}

    def test_confirmation_ignores_nested_key_order_without_granting_publication(self):
        request = self.confirmation()
        observed = json.loads(request["content"])
        request["state"] = dict(reversed(list(observed.items())))
        request["state"]["holder"] = dict(reversed(list(observed["holder"].items())))
        self.assertNotEqual(json.dumps(request["state"]), json.dumps(observed))
        before = deepcopy(request)
        with patch("review_sweep.GitHub", side_effect=AssertionError("network access")), \
             patch("review_sweep.subprocess.check_output", side_effect=AssertionError("CLI access")):
            self.assertEqual(reviewer_lease_confirm(request),
                             {"confirmed": True, "generation": 1, "can_publish": False})
        self.assertEqual(request, before)

    def test_confirmation_requires_both_blob_and_pinned_commit_bindings(self):
        request = self.confirmation()
        for field in ("expected_sha", "sha", "expected_ref", "ref"):
            for value in ("d" * 40, "main", "", True, None):
                with self.subTest(field=field, value=value):
                    result = reviewer_lease_confirm(dict(request, **{field: value}))
                    self.assertFalse(result["confirmed"])
                    self.assertFalse(result["can_publish"])
        historical = reviewer_lease_confirm(request)
        self.assertTrue(historical["confirmed"])
        # A successful historical read cannot confirm a different current blob.
        current = dict(request, expected_ref="d" * 40, ref="d" * 40, sha="e" * 40)
        self.assertFalse(reviewer_lease_confirm(current)["confirmed"])

    def test_confirmation_rejects_real_state_changes_and_unknown_fields(self):
        original = self.confirmation()
        states = []
        for field, value in (("generation", 2), ("schema", True), ("generation", True),
                             ("generation", 1.0), ("unknown", None), ("updated_at", self.stamp(1))):
            states.append(dict(original["state"], **{field: value}))
        for field, value in (("nonce", "2" * 32), ("run_id", "other-run"),
                             ("expires_at", self.stamp(1199)), ("renewed_at", self.stamp(1)),
                             ("acquired_at", self.stamp(-1)), ("unknown", None)):
            changed = deepcopy(original["state"])
            changed["holder"][field] = value
            states.append(changed)
        states.append({k: v for k, v in original["state"].items() if k != "updated_at"})
        for state in states:
            with self.subTest(state=state):
                result = reviewer_lease_confirm(dict(original, content=json.dumps(state)))
                self.assertFalse(result["confirmed"])
                self.assertFalse(result["can_publish"])
        # Validate both sides: Python equality alone treats True and 1 as equal.
        for field, value in (("schema", True), ("generation", True), ("generation", 1.0)):
            expected = dict(original["state"], **{field: value})
            self.assertFalse(reviewer_lease_confirm(dict(original, state=expected))["confirmed"])

    def test_confirmation_rejects_ambiguous_json_and_incomplete_requests(self):
        request = self.confirmation()
        for raw in ('{"schema":1,' + request["content"].lstrip()[1:],
                    request["content"].replace('"generation": 1', '"generation": NaN'),
                    request["content"].replace('"generation": 1', '"generation": Infinity'),
                    request["content"].replace('"holder": {', '"holder": {"nonce":"' + "2" * 32 + '",'),
                    "[]", "null", "not json", " " * 16385):
            with self.subTest(raw=raw[:80]):
                self.assertFalse(reviewer_lease_confirm(dict(request, content=raw))["confirmed"])
        for malformed in (None, {}, dict(request, unknown=True),
                          {k: v for k, v in request.items() if k != "ref"},
                          dict(request, now="2026-99-04T00:00:00Z")):
            self.assertFalse(reviewer_lease_confirm(malformed)["confirmed"])

    def test_confirmation_does_not_replace_expiry_or_own_identity_check(self):
        request = self.confirmation()
        self.cas(self.plan("acquire"))
        for seconds, actor, nonce, reason in ((1200, "hourly", "1" * 32, "expired-or-uncertain"),
                                             (0, "foreign", "1" * 32, "not-holder"),
                                             (0, "hourly", "2" * 32, "not-holder")):
            confirmation = reviewer_lease_confirm(dict(request, now=self.stamp(seconds)))
            self.assertTrue(confirmation["confirmed"])
            self.assertFalse(confirmation["can_publish"])
            result = self.plan("check", seconds, actor, nonce,
                               expected_generation=confirmation["generation"])
            self.assertEqual(result["reason"], reason)
            self.assertFalse(result["can_publish"])


class ReviewerFirstReplayTests(unittest.TestCase):
    repo = "AlexMasmej/code-du-travail"
    old, blob = "a" * 40, "b" * 40
    unit = "lot-000053193584"
    path = f"contributions/simplify/{unit}.json"

    def setUp(self):
        target = {"full_name": self.repo, "id": 10, "owner": {"id": 26338480, "login": "AlexMasmej"}}
        self.pr = {"number": 9, "state": "open", "draft": False, "changed_files": 1,
                   "body": "Closes #8", "title": "[simplify] V2", "created_at": NOW.isoformat(),
                   "user": {"id": 11, "type": "User", "login": "author"},
                   "head": {"sha": HEAD, "repo": {"id": 12, "full_name": "author/code-du-travail"}},
                   # The PR API may still report the base at opening.
                   "base": {"sha": self.old, "ref": "main", "repo": target}}
        bot = {"type": "Bot", "login": BOT}
        self.status = {"context": "orchestrateur/revue", "state": "pending", "description": FIRST_REVIEW,
                       "creator": bot, "target_url": f"https://github.com/{self.repo}/actions/runs/42#base-{self.old}"}
        self.run = {"id": 42, "status": "completed", "conclusion": "success", "repository": target,
                    "path": ".github/workflows/review.yml", "head_sha": self.old, "head_branch": "main",
                    "display_title": f"revue #9 {HEAD} {self.old}"}
        self.request = {"user": bot, "body": NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD, base="c" * 40)}
        self.compare = {"merge_base_commit": {"sha": self.old}, "status": "ahead"}
        self.responses = {"pulls/9": self.pr, "git/ref/heads/main": {"object": {"sha": BASE}},
                          f"commits/{HEAD}/statuses?per_page=100": [self.status], "actions/runs/42": self.run,
                          "issues/9/comments?per_page=100&page=1": [self.request],
                          f"compare/{self.old}...{BASE}?per_page=1": self.compare}
        self.api = Mock(spec_set=["request"])
        self.api.request.side_effect = lambda endpoint: deepcopy(self.responses[endpoint])
        self.event = {"contribution_path": self.path, "contribution_blob": self.blob, "selected": None}
        self.assignment = {"unit": self.unit, "mission": "simplify", "basis": "shorten-" + "d" * 64,
                           "status": "review", "pr": 9, "owner": "author"}
        self.result = ("pending", FIRST_REVIEW)
        self.diff = (self.path, ("blob", "100644", "e" * 40), ("blob", "100644", self.blob))
        self.changes = frozenset({"contributions/simplify/other.json"})

    def evaluate(self, api, root, pr, reviewer, *, for_merge, assignment_snapshot, event_snapshot):
        self.assertFalse(for_merge)
        self.assertEqual((pr["head"]["sha"], pr["base"]["sha"], reviewer), (HEAD, BASE, "AlexMasmej"))
        assignment_snapshot.update(self.assignment)
        event_snapshot.update(self.event)
        return self.result

    def replay(self):
        from review_sweep import replay_first_review
        with patch("review_sweep.require_clean_checkout") as clean, \
                patch("orchestrator_gate.changed_tree_paths", return_value=self.changes) as changed, \
                patch("orchestrator_gate.evaluate", side_effect=self.evaluate) as evaluate, \
                patch("verdict_proof.full_diff", return_value=self.diff) as diff:
            result = replay_first_review(self.api, Path("."), 9, HEAD, BASE, self.old)
            evaluate.assert_called_once()
            self.assertEqual(clean.call_count, 2)
            changed.assert_called_once_with(self.api, self.old, BASE)
            diff.assert_called_once_with(self.api, BASE, HEAD, self.path)
            return result

    def refuse(self):
        from validate_contribution import Invalid
        self.assertRaises(Invalid, self.replay)

    def test_replays_on_live_main_without_publishing_or_authorizing(self):
        result = self.replay()
        self.assertEqual((result["pr"], result["head"], result["base"], result["gate_base"],
                          result["contribution_blob"]), (9, HEAD, BASE, self.old, self.blob))
        self.assertEqual(result["changed_contributions"], sorted(self.changes))
        self.assertIs(result["can_publish"], False)

    def test_refuses_incomplete_tree_changed_inputs_or_same_lot(self):
        for path in (None, "corpus/units.json", "scripts/validate_contribution.py", "scripts/measure.py",
                     self.path, f"contributions/red-team/{self.unit}.json"):
            with self.subTest(path=path):
                self.changes = frozenset({path}) if path else None
                self.refuse()

    def test_requires_latest_pending_status_and_successful_run_bound_to_this_pr_and_base(self):
        for obj, change in ((self.status, {"creator": {"login": BOT, "type": "User"}}),
                            (self.status, {"state": "failure"}), (self.status, {"description": CORRECTED_REVIEW}),
                            (self.run, {"display_title": "revue #10"}), (self.run, {"head_sha": BASE}),
                            (self.run, {"conclusion": "failure"}), (self.run, {"path": "other.yml"}),
                            (self.compare, {"status": "diverged"}), (self.request, {"body": NATIVE_REQUEST})):
            with self.subTest(change=change), patch.dict(obj, change):
                self.refuse()

    def test_declines_changed_head_or_base_and_ineligible_pr(self):
        for obj, change in ((self.pr["head"], {"sha": "f" * 40}), (self.pr, {"draft": True}),
                            (self.pr, {"state": "closed"}), (self.pr["base"], {"ref": "other"}),
                            (self.responses["git/ref/heads/main"]["object"], {"sha": "f" * 40}),
                            (self.pr["user"], {"id": 26338480, "login": "AlexMasmej"})):
            with self.subTest(change=change), patch.dict(obj, change):
                self.refuse()

    def test_pending_after_stale_acceptance_is_not_a_first_review(self):
        self.event["selected"] = ({"id": 7}, HEAD, self.old, "accepter")
        self.refuse()

    def test_no_replay_after_changed_assignment_blob_or_technical_result(self):
        for obj, change in ((self.assignment, {"basis": "initial"}), (self.assignment, {"mission": "red-team"}),
                            (self.event, {"contribution_blob": "f" * 40})):
            with self.subTest(change=change), patch.dict(obj, change):
                self.refuse()
        for result in (("pending", CORRECTED_REVIEW), ("failure", "refused"), ("success", FIRST_REVIEW)):
            with self.subTest(result=result):
                self.result = result
                self.refuse()

    def test_refuses_verdict_in_fresh_history(self):
        self.responses["issues/9/comments?per_page=100&page=1"].append({
            "user": {"login": "AlexMasmej"}, "body": f"/orchestrateur corriger {HEAD} {BASE}\nMotif."})
        self.refuse()

    def test_refuses_changed_assignment_ticket_after_evaluation(self):
        evaluate = self.evaluate

        def mutate(*args, **kwargs):
            result = evaluate(*args, **kwargs)
            self.pr["body"] = "Closes #12"
            return result

        self.evaluate = mutate
        self.refuse()


class ReviewerVerdictPreflightTests(unittest.TestCase):
    def setUp(self):
        self.contribution = {"mission": "cross-check", "sources": [
            {"article_id": "LEGIARTI1"}, {"article_id": "LEGIARTI2"}]}
        self.body = (f"/orchestrateur accepter {HEAD} {BASE}\n"
                     "Cas indépendant : faits distincts et vérifiés sur les deux lots.\n"
                     "Issue selon les sources : LEGIARTI1 et LEGIARTI2 produisent la même issue.\n"
                     "Issue selon la proposition : même résultat pour ces faits précis.")

    def preflight(self, body=None, contribution=None, **changes):
        return reviewer_verdict_preflight(self.body if body is None else body,
            self.contribution if contribution is None else contribution,
            head=changes.get("head", HEAD), base=changes.get("base", BASE))

    def test_cross_check_1406_requires_exact_source_line_and_every_identifier(self):
        self.assertTrue(self.preflight()["valid"])
        malformed = [self.body.replace("Issue selon les sources : ", "Sources : "),
                     self.body.replace("LEGIARTI2", "article 2"),
                     self.body.replace("LEGIARTI2", "article 2") + "\nLEGIARTI2 cité ailleurs.",
                     self.body.replace("Cas indépendant : ", "Mon cas : "),
                     self.body.replace("Issue selon la proposition : ", "Proposition : ")]
        for body in malformed:
            with self.subTest(body=body):
                result = self.preflight(body)
                self.assertFalse(result["valid"])
                self.assertEqual(result["reason"], "invalid-verdict-format")
                self.assertFalse(result["can_publish"])

    def test_preflight_rejects_malformed_corriger_even_when_gate_falls_back_to_it(self):
        from orchestrator_gate import verdict
        for decision in ("accepter", "corriger", "hors-mandat"):
            for reasons in ("Bref.", "<!-- " + "x" * 80 + " -->",
                            "<!-- debut-revue:2026-12-07T10:00:00Z -->"):
                body = f"/orchestrateur {decision} {HEAD} {BASE}\n{reasons}"
                with self.subTest(decision=decision, reasons=reasons):
                    self.assertEqual(verdict([{"user": {"login": "r"}, "body": body}],
                                             "r", HEAD, BASE), "corriger")
                    result = self.preflight(body)
                    self.assertFalse(result["valid"])
                    self.assertEqual(result["reason"], "insufficient-reasons")

    def test_preflight_keeps_single_verdict_parser_behavior_without_authority(self):
        before = deepcopy(self.contribution)
        for mission in ("simplify", "red-team", "cross-check"):
            for decision in ("accepter", "corriger", "hors-mandat"):
                contribution = dict(self.contribution, mission=mission)
                with self.subTest(mission=mission, decision=decision), \
                     patch("review_sweep.GitHub", side_effect=AssertionError("network access")), \
                     patch("review_sweep.subprocess.check_output", side_effect=AssertionError("CLI access")):
                    result = self.preflight(self.body.replace("accepter", decision), contribution)
                    self.assertEqual(result, {"valid": True, "decision": decision,
                                              "reason": None, "can_publish": False})
        self.assertEqual(self.contribution, before)
        # Ordinary reviews retain the gate's existing rationale-only format.
        body = f"/orchestrateur accepter {HEAD} {BASE}\n" + "Motif juridique développé. " * 3
        self.assertTrue(self.preflight(body, {"mission": "simplify"})["valid"])

    def test_preflight_requires_actual_pair_and_cross_check_sources(self):
        for field in ("head", "base"):
            for value in ("c" * 40, "main", None, True):
                self.assertFalse(self.preflight(**{field: value})["valid"])
        for body in ("", self.body.replace("/orchestrateur", "/autre"),
                     "Citation du verdict :\n" + self.body):
            self.assertFalse(self.preflight(body)["valid"])
        for contribution in ({}, {"mission": "unknown"}, {"mission": "cross-check"},
                             {"mission": "cross-check", "sources": []},
                             {"mission": "cross-check", "sources": [{}]},
                             {"mission": "cross-check", "sources": [{"article_id": True}]},
                             {"mission": "cross-check", "sources": [{"article_id": "LEGIARTI1"}] * 2},
                             {"mission": "cross-check", "sources": [{"article_id": "LEGIARTI3"}]}):
            self.assertFalse(self.preflight(contribution=contribution)["valid"])


def item(number=1, state="PENDING", age=15):
    return {"number": number, "isDraft": False, "headRefOid": HEAD, "baseRefOid": BASE,
            "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
            "commits": {"nodes": [{"commit": {"oid": HEAD, "status": {"context": {
                "targetUrl": f"https://github.com/o/r/actions/runs/1#base-{BASE}",
                "state": state, "updatedAt": (NOW - timedelta(minutes=age)).isoformat(),
                "description": FIRST_REVIEW,
                "creator": {"login": "github-actions", "__typename": "Bot"}}}}}]}}


def comment(login, body, minutes=0):
    stamp = (NOW - timedelta(minutes=minutes)).isoformat()
    return {"user": {"login": login}, "body": body, "created_at": stamp, "updated_at": stamp}


class ReviewSweepTests(unittest.TestCase):
    def critical_fixture(self, *, owner=False, remaining=125):
        row = dict(item(9, state="SUCCESS"), state="OPEN", baseRefName="main",
                   title="[ADMIN] Entretien" if owner else "Fiche juridique", changedFiles=1)
        gate = row["commits"]["nodes"][0]["commit"]["status"]["context"]
        gate.update(updatedAt=(NOW + timedelta(seconds=1)).isoformat())
        if owner:
            gate["description"] = OWNER_APPROVED
        else:
            row["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
                "body": f"/orchestrateur accepter {HEAD} {BASE}\nLe seuil et toutes ses exceptions sont conservés dans le cas indépendant.",
                "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
        run = {"id": 1, "repository": {"full_name": "o/r"}, "head_sha": BASE, "head_branch": "main",
               "path": ".github/workflows/review.yml", "display_title": f"revue #9 {HEAD} {BASE}",
               "status": "completed", "conclusion": "success"}
        api, writes = Mock(), []
        api._last_headers = {"X-RateLimit-Remaining": str(remaining)}
        def preflight():
            if remaining <= api.reserve:
                raise GitHubRateLimit("Réserve GitHub atteinte (core).",
                                      {"X-RateLimit-Reset": str(int(NOW.timestamp()) + 3600)})
        def query(text, variables):
            self.assertEqual(variables["number"], 9)  # No recent/fair queue query in the admission band.
            return {"data": {"repository": {"pullRequest": row}}}
        def request(endpoint, payload=None):
            if payload is not None:
                self.assertEqual(endpoint, "actions/workflows/merge-approved.yml/dispatches")
                writes.append((endpoint, payload))
                return
            if endpoint == "git/ref/heads/main":
                return {"object": {"sha": BASE}}
            if endpoint == "actions/runs/1":
                return dict(run)
            if endpoint == "pulls/9":
                return {"state": "open", "draft": False, "head": {"sha": HEAD, "repo": {"full_name": "o/r"}},
                        "base": {"ref": "main", "sha": BASE}, "title": row["title"],
                        "user": {"login": "owner"}, "changed_files": 1}
            self.fail(endpoint)
        api.quota_preflight.side_effect = preflight
        api.graphql.side_effect = query
        api.request.side_effect = request
        return api, row, run, writes

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_future_background_or_hard_unknown_backoff_never_spends_admission_budget(self, tick):
        for kind, target in (("soft", None), ("hard", (9, HEAD, BASE)), (None, (9, HEAD, BASE))):
            with self.subTest(kind=kind, target=target), tempfile.TemporaryDirectory() as folder:
                api, row, run, writes = self.critical_fixture()
                state = {"retry_at": NOW.timestamp() + 7200, "cursor": "17", "dispatches": {}}
                if kind is not None:
                    state["retry_kind"] = kind
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(state))
                self.assertEqual(reconcile(api, "o/r", "main", "owner", path, [], target=target), ["quota"])
                self.assertEqual(json.loads(path.read_text()), state)
                api.quota_preflight.assert_not_called()
                api.request.assert_not_called()
                api.graphql.assert_not_called()

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    @patch("review_sweep.datetime", wraps=datetime)
    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route")
    @patch("review_sweep.candidates", side_effect=AssertionError("background scan during backoff"))
    def test_soft_backoff_admits_only_current_trusted_accepted_pair_and_deduplicates_worker(self, rows, route, website, clock, tick):
        clock.now.return_value = NOW
        for owner in (False, True):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as folder:
                api, row, run, writes = self.critical_fixture(owner=owner)
                route.return_value = "owner" if owner else None
                path = Path(folder) / "state.json"
                state = {"retry_at": NOW.timestamp() + 7200, "retry_kind": "soft", "cursor": "17",
                         "recent": {"13": ["unchanged"]}, "dispatches": {}}
                path.write_text(json.dumps(state))
                for _ in range(2):
                    self.assertEqual(reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, BASE)), [])
                updated = json.loads(path.read_text())
                self.assertEqual(updated["retry_at"], state["retry_at"])
                self.assertEqual(updated["retry_kind"], "soft")
                self.assertEqual(updated["cursor"], "17")
                self.assertEqual(updated["recent"], state["recent"])
                self.assertIn("merge-approved.yml:9", updated["dispatches"])
                self.assertEqual(api.reserve, 100)
                self.assertEqual(api.quota_preflight.call_count, 2)
                self.assertEqual(writes, [("actions/workflows/merge-approved.yml/dispatches",
                                          {"ref": "main", "inputs": {"pr": "9", "head": HEAD, "base": BASE}})])
                rows.assert_not_called()

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    @patch("review_sweep.datetime", wraps=datetime)
    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route", return_value=None)
    def test_soft_admission_rejects_stale_untrusted_unbound_or_revoked_target(self, route, website, clock, tick):
        clock.now.return_value = NOW
        for change in ("head", "base", "creator", "actor-type", "gate-base", "run", "revoked"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                api, row, run, writes = self.critical_fixture()
                expected_base = BASE
                gate = row["commits"]["nodes"][0]["commit"]["status"]["context"]
                if change == "head":
                    row["headRefOid"] = "f" * 40
                elif change == "base":
                    expected_base = "f" * 40
                elif change == "creator":
                    gate["creator"]["login"] = "other"
                elif change == "actor-type":
                    gate["creator"] = {"login": BOT, "__typename": "User"}
                elif change == "gate-base":
                    gate["targetUrl"] = f"https://github.com/o/r/actions/runs/1#base-{'f' * 40}"
                elif change == "run":
                    run["display_title"] = "revue #99"
                else:
                    row["comments"]["nodes"].append({"author": {"login": "OWNER", "__typename": "User"},
                        "body": f"/orchestrateur corriger {HEAD} {BASE}\nL’exception décisive omise retire le verdict favorable précédent.",
                        "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()})
                path = Path(folder) / "state.json"
                path.write_text(json.dumps({"retry_at": NOW.timestamp() + 7200, "retry_kind": "soft", "cursor": "17"}))
                reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, expected_base))
                self.assertEqual(writes, [])
                self.assertEqual(json.loads(path.read_text())["cursor"], "17")

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_critical_budget_floor_never_erases_later_retry_or_dispatches(self, tick):
        for remaining in (0, 100):
            with self.subTest(remaining=remaining), tempfile.TemporaryDirectory() as folder:
                api, row, run, writes = self.critical_fixture(remaining=remaining)
                path = Path(folder) / "state.json"
                deadline = NOW.timestamp() + 7200
                path.write_text(json.dumps({"retry_at": deadline, "retry_kind": "soft", "cursor": "17"}))
                with self.assertRaises(GitHubRateLimit):
                    reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, BASE))
                updated = json.loads(path.read_text())
                self.assertEqual(updated["retry_at"], deadline)
                self.assertEqual(updated["retry_kind"], "hard" if remaining == 0 else "soft")
                self.assertEqual(updated["cursor"], "17")
                api.request.assert_not_called()
                api.graphql.assert_not_called()
                self.assertEqual(writes, [])

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_provider_delay_wins_over_soft_marker_and_remains_closed_with_high_primary_budget(self, tick):
        api, row, run, writes = self.critical_fixture(remaining=1000)
        api._last_headers = {"rEtRy-AfTeR": "30"}
        error = GitHubRateLimit("Réserve GitHub atteinte (core).", {"Retry-After": "30"})
        api.quota_preflight.side_effect = error
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            deadline = NOW.timestamp() + 7200
            path.write_text(json.dumps({"retry_at": deadline, "retry_kind": "soft", "cursor": "17"}))
            with self.assertRaises(GitHubRateLimit):
                reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, BASE))
            self.assertEqual(json.loads(path.read_text())["retry_at"], deadline)
            self.assertEqual(json.loads(path.read_text())["retry_kind"], "hard")
            api.reset_mock()
            api.quota_preflight.side_effect = None  # Even a now-healthy primary pool cannot ignore Retry-After.
            self.assertEqual(reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, BASE)), ["quota"])
            api.quota_preflight.assert_not_called()
            api.request.assert_not_called()
        self.assertEqual(writes, [])

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_only_local_reserve_literals_are_soft_and_zero_or_retry_after_are_hard(self, tick):
        api = Mock()
        api._last_headers = {}
        for reason in ("Réserve GitHub atteinte (core).", "Réserve GitHub atteinte (graphql).", "Réserve GitHub atteinte."):
            self.assertEqual(quota_kind(api, GitHubRateLimit(reason, {})), "soft")
        for reason in ("Quota GitHub atteint (GraphQL).", "Quota GitHub atteint sur API (HTTP 429).", "quota"):
            self.assertEqual(quota_kind(api, GitHubRateLimit(reason, {})), "hard")
        for headers in ({"Retry-After": "60"}, {"X-RateLimit-Remaining": "0"}):
            api._last_headers = headers
            self.assertEqual(quota_kind(api, GitHubRateLimit("Réserve GitHub atteinte.", {})), "hard")

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    @patch("review_sweep.datetime", wraps=datetime)
    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route", return_value=None)
    @patch("review_sweep.time.sleep")
    def test_critical_gate_waits_once_only_for_genuine_finishing_run_and_rechecks_pair(self, pause, route, website, clock, tick):
        clock.now.return_value = NOW
        for scenario in ("finishes", "still-running", "fails", "stale-head", "unbound", "already-failed"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as folder:
                pause.reset_mock()
                api, row, run, writes = self.critical_fixture()
                run.update(status="in_progress", conclusion=None)
                changed_head = False
                original = api.request.side_effect
                def request(endpoint, payload=None):
                    result = original(endpoint, payload)
                    if endpoint == "pulls/9" and changed_head:
                        result["head"]["sha"] = "f" * 40
                    return result
                api.request.side_effect = request
                def finish(delay):
                    nonlocal changed_head
                    if scenario != "still-running":
                        run.update(status="completed", conclusion="failure" if scenario == "fails" else "success")
                    changed_head = scenario == "stale-head"
                pause.side_effect = finish
                if scenario == "unbound":
                    run["display_title"] = "revue #99"
                elif scenario == "already-failed":
                    run.update(status="completed", conclusion="failure")
                path = Path(folder) / "state.json"
                path.write_text(json.dumps({"retry_at": NOW.timestamp() + 7200, "retry_kind": "soft"}))
                reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, BASE))
                if scenario in ("unbound", "already-failed"):
                    pause.assert_not_called()
                else:
                    pause.assert_called_once_with(8)
                self.assertEqual(len(writes), 1 if scenario == "finishes" else 0)
                self.assertTrue(all(endpoint == "actions/workflows/merge-approved.yml/dispatches" for endpoint, _ in writes))

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route", return_value="owner")
    def test_critical_owner_gate_losing_binding_never_spends_reserve_on_repair(self, route, website, tick):
        api, row, run, writes = self.critical_fixture(owner=True)
        original, reads = api.request.side_effect, 0
        def request(endpoint, payload=None):
            nonlocal reads
            if endpoint == "actions/runs/1":
                reads += 1
                if reads == 2:
                    run["display_title"] = "revue #99"
            return original(endpoint, payload)
        api.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({"retry_at": NOW.timestamp() + 7200, "retry_kind": "soft"}))
            reconcile(api, "o/r", "main", "owner", path, [], target=(9, HEAD, BASE))
        self.assertEqual(reads, 2)
        self.assertEqual(writes, [])

    @staticmethod
    def recovery_event():
        repository = {"id": 9, "full_name": "o/r", "default_branch": "main"}
        workflow = {"name": "Orchestrateur des contributions", "path": ".github/workflows/review.yml", "id": 12}
        return {"action": "completed", "repository": repository, "workflow": workflow, "workflow_run": {
                    "name": "revue #signal", "path": workflow["path"], "workflow_id": workflow["id"],
                    "event": "workflow_run", "status": "completed", "conclusion": "success",
                    "head_branch": "main", "head_repository": dict(repository), "repository": dict(repository)},
                "inputs": {"pr": "999", "head": HEAD, "base": BASE},
                "artifacts": [{"name": "untrusted-checkpoint", "cursor": "skip-the-queue"}]}

    @patch("review_sweep.reconcile")
    def test_direct_gate_completion_relays_empty_inputs_on_trusted_main_and_never_touches_checkpoint(self, inspect):
        api, entries = Mock(), []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text('{"cursor":"previous","retry_at":123}')
            before = path.read_bytes()
            self.assertEqual(run_event(api, "o/r", "main", "owner", path, entries,
                                       "workflow_run", self.recovery_event()), [])
            self.assertEqual(path.read_bytes(), before)
        api.request.assert_called_once_with("actions/workflows/review-sweep.yml/dispatches",
                                            {"ref": "main", "inputs": {}})
        api.graphql.assert_not_called()
        api.quota_preflight.assert_called_once_with()
        self.assertEqual(api.reserve, 150)
        inspect.assert_not_called()
        self.assertIn("inspection persistante demandée", entries[0])

    @patch("review_sweep.reconcile")
    def test_successful_direct_gate_spends_no_quota_on_a_second_inspection(self, inspect):
        api, entries = Mock(), []
        event = self.recovery_event()
        event["workflow_run"]["id"] = 9761
        self.assertEqual(run_event(api, "o/r", "main", "owner", None, entries,
                                   "workflow_run", event), [])
        self.assertEqual(api.mock_calls, [])
        inspect.assert_not_called()
        self.assertIn("pas de réveil général en double", entries[0])

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    @patch("review_sweep.reconcile")
    def test_relay_respects_either_quota_floor_before_any_paid_request_or_dispatch(self, inspect, tick):
        deadline = int(NOW.timestamp()) + 3600
        for pool, remaining in (("core", 0), ("core", 145), ("core", 150), ("graphql", 145)):
            with self.subTest(pool=pool, remaining=remaining):
                resources = {name: {"remaining": 5000, "reset": deadline} for name in ("core", "graphql")}
                resources[pool]["remaining"] = remaining
                api, entries = GitHub("o/r", "unused"), []
                api._send = Mock(return_value={"resources": resources})
                with self.assertRaises(GitHubRateLimit) as stopped:
                    run_event(api, "o/r", "main", "owner", None, entries,
                              "workflow_run", self.recovery_event())
                self.assertEqual(stopped.exception.retry_at, deadline)
                self.assertEqual(api.reserve, 150)
                api._send.assert_called_once_with("https://api.github.com/rate_limit", None, "GET", "rate_limit")
                self.assertEqual(entries, [])  # No false success or consumed wake is recorded.
        inspect.assert_not_called()

    @patch("review_sweep.reconcile")
    def test_relay_rejects_foreign_or_unverifiable_repository_before_dispatch(self, inspect):
        for change in ("event-repo", "source-repo", "source-id", "default-branch", "missing-source", "wrong-workflow",
                       "head-branch", "fork-id", "fork-repo", "missing-head-repo"):
            with self.subTest(change=change):
                event, api = self.recovery_event(), Mock()
                if change == "event-repo":
                    event["repository"]["full_name"] = "foreign/repo"
                elif change == "source-repo":
                    event["workflow_run"]["repository"]["full_name"] = "foreign/repo"
                elif change == "source-id":
                    event["workflow_run"]["repository"]["id"] = 42
                elif change == "default-branch":
                    event["repository"]["default_branch"] = "candidate"
                elif change == "missing-source":
                    del event["workflow_run"]["repository"]
                elif change == "head-branch":
                    event["workflow_run"]["head_branch"] = "candidate"
                elif change == "fork-id":
                    event["workflow_run"]["head_repository"]["id"] = 42
                elif change == "fork-repo":
                    event["workflow_run"]["head_repository"]["full_name"] = "foreign/repo"
                elif change == "missing-head-repo":
                    del event["workflow_run"]["head_repository"]
                else:
                    event["workflow_run"]["path"] = ".github/workflows/review-sweep.yml"
                with self.assertRaises(ValueError):
                    run_event(api, "o/r", "main", "owner", None, [], "workflow_run", event)
                api.request.assert_not_called()
                api.quota_preflight.assert_not_called()
        inspect.assert_not_called()

    def test_relay_still_advances_recovery_after_unsuccessful_or_skipped_direct_gate(self):
        for conclusion in ("failure", "skipped", "cancelled", "timed_out", "action_required"):
            with self.subTest(conclusion=conclusion):
                api, event = Mock(), self.recovery_event()
                event["workflow_run"].update(id=9761, conclusion=conclusion)
                self.assertEqual(run_event(api, "o/r", "main", "owner", None, [], "workflow_run", event), [])
                api.request.assert_called_once_with("actions/workflows/review-sweep.yml/dispatches",
                                                    {"ref": "main", "inputs": {}})

    @patch("review_sweep.reconcile", return_value=[])
    def test_write_capable_inspection_never_relays_itself_or_its_exact_pair(self, inspect):
        api, path = Mock(), Path("unused-checkpoint")
        for event_name, event, expected in (
                ("workflow_dispatch", {"inputs": {}}, None),
                ("workflow_dispatch", {"inputs": {"pr": "9", "head": HEAD, "base": BASE}}, (9, HEAD, BASE)),
                ("push", {}, None), ("schedule", {}, None)):
            with self.subTest(event_name=event_name, target=expected):
                self.assertEqual(run_event(api, "o/r", "main", "owner", path, [], event_name, event), [])
                self.assertEqual(inspect.call_args.kwargs, {"target": expected, "broad_wake": event_name == "workflow_dispatch" and expected is None})
        api.request.assert_not_called()

    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route", return_value=None)
    @patch("review_sweep.datetime", wraps=datetime)
    def test_relayed_dispatches_persist_cursor_and_make_fair_bounded_progress(self, clock, classify, website):
        clock.now.return_value = NOW
        scans, writes = [], []
        def page(numbers, more=False):
            rows = []
            for number in numbers:
                row = dict(item(number), updatedAt=NOW.isoformat())
                row["comments"]["nodes"] = [{"author": {"login": BOT, "__typename": "User"},
                    "body": NATIVE_REQUEST + "\n\n" + MARKER.format(head=HEAD, base=BASE),
                    "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
                rows.append({"cursor": str(number), "node": row})
            return {"data": {"repository": {"pullRequests": {
                "edges": rows, "pageInfo": {"hasNextPage": more}}}}}
        def graphql(query, variables):
            if variables["order"]["field"] == "UPDATED_AT":
                return page([])
            scans.append(variables["after"])
            return page([1, 2], more=True) if variables["after"] is None else page([3, 4])
        def request(endpoint, payload=None):
            if payload:
                writes.append((endpoint, payload))
                return None
            self.assertEqual(endpoint, "git/ref/heads/main")
            return {"object": {"sha": BASE}}
        api = Mock()
        api.graphql.side_effect = graphql
        api.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            for tick, expected_cursor in enumerate(("2", None)):
                run_event(api, "o/r", "main", "owner", None, [], "workflow_run", self.recovery_event())
                entries = []
                with patch("review_sweep.time.time", return_value=NOW.timestamp() + 61*tick):
                    self.assertEqual(run_event(api, "o/r", "main", "owner", path, entries,
                                               "workflow_dispatch", {"inputs": {}}), [])
                self.assertEqual(json.loads(path.read_text())["cursor"], expected_cursor)
                self.assertIn("2 PR ouvertes examinées", entries[0])
        self.assertEqual(scans, [None, "2"])
        self.assertEqual(writes, [("actions/workflows/review-sweep.yml/dispatches",
                                  {"ref": "main", "inputs": {}})] * 2)
        self.assertEqual(api.reserve, 150)
        self.assertEqual(api.quota_preflight.call_count, 4)  # Both relays and their inspections check the free endpoint.

    def filing_event(self):
        repo = {"id": 1483092486, "full_name": "AlexMasmej/code-du-travail", "default_branch": "main"}
        return {"number": 9, "action": "synchronize", "repository": repo, "sender": {"id": 19},
                "pull_request": {"number": 9, "draft": False, "head": {"sha": HEAD, "repo": FORK},
                                 "base": {"sha": "c"*40, "ref": "main", "repo": repo}}}

    def test_filing_signal_checks_complete_live_metadata_before_exporting_any_target(self):
        event = self.filing_event()
        repo = event["repository"]
        row = admission_fixture(source=FORK)[0]
        row["headRepository"]["databaseId"] = FORK["id"]
        api = Mock()
        live = {"databaseId": repo["id"], "ref": {"target": {"oid": BASE}}, "pullRequest": row}
        api.graphql.return_value = {"data": {"repository": live}}
        def signal(e=event):
            return filing_signal(api, repo["full_name"], "main", e)
        self.assertEqual(signal(), (9, HEAD, BASE))  # The opening base is stale.
        for change in ({"changedFiles": 2}, {"changedFiles": None}, {"changedFiles": True},
                       {"headRefOid": "b"*40}, {"headRepository": None}, {"isDraft": True},
                       {"files": {"nodes": row["files"]["nodes"], "pageInfo": {"hasNextPage": True}}},
                       {"files": {"nodes": [], "pageInfo": {"hasNextPage": False}}}):
            with self.subTest(change=change):
                live["pullRequest"] = dict(row, **change)
                self.assertIsNone(signal())
        for path, status in ((".github/workflows/review.yml", "MODIFIED"), ("scripts/x.py", "ADDED"),
                             ("contributions/cross-check/x.json", "RENAMED"),
                             ("contributions/cross-check/x.json", "DELETED")):
            live["pullRequest"] = dict(row, files={"pageInfo": {"hasNextPage": False},
                                      "nodes": [{"path": path, "changeType": status}]})
            self.assertIsNone(signal())
        api.reset_mock()
        self.assertIsNone(signal(dict(event, sender={"id": 41898282})))
        api.graphql.assert_not_called()
        api.request.assert_not_called()

    def test_read_only_signal_entry_point_exports_only_the_validated_pair(self):
        event = self.filing_event()
        row = admission_fixture(source=FORK)[0]
        row["headRepository"]["databaseId"] = FORK["id"]
        api = Mock()
        api.graphql.return_value = {"data": {"repository": {"databaseId": event["repository"]["id"],
            "ref": {"target": {"oid": BASE}}, "pullRequest": row}}}
        with tempfile.TemporaryDirectory() as folder:
            event_path, outputs = Path(folder)/"event", Path(folder)/"outputs"
            event_path.write_text(json.dumps(event))
            with (patch.dict(os.environ, GH_TOKEN="unused", GITHUB_REPOSITORY=event["repository"]["full_name"],
                             GITHUB_EVENT_NAME="pull_request_target", DEFAULT_BRANCH="main",
                             GITHUB_EVENT_PATH=str(event_path), GITHUB_OUTPUT=str(outputs)),
                  patch("orchestrator_gate.GitHub", return_value=api),
                  patch.object(sys, "argv", ["review_sweep", "--filing-signal"]), self.assertRaises(SystemExit) as exit):
                runpy.run_module("review_sweep", run_name="__main__")
            self.assertEqual(exit.exception.code, 0)
            self.assertEqual(outputs.read_text(), f"pr=9\nhead={HEAD}\nbase={BASE}\n")
        api.request.assert_not_called()

    def test_deferred_filing_rechecks_its_scope_before_sweeping_or_dispatching(self):
        api = Mock()
        row = admission_fixture(source=FORK)[0]
        api.request.return_value = {"object": {"sha": BASE}}
        api.graphql.return_value = {"data": {"repository": {"pullRequest": dict(row, changedFiles=2)}}}
        inputs = {"mode": "filing", "pr": "9", "head": HEAD, "base": BASE}
        with tempfile.TemporaryDirectory() as folder, patch("review_sweep.sweep") as inspect:
            self.assertEqual(run_event(api, "o/r", "main", "owner", Path(folder)/"checkpoint", [],
                                       "workflow_dispatch", {"inputs": inputs}), [])
        inspect.assert_not_called()
        api.request.assert_called_once_with("git/ref/heads/main")

    def test_legal_files_reach_the_existing_trusted_workflow_run_gate(self):
        workflows = Path(__file__).resolve().parents[1]/".github/workflows"
        worker = (workflows/"review-sweep.yml").read_text()
        candidate = (workflows/"pr-signal.yml").read_text()
        gate = (workflows/"review.yml").read_text()
        trigger = candidate.split("\npermissions:")[0]
        jobs = candidate.split("\njobs:\n", 1)[1]
        self.assertTrue(jobs.startswith("  signal:\n"))
        self.assertIn("\n  pull_request:\n", trigger)
        self.assertNotIn("paths:", trigger)
        self.assertNotIn("paths-ignore:", trigger)
        self.assertIn("synchronize", trigger)
        self.assertIn("permissions: {}", candidate)
        self.assertNotIn("uses:", jobs)
        self.assertNotIn("GH_TOKEN", jobs)
        self.assertNotIn("tests-projet:", candidate)
        self.assertNotIn("github.event.pull_request.head.sha", candidate)
        self.assertNotIn("actions/checkout@", candidate)
        self.assertNotIn("pull_request_target:", worker)
        self.assertNotIn("filing-wake:", worker)
        self.assertNotIn("pull_request_target:", candidate)
        self.assertIn('workflows: ["Signal de contribution", "Contrôles techniques du mainteneur"]', gate)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", gate)
        self.assertIn("ref: ${{ github.sha }}", gate)
        self.assertNotIn("github.event.pull_request.head.sha", gate)
        self.assertNotIn("actions/download-artifact", gate)
        self.assertIn('workflows: ["Orchestrateur des contributions"]', worker)
        self.assertIn('["schedule","push","workflow_dispatch"]', worker.split("\n  inspect:\n")[1])

    def test_post_sync_and_background_share_gate_admission_in_both_orders(self):
        for modes in (("recheck", None), (None, "recheck"), ("filing", "recheck", None),
                      (None, "recheck", "filing"), ("filing", "filing")):
            with self.subTest(modes=modes), tempfile.TemporaryDirectory() as folder:
                row, status, history, writes, _, update = self.carry_scenario()
                status["targetUrl"] = ""
                row.update(state="OPEN", baseRefName="main", updatedAt=NOW.isoformat())
                row["files"] = admission_fixture(source=FORK)[0]["files"]
                row["headRepository"] = {"nameWithOwner": FORK["full_name"]}
                page = {"edges": [{"node": row, "cursor": "9"}], "pageInfo": {"hasNextPage": False}}
                api = Mock()
                def query(_, variables):
                    data = {"pullRequest": row} if "number" in variables else {"pullRequests": page}
                    return {"data": {"repository": data}}
                def request(endpoint, payload=None):
                    if payload:
                        writes.append(endpoint)
                        return
                    if endpoint == "git/ref/heads/main":
                        return {"object": {"sha": BASE}}
                    self.assertEqual(endpoint, "pulls/9")
                    return {"state": "open", "draft": False, "title": row["title"], "head": {"sha": HEAD},
                            "base": {"ref": "main", "sha": BASE}}
                api.request.side_effect = request
                api.graphql.side_effect = query
                checkpoint = Path(folder) / "state.json"
                def inspect(mode):
                    inputs = {"mode": mode, "pr": "9", "head": HEAD, "base": BASE} if mode else {}
                    with patch("review_sweep.owner_website_change", return_value=False), patch(
                            "review_sweep.project_admin_route", return_value=None):
                        return run_event(api, "o/r", "main", "owner", checkpoint, [], "workflow_dispatch",
                                         {"inputs": inputs})
                for mode in modes:
                    self.assertEqual(inspect(mode), [])
                self.assertEqual(writes, ["actions/workflows/review.yml/dispatches"])
                history[-1]["body"] += " Le motif de la décision a changé."
                update()
                self.assertEqual(inspect("recheck"), [])
                self.assertEqual(writes, ["actions/workflows/review.yml/dispatches"] * 2)

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_heartbeat_only_runs_overdue_work_and_honors_quota(self, tick):
        with tempfile.TemporaryDirectory() as folder:
            checkpoint = Path(folder) / "state.json"
            api = Mock()
            api.request.return_value = {"object": {"sha": BASE}}
            api.graphql.return_value = {"data": {"repository": {"pullRequests": {
                "edges": [], "pageInfo": {"hasNextPage": False}}}}}
            def beat():
                return run_event(api, "o/r", "main", "owner", checkpoint, [], "workflow_dispatch",
                                 {"inputs": {"mode": "heartbeat"}})
            self.assertEqual(beat(), [])
            self.assertEqual(api.graphql.call_count, 2)
            api.reset_mock()
            self.assertEqual(beat(), [])
            api.quota_preflight.assert_not_called()
            tick.return_value += 299
            self.assertEqual(beat(), [])
            api.quota_preflight.assert_not_called()
            tick.return_value += 1
            self.assertEqual(beat(), [])
            self.assertEqual(api.graphql.call_count, 2)
            api.reset_mock()
            # A simultaneous signal admitted after this pass sees its checkpoint.
            self.assertEqual(beat(), [])
            api.quota_preflight.assert_not_called()
            tick.return_value += 300
            state = json.loads(checkpoint.read_text())
            state.update(retry_at=tick.return_value + 30, retry_kind="soft")
            checkpoint.write_text(json.dumps(state))
            self.assertEqual(beat(), ["quota"])
            api.quota_preflight.assert_not_called()
            tick.return_value += 31
            self.assertEqual(beat(), [])
            self.assertEqual(api.graphql.call_count, 2)
            self.assertEqual(json.loads(checkpoint.read_text())["last_inspection_at"], tick.return_value)

    def test_clock_metadata_preserves_quota_and_omits_private_fields(self):
        from review_sweep import checkpoint_suffix
        self.assertEqual(checkpoint_suffix({"last_inspection_at": 900.1, "retry_at": 1500.2,
                                            "cursor": "private"}), "-clock1-901-1501")
        self.assertEqual(checkpoint_suffix({}), "-clock1-0-0")
        for value in (True, "100", -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                checkpoint_suffix({"retry_at": value})

    def test_periodic_signal_and_sync_use_one_existing_inspector(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        post_sync = (workflows / "merge-approved.yml").read_text().split("  recheck:")[1].split("  publish:")[0]
        self.assertIn("workflows/review-sweep.yml/dispatches", post_sync)
        self.assertIn("inputs[mode]=recheck", post_sync)
        self.assertNotIn("workflows/review.yml/dispatches", post_sync)
        clock = (workflows / "dispatch.yml").read_text().split("  heartbeat:")[1].split("  reconcile:")[0]
        for guard in ("github.event.action == 'edited'", "github.event.issue.id == 6804947235",
                      "github.event.repository.id == 1483092486", "github.event.sender.id == 26338480"):
            self.assertIn(guard, clock)
        self.assertIn("-f mode=heartbeat", clock)
        self.assertNotIn("checkout@", clock)

    def test_checkpoint_save_requires_exact_current_run_attempt_and_trusted_ref(self):
        expected = {"id": 50, "key": "revue-curseur-v1-123-2", "ref": "refs/heads/main", "size_in_bytes": 100}
        api = Mock()
        api.request.return_value = {"total_count": 1, "actions_caches": [expected]}
        verify_checkpoint(api, "main", "123", "2")
        endpoint = api.request.call_args.args[0]
        self.assertEqual(urlsplit(endpoint).path, "actions/caches")
        self.assertEqual(parse_qs(urlsplit(endpoint).query), {
            "key": [expected["key"]], "ref": ["refs/heads/main"], "per_page": ["2"]})
        failures = [{"total_count": 0, "actions_caches": []},
                    {"total_count": 2, "actions_caches": [expected, expected]},
                    {"total_count": 1, "actions_caches": []}, None]
        for field, value in (("key", "revue-curseur-v1-122-2"), ("ref", "refs/pull/42/merge"),
                             ("size_in_bytes", 0), ("id", None)):
            failures.append({"total_count": 1, "actions_caches": [dict(expected, **{field: value})]})
        for result in failures:
            with self.subTest(result=result), self.assertRaises(RuntimeError):
                api.request.return_value = result
                verify_checkpoint(api, "main", "123", "2")

    def test_workflow_waits_for_direct_gate_and_keeps_relay_separate_from_checkpoint_writer(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/review-sweep.yml").read_text()
        self.assertIn('workflows: ["Orchestrateur des contributions"]\n    types: [completed]', workflow)
        self.assertNotIn("Signal de contribution", workflow)
        relay, inspect = workflow.split("\n  relay:\n", 1)[1].split("\n  inspect:\n", 1)
        self.assertIn("github.event.workflow_run.event == 'workflow_run'", relay)
        self.assertIn("github.event.workflow_run.path == '.github/workflows/review.yml'", relay)
        self.assertNotIn("github.event.workflow_run.conclusion", relay)
        self.assertIn("cron: '2-59/5 * * * *'", workflow)
        direct = (Path(__file__).resolve().parents[1] / ".github/workflows/review.yml").read_text()
        self.assertIn("inputs[pr]=${PR_NUMBER}", direct)
        self.assertIn("inputs[head]=${HEAD_SHA}", direct)
        self.assertIn("inputs[base]=${BASE_SHA}", direct)
        self.assertNotIn("actions/cache", relay)
        self.assertNotIn("pull-requests:", relay)
        self.assertIn('["schedule","push","workflow_dispatch"]', inspect)
        self.assertNotIn("cache-mode: write", workflow)
        admission = workflow.split("\njobs:\n", 1)[0].split("\nconcurrency:\n", 1)[1]
        self.assertNotIn("group: file-des-revues\n", admission)
        self.assertIn("queue: single", admission)
        self.assertIn("concurrency:\n      group: file-des-revues-reveils\n      queue: single\n      cancel-in-progress: false", relay)
        self.assertIn("concurrency:\n      group: file-des-revues\n      queue: max\n      cancel-in-progress: false", inspect)
        self.assertNotIn("queue: max", relay)
        self.assertIn("--verify-checkpoint", inspect)
        self.assertLess(inspect.index("actions/cache/save@"), inspect.index("--verify-checkpoint"))

    def carry_scenario(self):
        from verdict_proof import PROOF_PREFIX
        old_base = "a" * 40
        row = dict(item(9, state="SUCCESS"), title="Fiche juridique", changedFiles=1)
        status = row["commits"]["nodes"][0]["commit"]["status"]["context"]
        status.update(description=PROOF_PREFIX + "f" * 64, updatedAt=NOW.isoformat())
        history = [comment("owner", f"/orchestrateur accepter {HEAD} {old_base}\n"
                           "Le seuil, ses deux exceptions et les effets du cas indépendant sont conservés.")]
        writes, state = [], {}
        def update_history():
            row["comments"]["nodes"] = [{"author": {"login": c["user"]["login"], "__typename": "User"},
                "body": c["body"], "createdAt": c["created_at"], "updatedAt": c["updated_at"]} for c in history]
        update_history()
        def request(endpoint, payload=None):
            if payload is not None:
                writes.append((endpoint, payload))
                if endpoint == "issues/9/comments":
                    history.append(comment(BOT, payload["body"]))
                    update_history()
            elif endpoint == "pulls/9":
                return {"state": "open", "draft": False, "title": row["title"],
                        "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}}
            elif endpoint == "git/ref/heads/main":
                return {"object": {"sha": BASE}}
            elif endpoint == "issues/9/comments?per_page=100&page=1":
                return history
            else:
                self.fail(endpoint)
        api = Mock()
        api.request.side_effect = request
        def inspect(*, targeted=False):
            with patch("review_sweep.owner_website_change", return_value=False), \
                    patch("review_sweep.project_admin_route", return_value=None), \
                    patch("review_sweep.datetime", wraps=datetime) as clock, \
                    patch("review_sweep.time.sleep"):
                clock.now.return_value = NOW
                return sweep(api, "o/r", "main", "owner", [row], [], state=state, base=BASE,
                             merge_only=targeted)
        return row, status, history, writes, inspect, update_history

    @patch("merge_approved.trusted_run", return_value=True)
    def test_current_sealed_carry_routes_one_exact_pair_to_existing_merge_worker(self, trusted):
        row, status, history, writes, inspect, update = self.carry_scenario()
        for targeted in (True, False, True):
            self.assertEqual(inspect(targeted=targeted), [])
        self.assertEqual(writes, [("actions/workflows/merge-approved.yml/dispatches",
                                  {"ref": "main", "inputs": {"pr": "9", "head": HEAD, "base": BASE}})])
        trusted.assert_called_once()
        self.assertEqual(trusted.call_args.kwargs["conclusion"], "success")

    @patch("merge_approved.trusted_run", return_value=True)
    def test_stale_base_seal_repairs_gate_before_requesting_redundant_legal_review(self, trusted):
        row, status, history, writes, inspect, update = self.carry_scenario()
        status["targetUrl"] = f"https://github.com/o/r/actions/runs/1#base-{'a' * 40}"
        self.assertEqual(inspect(), [])
        self.assertEqual(writes, [("actions/workflows/review.yml/dispatches",
                                  {"ref": "main", "inputs": {"pr": "9", "head": HEAD, "base": BASE}})])
        trusted.assert_not_called()

    @patch("merge_approved.trusted_run", return_value=True)
    def test_revoked_latest_authorized_verdict_cannot_route_old_seal_to_merge(self, trusted):
        for earlier_current_accept in (False, True):
            with self.subTest(earlier_current_accept=earlier_current_accept):
                row, status, history, writes, inspect, update = self.carry_scenario()
                if earlier_current_accept:
                    history.append(comment("owner", f"/orchestrateur accepter {HEAD} {BASE}\n"
                                           "Le seuil, ses deux exceptions et les effets du cas indépendant sont conservés."))
                # The latest authorized withdrawal also defeats an earlier
                # current-pair approval, even when it names an older base.
                history.append(comment("OWNER", f"/orchestrateur corriger {HEAD} {'a' * 40}\n"
                                       "La contre-épreuve révèle une exception décisive omise : retirer le verdict favorable."))
                update()
                self.assertEqual(inspect(), [])
                self.assertTrue(any(path == "actions/workflows/review.yml/dispatches" for path, _ in writes))
                self.assertFalse(any(path == "actions/workflows/merge-approved.yml/dispatches" for path, _ in writes))
        trusted.assert_not_called()

    @patch("merge_approved.trusted_run", return_value=True)
    def test_unavailable_source_proof_pending_gate_allows_review_request_without_endless_suppression(self, trusted):
        row, status, history, writes, inspect, update = self.carry_scenario()
        status["targetUrl"] = f"https://github.com/o/r/actions/runs/1#base-{'a' * 40}"
        self.assertEqual(inspect(), [])
        self.assertEqual([path for path, _ in writes], ["actions/workflows/review.yml/dispatches"])
        # The trusted gate could not reconstruct the old proof and now waits for
        # a current legal decision. The old accept must no longer suppress that request.
        status.update(state="PENDING", description="Dossier conforme. Revue attendue.",
                      targetUrl=f"https://github.com/o/r/actions/runs/2#base-{BASE}")
        self.assertEqual(inspect(), [])
        self.assertEqual([path for path, _ in writes],
                         ["actions/workflows/review.yml/dispatches", "issues/9/comments"])
        self.assertTrue(writes[-1][1]["body"].startswith(NATIVE_REQUEST + "\n"))
        self.assertEqual(inspect(), [])
        self.assertEqual(len(writes), 2)  # Existing reminder deduplication remains effective.
        trusted.assert_not_called()

    @patch("merge_approved.trusted_run", return_value=True)
    def test_malformed_or_untrusted_seal_is_only_a_gate_repair_hint(self, trusted):
        from verdict_proof import PROOF_PREFIX
        for description, creator in ((PROOF_PREFIX + "f" * 63, BOT),
                                     (PROOF_PREFIX + "f" * 64 + "extra", BOT),
                                     (PROOF_PREFIX + "F" * 64, BOT),
                                     (PROOF_PREFIX + "f" * 64, "other-bot")):
            with self.subTest(description=description, creator=creator):
                row, status, history, writes, inspect, update = self.carry_scenario()
                status.update(description=description, creator={"login": creator})
                self.assertEqual(inspect(), [])
                self.assertEqual([path for path, _ in writes], ["actions/workflows/review.yml/dispatches"])
        trusted.assert_not_called()

    def test_event_recovery_never_promotes_gate_inputs_or_artifacts_to_an_exact_target(self):
        event = self.recovery_event()
        self.assertIsNone(wake_target("workflow_run", event))
        for section, field, value in (
                ("workflow", "name", "Other"), ("workflow", "path", ".github/workflows/other.yml"),
                ("workflow", "id", 0), ("workflow_run", "workflow_id", 13),
                ("workflow_run", "path", ".github/workflows/pr-signal.yml"),
                ("workflow_run", "event", "workflow_dispatch"), ("workflow_run", "event", "issue_comment"),
                ("workflow_run", "event", "pull_request"), ("workflow_run", "event", "issues"),
                ("workflow_run", "status", "in_progress")):
            with self.subTest(section=section, field=field, value=value), self.assertRaises(ValueError):
                wake_target("workflow_run", {**event, section: {**event[section], field: value}})
        for change in ({"workflow": None}, {"action": "requested"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                wake_target("workflow_run", dict(event, **change))
        for source in ("schedule", "push"):
            self.assertIsNone(wake_target(source, event))
        self.assertEqual(wake_target("workflow_dispatch", event), (999, HEAD, BASE))
        for source in ("pull_request_target", "issue_comment", "repository_dispatch"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                wake_target(source, event)

    def test_no_repeated_comments_for_same_revision_or_completed_decision(self):
        old_mark = MARKER.format(head=HEAD, base=BASE)
        mark = NATIVE_REQUEST + "\n\nConsigne.\n\n" + old_mark
        evaluate = lambda history, base=BASE: review_state(history, "owner", HEAD, base)
        self.assertTrue(evaluate([comment(BOT, old_mark)])[2])
        self.assertTrue(evaluate([comment("other", mark)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 29)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 30)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 500), comment(BOT, mark, 400)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 2000), comment(BOT, mark, 1440)])[2])
        self.assertFalse(evaluate([comment(BOT, mark)], base="3"*40)[2])
        self.assertTrue(review_state([comment(BOT, mark)], "owner", "3"*40, BASE)[2])
        decision = f"/orchestrateur corriger {HEAD} {BASE}\nLe texte omet la condition applicable aux demandes encore pendantes."
        self.assertTrue(evaluate([comment("untrusted", decision)])[2])
        self.assertFalse(evaluate([comment("OWNER", decision)])[2])
        self.assertEqual(evaluate([comment("OWNER", decision)])[0], "corriger")

    def test_native_delivery_expires_into_visible_work_without_another_comment_or_verdict(self):
        state = {}
        row = dict(item(), createdAt=(NOW - timedelta(hours=3)).isoformat(),
                   author={"login": "newcomer"}, headRepository={"nameWithOwner": "newcomer/r"})
        history = [comment(BOT, NATIVE_REQUEST + "\n\n" + MARKER.format(head=HEAD, base=BASE), 90)]
        self.assertEqual(review_state(history, "owner", HEAD, BASE), (None, None, False))
        observe_review(state, "o/r", row, BASE, history, None, None, NOW, False)
        first = state["substantive_reviews"]["1"]
        self.assertEqual(first["state"], "review_overdue")
        self.assertIsNone(first["last_verdict"])
        self.assertTrue(first["request_matches_pair"])
        observe_review(state, "o/r", row, "3"*40, history, None, None, NOW + timedelta(minutes=5), True)
        moved = state["substantive_reviews"]["1"]
        self.assertEqual(moved["waiting_since"], first["waiting_since"])
        self.assertFalse(moved["request_matches_pair"])
        self.assertEqual(moved["request_base"], BASE)
        self.assertTrue(moved["gate_repair_required"])
        row["headRefOid"] = "4"*40
        observe_review(state, "o/r", row, "3"*40, history, None, None, NOW + timedelta(minutes=10), True)
        self.assertIsNone(state["substantive_reviews"]["1"]["requested_at"])
        self.assertEqual(state["substantive_reviews"]["1"]["waiting_since"], (NOW + timedelta(minutes=10)).isoformat())

    @patch("review_sweep.datetime", wraps=datetime)
    def test_partial_worklist_interleaves_first_external_old_acceptance_and_other_work(self, clock):
        clock.now.return_value = NOW
        state = {"worklist_main_sha": BASE, "last_inspection_at": NOW.timestamp(), "retry_at": NOW.timestamp()+600}
        for number, external, verdict in ((1, False, "accepter"), (2, True, None), (3, False, None),
                                          (4, False, "accepter"), (5, True, "corriger")):
            row = dict(item(number), createdAt=(NOW - timedelta(hours=number)).isoformat(),
                       author={"login": "external" if external else "owner"},
                       headRepository={"nameWithOwner": "external/r" if external else "o/r"})
            prior = None if not verdict else (comment("owner", f"/orchestrateur {verdict} {HEAD} {BASE}\nMotif juridique vérifié.", 60), HEAD, BASE, verdict)
            observe_review(state, "o/r", row, BASE, [], prior, verdict, NOW, False)
        rows, omitted = review_worklist(state, NOW)
        self.assertEqual([row["pr"] for row in rows], [2, 4, 3, 1, 5])
        self.assertEqual(omitted, 0)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"state.json"
            save_review_worklist(state, path, [])
            report = json.loads(path.with_name("review-worklist.json").read_text())
        self.assertEqual(report["main_sha"], BASE)
        self.assertFalse(report["complete"])
        self.assertTrue(report["routing_only"])
        self.assertTrue(report["read_before_act"])
        self.assertEqual(report["retry_at"], state["retry_at"])
        accepted = next(row for row in report["items"] if row["pr"] == 4)
        self.assertEqual(accepted["last_verdict"]["head"], HEAD)

    @patch("review_sweep.datetime", wraps=datetime)
    def test_shadow_admission_is_bounded_and_only_routes_fresh_exact_pending_work(self, clock):
        from orchestrator_gate import CORRECTED_REVIEW
        clock.now.return_value = NOW
        state = {"worklist_main_sha": BASE}
        def add(number, *, base=BASE, age=0, repair=False, verdict=None, desc=None, newer=True, trusted=True):
            row = item(number)
            gate = row["commits"]["nodes"][0]["commit"]["status"]["context"]
            gate["targetUrl"] = "https://github.com/o/r/actions/runs/1#base-" + base
            if desc:
                gate["description"] = desc
            if not trusted:
                gate["creator"] = {"login": "contributor", "__typename": "User"}
            prior_head = HEAD if verdict == "accepter" else "c" * 40
            prior = None if not verdict else (comment("owner",
                f"/orchestrateur {verdict} {prior_head} {base}\nMotif.", 60),
                prior_head, base, verdict)
            gate["updatedAt"] = NOW.isoformat() if newer else (NOW - timedelta(minutes=90)).isoformat()
            observe_review(state, "o/r", row, base, [], prior,
                           "accepter" if verdict == "accepter" else None,
                           NOW - timedelta(minutes=age), repair)
        add(1)
        add(2, verdict="corriger", desc=CORRECTED_REVIEW)
        add(3, base="3" * 40)
        add(4, age=16)
        add(5, repair=True)
        add(6, verdict="accepter")
        add(7, verdict="corriger", desc=CORRECTED_REVIEW, newer=False)
        add(8, trusted=False)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            save_review_worklist(state, path, [])
            report = json.loads(path.with_name("review-worklist.json").read_text())
        shadow = report["review_admission"]
        self.assertEqual(shadow["mode"], "shadow")
        self.assertFalse(shadow["complete"])
        self.assertEqual({row["pr"]: row["reason"] for row in shadow["candidates"]},
                         {1: "first_review", 2: "returned_correction"})
        self.assertTrue(all(row["head"] == HEAD and row["base"] == BASE for row in shadow["candidates"]))
        from review_sweep import review_admission
        for number in range(9, 15):
            add(number)
        rows, _ = review_worklist(state, NOW)
        eligible = next(row for row in rows if row["pr"] == 1)
        self.assertEqual(len(review_admission([eligible, eligible, *rows], BASE, NOW)["candidates"]), 3)
        self.assertEqual(review_admission(rows, None, NOW)["candidates"], [])
        self.assertEqual(review_admission(rows, BASE, NOW + timedelta(hours=1))["candidates"], [])

    def test_external_acceptance_first_review_and_returned_correction_survive_large_internal_backlog(self):
        state = {}
        def add(number, external, verdict=None, *, corrected=False, hours=10):
            row = dict(item(number), createdAt=(NOW - timedelta(hours=hours)).isoformat(),
                       author={"login": "external" if external else "owner"},
                       headRepository={"nameWithOwner": "external/r" if external else "o/r"})
            prior_head = "c" * 40 if corrected else HEAD
            prior = None if not verdict else (comment("owner", f"/orchestrateur {verdict} {prior_head} {BASE}\n"
                "Le cas indépendant révèle une condition décisive à conserver.", 60), prior_head, BASE, verdict)
            observe_review(state, "o/r", row, BASE, [], prior, None if corrected else verdict, NOW, False)
        for number in range(1, 241):
            add(number, False, "accepter" if number % 2 else None)
        add(1001, True, "accepter", hours=0.1)
        add(1002, True, hours=0.1)
        add(1003, True, "corriger", corrected=True, hours=0.1)
        add(1004, True, "corriger", hours=20)
        rows, omitted = review_worklist(state, NOW)
        # None of the three actionable external classes can be buried behind
        # the older internal backlog or dropped by the 200-observation bound.
        self.assertEqual({row["pr"] for row in rows[:3]}, {1001, 1002, 1003})
        self.assertEqual({row["state"].startswith("accepted_") for row in rows[3:5]}, {True, False})
        self.assertTrue(all(not row["external"] for row in rows[3:5]))
        self.assertNotIn(1004, [row["pr"] for row in rows])  # Still awaiting its author's correction.
        self.assertEqual(len(rows), 200)
        self.assertEqual(omitted, 44)
        returned = next(row for row in rows if row["pr"] == 1003)
        self.assertEqual(returned["last_verdict"]["decision"], "corriger")
        self.assertFalse(returned["state"].startswith("accepted_"))

    def test_worklist_bounds_and_stale_observations_never_claim_a_complete_queue(self):
        state = {}
        for number in range(1, 203):
            row = dict(item(number), createdAt=(NOW - timedelta(hours=3)).isoformat())
            observe_review(state, "o/r", row, BASE, [], None, None, NOW, False)
        state["substantive_reviews"]["1"]["observed_at"] = (NOW - timedelta(hours=25)).isoformat()
        rows, omitted = review_worklist(state, NOW)
        self.assertEqual(len(rows), 200)
        self.assertEqual(omitted, 1)
        self.assertNotIn(1, [row["pr"] for row in rows])

    @patch("review_sweep.datetime", wraps=datetime)
    def test_v2_routing_survives_projection_only_while_recent_and_in_lane(self, clock):
        clock.now.return_value = NOW
        state = {"simplify_lane": {"rows": {"1": {"stage": "v2"}, "2": {"stage": "v2"}}}}
        for number in range(1, 4):
            observe_review(state, "o/r", item(number), BASE, [], None, None, NOW, False)
        state["substantive_reviews"]["2"]["observed_at"] = (NOW - timedelta(hours=25)).isoformat()
        with tempfile.TemporaryDirectory() as folder, patch("review_sweep.WORKLIST_LIMIT", 0):
            path = Path(folder) / "state.json"
            save_review_worklist(state, path, [])
            self.assertEqual(json.loads(path.with_name("review-worklist.json").read_text())["items"], [])
        self.assertEqual(set(state["substantive_reviews"]), {"1"})

    @patch("review_sweep.datetime", wraps=datetime)
    def test_acceptance_recovery_survives_worklist_age_and_size_projection(self, clock):
        clock.now.return_value = NOW
        state = {}
        prior = (comment("owner", f"/orchestrateur accepter {HEAD} {BASE}\nMotif juridique vérifié."),
                 HEAD, BASE, "accepter")
        for number in range(1, 204):
            observe_review(state, "o/r", item(number), BASE, [], prior, "accepter", NOW, False)
        state["substantive_reviews"]["1"]["observed_at"] = (NOW - timedelta(hours=25)).isoformat()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            save_review_worklist(state, path, [])
            document = json.loads(path.with_name("review-worklist.json").read_text())
        self.assertEqual(len(document["items"]), 200)
        self.assertFalse(document["complete"])
        self.assertNotIn(1, [row["pr"] for row in document["items"]])
        self.assertEqual(set(state["substantive_reviews"]), {str(n) for n in range(1, 204)})

    def test_worklist_delivery_uses_the_existing_inspection_without_another_scheduler(self):
        workflow = (Path(__file__).resolve().parents[1]/".github/workflows/review-sweep.yml").read_text()
        relay, inspect = workflow.split("\n  relay:\n", 1)[1].split("\n  inspect:\n", 1)
        self.assertNotIn("upload-artifact", relay)
        self.assertIn("name: substantive-review-worklist", inspect)
        self.assertIn("steps.inspect.outputs.worklist == 'written'", inspect)
        self.assertIn("path: ${{ runner.temp }}/file-des-revues/review-worklist.json", inspect)
        self.assertEqual(workflow.count("    - cron:"), 1)

    def test_corrected_head_gets_one_request_after_validation_across_inspections(self):
        from orchestrator_gate import CORRECTED_REVIEW
        row, status, history, writes, inspect, update = self.carry_scenario()
        history[:] = [comment("owner", f"/orchestrateur corriger {'c'*40} {BASE}\n"
                             "La condition prévue à l’article a été omise dans le premier exemple.")]
        update()
        status.update(state="PENDING", description=CORRECTED_REVIEW)
        self.assertEqual(inspect(), [])
        self.assertEqual(inspect(targeted=True), [])
        self.assertEqual(inspect(), [])
        self.assertEqual([path for path, _ in writes], ["issues/9/comments"])
        self.assertTrue(writes[0][1]["body"].endswith(MARKER.format(head=HEAD, base=BASE)))

    def test_unchanged_corriger_waits_for_author_across_main_advances(self):
        row, status, history, writes, inspect, update = self.carry_scenario()
        history[:] = [comment("owner", f"/orchestrateur corriger {HEAD} {'a'*40}\n"
                             "La condition prévue à l’article a été omise dans le premier exemple.")]
        update()
        status.update(state="FAILURE", description="Décision de l’orchestrateur : corriger. Voir sa revue sur la PR.",
                      targetUrl=f"https://github.com/o/r/actions/runs/1#base-{'a'*40}")
        self.assertEqual(inspect(), [])
        self.assertEqual(writes, [])

    def test_status_recovery_and_old_base_or_withdrawn_verdict(self):
        self.assertFalse(stale_gate(item(), BASE, None, None, NOW))
        self.assertTrue(stale_gate(item(state="SUCCESS"), BASE, None, None, NOW))
        self.assertFalse(stale_gate(item(state="SUCCESS"), BASE, "accepter", NOW-timedelta(hours=1), NOW))
        self.assertTrue(stale_gate(item(state="SUCCESS"), BASE, "corriger", NOW, NOW))
        self.assertFalse(stale_gate(item(state="FAILURE"), BASE, "accepter", NOW-timedelta(hours=1), NOW))
        self.assertFalse(stale_gate(item(state="ERROR", age=3), BASE, None, None, NOW))
        self.assertTrue(stale_gate(item(state="ERROR", age=10), BASE, None, None, NOW))
        for state in ("FAILURE", "SUCCESS", "PENDING"):
            self.assertTrue(stale_gate(item(state=state), "3"*40, None, None, NOW))
        missing = item()
        missing["commits"]["nodes"][0]["commit"]["status"] = None
        self.assertTrue(stale_gate(missing, BASE, None, None, NOW))

    @patch("review_sweep.time.sleep")
    @patch("review_sweep.subprocess.run")
    def test_scan_rechecks_revision_and_verdict_before_writing_and_continues_on_locked_pr(self, run, sleep):
        class API:
            posted = []
            def request(self, path, payload=None):
                if path == "git/ref/heads/main":
                    return {"object": {"sha": BASE}}
                if path.startswith("pulls/"):
                    return {"state": "open", "draft": False, "base": {"ref": "main", "sha": "3"*40},
                            "head": {"sha": HEAD if path != "pulls/4" else "4" * 40}}
                if "?" in path:
                    if path.startswith("issues/5/"):
                        return [comment("owner", f"/orchestrateur accepter {HEAD} {BASE}\nLa condition et ses effets sont préservés dans chacun des cas étudiés.")]
                    return []
                if path == "issues/2/comments":
                    raise HTTPError(path, 403, "locked", {}, io.BytesIO())
                self.posted.append((path, payload))
        api = API()
        summary = []
        prs = [dict(item(), isDraft=True), item(2), dict(item(3), baseRefOid="3"*40), item(4), item(5)]
        self.assertEqual(sweep(api, "o/r", "main", "owner", prs, summary), [2])
        self.assertEqual(len(api.posted), 1)
        self.assertEqual(api.posted[0][0], "issues/3/comments")
        body = api.posted[0][1]["body"]
        self.assertEqual(body.splitlines()[0], "@codex review")
        self.assertIn("chaque règle", body)
        self.assertIn("renvois entrants et sortants", body)
        self.assertIn("cas limite indépendant", body)
        self.assertEqual(body.splitlines()[-1], MARKER.format(head=HEAD, base=BASE))
        self.assertIn("5 PR ouvertes", summary[0])
        run.assert_not_called()

    @patch("review_sweep.subprocess.check_output")
    def test_graphql_paginate_in_creation_order(self, get):
        def page(nodes, cursor=None):
            return json.dumps({"data": {"repository": {"pullRequests": {"nodes": nodes,
                "pageInfo": {"endCursor": cursor, "hasNextPage": cursor is not None}}}}})
        get.side_effect = [page([{"number": 1}], "c1"), page([{"number": 2}])]
        self.assertEqual(list(pull_requests("owner/name", "main")), [{"number": 1}, {"number": 2}])
        self.assertEqual(json.loads(get.call_args_list[1].kwargs["input"])["variables"]["after"], "c1")

    @patch("review_sweep.subprocess.run")
    def test_owner_website_sweep_repairs_status_without_requesting_legal_review(self, dispatch):
        pr = dict(item(9, state="FAILURE"), author={"login": "Owner"}, changedFiles=1,
                  headRepository={"nameWithOwner": "Owner/project"})
        api = Mock()
        routes = {"git/ref/heads/main": {"object": {"sha": BASE}},
                  f"compare/{BASE}...{HEAD}?per_page=1": {"files": [{"filename": "dist/favicon.ico",
                                                                     "status": "added"}]},
                  "pulls/9": {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}}}
        api.request.side_effect = routes.__getitem__
        summary = []
        self.assertEqual(sweep(api, "Owner/project", "main", "Owner", [pr], summary), [])
        dispatch.assert_called_once()
        self.assertIn("maintenance du site", summary[1])
        self.assertIn("0 demandes", summary[0])
        dispatch.reset_mock()
        status = pr["commits"]["nodes"][0]["commit"]["status"]["context"]
        status.update(state="SUCCESS", description=WEBSITE_STATUS)
        self.assertEqual(sweep(api, "Owner/project", "main", "Owner", [pr], []), [])
        dispatch.assert_not_called()

    @patch("review_sweep.subprocess.run")
    @patch("review_sweep.admin_status")
    def test_admin_sweep_repairs_only_changed_outcomes_without_legal_review(self, technical, dispatch):
        pr = dict(item(65), author={"login": "Owner"}, changedFiles=1,
                  headRepository={"nameWithOwner": "Owner/project"})
        api = Mock()
        routes = {"git/ref/heads/main": {"object": {"sha": BASE}},
                  f"compare/{BASE}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": BASE},
                                                         "files": [{"filename": "README.md", "status": "modified",
                                                                     "sha": "a" * 40}]},
                  "pulls/65": {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}}}
        for commit, blob in ((BASE, "b" * 40), (HEAD, "a" * 40)):
            routes[f"git/trees/{commit}?recursive=1"] = {
                "truncated": False, "tree": [{"path": "README.md", "type": "blob", "mode": "100644", "sha": blob}]}
        api.request.side_effect = routes.__getitem__
        status = pr["commits"]["nodes"][0]["commit"]["status"]["context"]
        for published, expected in (
                (("PENDING", ADMIN_WAITING_TESTS), ("pending", ADMIN_WAITING_TESTS)),
                (("PENDING", ADMIN_WAITING_TESTS), ("pending", ADMIN_WAITING_APPROVAL)),
                (("PENDING", ADMIN_WAITING_REBASE), ("pending", ADMIN_WAITING_TESTS)),
                (("PENDING", ADMIN_WAITING_APPROVAL), ("success", ADMIN_APPROVED)),
                (("SUCCESS", ADMIN_APPROVED), ("success", ADMIN_APPROVED)),
                (("SUCCESS", ADMIN_APPROVED), ("pending", ADMIN_WAITING_APPROVAL)),
                (("PENDING", ADMIN_WAITING_TESTS), ("failure", ADMIN_FAILED)),
                (("FAILURE", ADMIN_FAILED), ("failure", ADMIN_FAILED))):
            with self.subTest(published=published, expected=expected):
                status.update(state=published[0], description=published[1])
                technical.return_value = expected
                dispatch.reset_mock()
                summary = []
                self.assertEqual(sweep(api, "Owner/project", "main", "Owner", [pr], summary), [])
                technical.assert_called_with(api, "Owner/project", "main", 65, HEAD, BASE)
                self.assertIn("maintenance du dépôt", summary[1])
                self.assertIn("0 demandes", summary[0])
                should_repair = published != (expected[0].upper(), expected[1])
                self.assertEqual(dispatch.call_count, int(should_repair))

    @patch("review_sweep.subprocess.run")
    def test_owner_api_without_classification_marker_gets_only_a_gate_refresh(self, dispatch):
        name = "AlexMasmej/code-du-travail"
        owner = {"id": 26338480, "login": "AlexMasmej", "type": "User"}
        repo = {"id": 1483092486, "full_name": name, "owner": owner}
        pr = dict(item(91, state="FAILURE"), author={"login": owner["login"]}, changedFiles=1,
                  headRepository={"nameWithOwner": name})
        path, blob = "api/mission.mjs", "a" * 40
        routes = {
            "git/ref/heads/main": {"object": {"sha": BASE}},
            "pulls/91": {"state": "open", "draft": False, "user": owner, "changed_files": 1,
                         "head": {"sha": HEAD, "repo": repo}, "base": {"sha": BASE, "ref": "main", "repo": repo}},
            f"compare/{BASE}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": BASE},
                                                    "files": [{"filename": path, "status": "modified", "sha": blob}]},
            "issues/91/comments?per_page=100&page=1": [],
        }
        for commit, sha in ((BASE, "b" * 40), (HEAD, blob)):
            routes[f"git/trees/{commit}?recursive=1"] = {"truncated": False, "tree": [
                {"path": path, "type": "blob", "mode": "100644", "sha": sha}]}
        api = Mock()
        api.request.side_effect = routes.__getitem__  # Only the listed reads are allowed.
        summary = []
        self.assertEqual(sweep(api, name, "main", owner["login"], [pr], summary), [])
        self.assertIn("0 demandes", summary[0])
        self.assertIn(ADMIN_CLASSIFICATION, summary[1])
        dispatch.assert_called_once_with(["gh", "workflow", "run", "review.yml", "--repo", name,
                                          "--ref", "main", "-f", "pr=91"], check=True)

        dispatch.reset_mock()
        pr["commits"]["nodes"][0]["commit"]["status"]["context"].update(
            state="PENDING", description=ADMIN_CLASSIFICATION)
        self.assertEqual(sweep(api, name, "main", owner["login"], [pr], []), [])
        dispatch.assert_not_called()

    @patch("review_sweep.subprocess.run")
    def test_dispatch_from_main_once_for_an_owner_maintenance_pair(self, launch):
        api = Mock()
        target = {"full_name": "o/r", "id": 10, "owner": {"id": 21}}
        pr = {"state": "open", "draft": False, "user": {"id": 21},
              "head": {"repo": {"id": 10}, "sha": HEAD}, "base": {"ref": "main", "repo": target}}
        listing = {"total_count": 0, "workflow_runs": []}
        routes = {"pulls/9": pr, "git/ref/heads/main": {"object": {"sha": BASE}},
                  "actions/workflows/admin-checks.yml": {"state": "active", "id": 1,
                                                        "path": ".github/workflows/admin-checks.yml"},
                  f"actions/workflows/1/runs?head_sha={BASE}&per_page=100&page=1": listing}
        api.request.side_effect = routes.__getitem__
        def attempt():
            return start_missing_admin_tests(api, "o/r", "main", 9, HEAD, BASE)
        self.assertTrue(attempt())
        launch.assert_called_once_with(["gh", "workflow", "run", "admin-checks.yml", "--repo", "o/r",
                                        "--ref", "main", "-f", "pr=9", "-f", f"head={HEAD}", "-f", f"base={BASE}"],
                                       check=True)
        launch.reset_mock()
        listing["total_count"] = 1
        self.assertFalse(attempt())  # Incomplete results cannot justify dispatch.
        listing["workflow_runs"] = [{"id": 42, "display_title": f"maintenance #9 {HEAD} {BASE}"}]
        self.assertFalse(attempt())  # Includes queued, finished and failed attempts.
        listing.update(total_count=0, workflow_runs=[])
        routes["git/ref/heads/main"]["object"]["sha"] = "3" * 40
        self.assertFalse(attempt())
        routes["git/ref/heads/main"]["object"]["sha"] = BASE
        pr["head"]["repo"]["id"] = 77
        self.assertFalse(attempt())
        pr["head"]["repo"]["id"] = 10
        pr["user"]["id"] = 77
        self.assertFalse(attempt())
        launch.assert_not_called()

    @patch("review_sweep.time.sleep")
    @patch("review_sweep.admin_status")
    def test_mixed_changes_and_forks_cannot_use_admin_route(self, technical, sleep):
        for source, filenames in (
                ("Other/project", ["README.md"]),
                ("Owner/project", ["README.md", "contributions/simplify/lot-001.json"])):
            with self.subTest(source=source, files=filenames):
                pr = dict(item(10), author={"login": "Owner"}, changedFiles=len(filenames),
                          headRepository={"nameWithOwner": source})
                api = Mock()
                routes = {"git/ref/heads/main": {"object": {"sha": BASE}},
                          f"compare/{BASE}...{HEAD}?per_page=1":
                              {"files": [{"filename": path, "status": "modified"} for path in filenames]},
                          "pulls/10": {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}},
                          "issues/10/comments?per_page=100&page=1": []}
                api.request.side_effect = lambda endpoint, payload=None: routes[endpoint] if payload is None else {}
                self.assertEqual(sweep(api, "Owner/project", "main", "Owner", [pr], []), [])
                technical.assert_not_called()
                endpoint, payload = api.request.call_args.args
                self.assertEqual(endpoint, "issues/10/comments")
                self.assertEqual(payload["body"].splitlines()[0], NATIVE_REQUEST)

    @patch("review_sweep.time.sleep")
    @patch("review_sweep.admin_status", return_value=("pending", ADMIN_WAITING_TESTS))
    def test_admin_prefix_routes_the_complete_diff_before_requesting_a_review(self, technical, sleep):
        repository = "AlexMasmej/code-du-travail"
        actor = {"login": "AlexMasmej", "id": 26338480, "type": "User"}
        repo = {"full_name": repository, "id": 1483092486, "owner": actor}
        title = "[ADMIN] Vérifier le circuit de fusion"
        workflow = ".github/workflows/merge-approved.yml"
        legal = "contributions/simplify/lot-000018050487.json"
        for kind, paths, fork_id, live_title in (
                ("owner", [workflow, "docs/review.md", "scripts/merge_approved.py"], repo["id"], title),
                ("classification", ["tools/prototype.py", "docs/review.md"], repo["id"], title),
                ("legal", [legal], repo["id"], title),
                ("mixed", [workflow, legal], repo["id"], title),
                ("fork", [workflow], 42, title),
                ("fork-site", ["dist/favicon.ico"], 42, title),
                ("tagged", ["tools/prototype.py", "docs/review.md"], repo["id"], title),
                ("retitled", [workflow, legal], repo["id"], "Fiche sans préfixe")):
            with self.subTest(kind=kind):
                api, writes = Mock(), []
                pr = dict(item(135, state="FAILURE"), title=title, author=actor, changedFiles=len(paths),
                          headRepository={"nameWithOwner": repository})
                if kind == "tagged":
                    pr["title"] = "Outillage sans préfixe"
                live = {"state": "open", "draft": False, "title": live_title, "number": 135, "changed_files": len(paths),
                        "user": actor, "base": {"sha": BASE, "ref": "main", "repo": repo},
                        "head": {"ref": "maintenance/test", "sha": HEAD, "repo": dict(repo, id=fork_id)}}
                files = [{"filename": path, "sha": format(i + 1, "040x"), "status": "modified"}
                         for i, path in enumerate(paths)]
                if kind in ("classification", "tagged"):
                    files[0]["status"] = "added"
                routes = {"pulls/135": live, "git/ref/heads/main": {"object": {"sha": BASE}},
                          f"compare/{BASE}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": BASE}, "files": files},
                          "issues/135/comments?per_page=100&page=1": [],
                          "issues/135/events?per_page=100&page=1": [],
                          "actions/workflows/admin-checks.yml": {"id": 1, "path": ".github/workflows/admin-checks.yml",
                                                                "state": "active"},
                          f"actions/workflows/1/runs?head_sha={BASE}&per_page=100&page=1":
                              {"total_count": 0, "workflow_runs": []}}
                for commit, offset in ((HEAD, 0), (BASE, 10)):
                    routes[f"git/trees/{commit}?recursive=1"] = {"truncated": False, "tree": [
                        {"path": path, "sha": format(i + 1 + offset, "040x"), "type": "blob", "mode": "100644"}
                        for i, path in enumerate(paths) if commit == HEAD or files[i]["status"] != "added"]}
                def request(endpoint, payload=None):
                    if payload is None:
                        return routes[endpoint]
                    writes.append(endpoint)
                api.request.side_effect = request
                technical.reset_mock()
                summary = []
                self.assertEqual(sweep(api, repository, "main", actor["login"], [pr], summary, state={}), [])
                technical.assert_not_called()
                self.assertEqual("issues/135/comments" in writes, kind in ("legal", "mixed", "fork", "fork-site"))
                self.assertNotIn("actions/workflows/admin-checks.yml/dispatches", writes)
                if kind == "classification":
                    self.assertIn(ADMIN_CLASSIFICATION, summary[1])
                if kind in ("owner", "classification"):
                    self.assertIn("actions/workflows/review.yml/dispatches", writes)
                    self.assertNotIn("actions/workflows/merge-approved.yml/dispatches", writes)
                if kind in ("retitled", "tagged"):
                    self.assertEqual(writes, [])

    @patch("review_sweep.project_admin_route", return_value="owner")
    @patch("review_sweep.bound_gate_run", return_value={"display_title": "revue #135"})
    @patch("merge_approved.trusted_run", return_value=True)
    def test_target_and_fallback_share_one_owner_merge_for_the_pair(self, trusted, bound, classify):
        repo, title = "AlexMasmej/code-du-travail", "[ADMIN] Contrôler la fusion"
        row = dict(item(135, state="SUCCESS"), title=title, changedFiles=2)
        status = row["commits"]["nodes"][0]["commit"]["status"]["context"]
        status["description"] = OWNER_APPROVED
        current = {"number": 135, "state": "open", "draft": False, "title": title, "changed_files": 2,
                   "base": {"ref": "main"}, "head": {"sha": HEAD, "repo": {"full_name": repo}},
                   "user": {"login": "AlexMasmej"}}
        state, writes = {}, []
        def request(endpoint, payload=None):
            if payload is not None:
                writes.append((endpoint, payload["inputs"]))
            elif endpoint == "pulls/135":
                return current
            elif endpoint == "git/ref/heads/main":
                return {"object": {"sha": BASE}}
            else:
                self.fail(endpoint)
        api = Mock()
        api.request.side_effect = request
        def inspect(targeted):
            return sweep(api, repo, "main", "AlexMasmej", [row], [], state=state, base=BASE, merge_only=targeted)
        # Even if another gate run publishes the same exact decision, the cursor and
        # the targeted notification must not each send a serialized merge.
        for run, targeted in ((41, True), (41, False), (42, True)):
            status["targetUrl"] = f"https://github.com/{repo}/actions/runs/{run}#base-{BASE}"
            self.assertEqual(inspect(targeted), [])
        self.assertEqual(writes, [("actions/workflows/merge-approved.yml/dispatches",
                                   {"pr": "135", "head": HEAD, "base": BASE})])
        trusted.assert_called_once()
        self.assertEqual(bound.call_args.args[:6], (api, repo, 135, HEAD, BASE, "main"))

        writes.clear()
        bound.return_value = None  # Green belongs to another PR on this shared head.
        self.assertEqual(inspect(True), [])
        self.assertEqual(inspect(False), [])
        self.assertEqual(writes, [("actions/workflows/review.yml/dispatches",
                                   {"pr": "135", "head": HEAD, "base": BASE})])
        writes.clear()
        bound.return_value = {"display_title": "revue #135"}
        state.clear()
        current["title"] = "[ADMIN] Un autre titre"
        self.assertEqual(inspect(True), [])
        self.assertEqual(writes, [])
        current["title"] = title
        classify.side_effect = ["owner", "classification"]  # Edited and restored before enqueue.
        self.assertEqual(inspect(True), [])
        self.assertEqual(writes, [])

    @patch("review_sweep.project_admin_route", return_value="stale-owner")
    def test_behind_owner_pair_requires_new_gate_without_maintenance_ci(self, classify):
        repo, title = "AlexMasmej/code-du-travail", "[ADMIN] Actualiser"
        row = dict(item(135, state="SUCCESS"), title=title, changedFiles=1)
        status = row["commits"]["nodes"][0]["commit"]["status"]["context"]
        status["description"] = OWNER_APPROVED
        api, writes = Mock(), []
        def request(endpoint, payload=None):
            if payload is not None:
                writes.append(endpoint)
            elif endpoint == "pulls/135":
                return {"state": "open", "draft": False, "base": {"ref": "main"},
                        "head": {"sha": HEAD}, "title": title}
            elif endpoint == "git/ref/heads/main":
                return {"object": {"sha": BASE}}
            else:
                self.fail(endpoint)
        api.request.side_effect = request
        state = {}
        for targeted in (True, False, False):
            self.assertEqual(sweep(api, repo, "main", "AlexMasmej", [row], [], state=state, base=BASE,
                                   merge_only=targeted), [])
        self.assertEqual(writes, ["actions/workflows/review.yml/dispatches"])

    def test_single_filing_only_rules_out_privileged_routes_with_complete_evidence(self):
        pr = {"changedFiles": 1, "files": {"nodes": [{"path": "contributions/simplify/u.json", "changeType": "ADDED"}],
                                           "pageInfo": {"hasNextPage": False}}}
        self.assertTrue(single_filing(pr))
        for path, change, more, count in [("scripts/dispatch.py", "MODIFIED", False, 1),
                ("contributions/simplify/u.json", "RENAMED", False, 1),
                ("contributions/simplify/u.json", "ADDED", True, 1),
                ("contributions/simplify/u.json", "ADDED", False, 2)]:
            pr["changedFiles"] = count
            pr["files"]["nodes"] = [{"path": path, "changeType": change}]
            pr["files"]["pageInfo"]["hasNextPage"] = more
            self.assertFalse(single_filing(pr))

    @patch("review_sweep.datetime", wraps=datetime)
    def test_idle_filing_avoids_rest_and_reappears_on_edit_gate_base_or_expiry(self, clock):
        clock.now.return_value = NOW
        pr = dict(item(), title="Simplifier", changedFiles=1, updatedAt=NOW.isoformat(),
                  files={"nodes":[{"path":"contributions/simplify/u.json","changeType":"MODIFIED"}],
                         "pageInfo":{"hasNextPage":False}})
        stamp = (NOW-timedelta(minutes=29)).isoformat()
        pr["comments"]["nodes"] = [{"author":{"login":"github-actions","__typename":"Bot"},
                                    "body":NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD,base=BASE),
                                    "updatedAt":stamp,"createdAt":stamp}]
        api, state = Mock(), {}
        self.assertEqual(sweep(api, "o/r", "main", "owner", [pr], [], state=state, base=BASE), [])
        api.request.assert_not_called()
        def scan(base, after_seconds):
            api.graphql.return_value = {"data":{"repository":{"pullRequests":{
                "edges":[{"node":pr,"cursor":"x"}],"pageInfo":{"hasNextPage":False}}}}}
            with patch("review_sweep.time.time", return_value=NOW.timestamp()+after_seconds):
                return list(candidates(api, "o/r", "main", state, base, recent_limit=0))
        self.assertEqual(scan(BASE, 15), [])
        self.assertEqual(scan(BASE, 61), [])
        self.assertEqual(scan(BASE, 301), [pr])
        self.assertEqual(scan("a"*40, 15), [pr])
        pr["comments"]["nodes"][0]["body"] += " edit"
        self.assertEqual(scan(BASE, 15), [pr])
        pr["comments"]["nodes"][0]["body"] = pr["comments"]["nodes"][0]["body"][:-5]
        pr["commits"]["nodes"][0]["commit"]["status"]["context"]["state"] = "SUCCESS"
        self.assertEqual(scan(BASE, 15), [pr])

    def test_duplicate_broad_wake_is_free_but_exact_wake_still_checks_quota(self):
        with tempfile.TemporaryDirectory() as folder, patch("review_sweep.time.time", return_value=NOW.timestamp()):
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({"last_broad_at": NOW.timestamp()-1}))
            api = Mock()
            self.assertEqual(reconcile(api, "o/r", "main", "r", path, [], broad_wake=True), [])
            self.assertEqual(api.mock_calls, [])
            api.quota_preflight.side_effect = GitHubRateLimit("quota")
            with self.assertRaises(GitHubRateLimit):
                reconcile(api, "o/r", "main", "r", path, [], target=(1, HEAD, BASE))
            api.quota_preflight.assert_called_once()

    def test_changed_first_then_bounded_cursor_wraps_without_revisiting_unchanged_priority(self):
        def page(numbers, more):
            return {"data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": more},
                    "edges": [{"cursor": str(n), "node": dict(item(n), updatedAt=NOW.isoformat())}
                              for n in numbers]}}}}
        api = Mock()
        api.graphql.side_effect = [page([5, 6], True), page([1, 2], True),
                                   page([5, 6], True), page([3, 4], False),
                                   page([5, 6], True), page([5, 7], True)]
        state = {}
        def take(base):
            return [p["number"] for p in candidates(api, "o/r", "main", state, base)]
        self.assertEqual(take(BASE), [5, 6, 1, 2])
        self.assertEqual(state["cursor"], "2")
        self.assertEqual(take(BASE), [3, 4])
        self.assertIsNone(state["cursor"])
        self.assertEqual(take("a" * 40), [5, 6, 7])
        self.assertEqual(state["cursor"], "7")
        self.assertEqual(api.graphql.call_args_list[3].args[1]["after"], "2")
        self.assertEqual(len(api.graphql.call_args_list), 6)

    def test_title_change_is_a_new_priority_candidate_on_the_same_pair(self):
        pr = dict(item(135), title="Améliorer la fusion", updatedAt=NOW.isoformat())
        page = {"data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False},
                                                        "edges": [{"cursor": "135", "node": pr}]}}}}
        empty = {"data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False}, "edges": []}}}}
        api, state = Mock(), {}
        api.graphql.side_effect = [page, empty] * 3
        self.assertEqual(list(candidates(api, "o/r", "main", state, BASE)), [pr])
        pr["title"] = "[ADMIN] Améliorer la fusion"
        self.assertEqual(list(candidates(api, "o/r", "main", state, BASE)), [pr])
        pr["title"] = "[ADMIN] Améliorer le journal"
        self.assertEqual(list(candidates(api, "o/r", "main", state, BASE)), [pr])

    def test_dispatch_dedupe_tracks_decision_base_and_expiry(self):
        api, state = Mock(), {}
        def gate(base, cause, tick):
            return dispatch_once(api, state, "o/r", "review.yml", "main", 7, HEAD, base, cause, tick)
        self.assertTrue(gate(BASE, None, 1000))
        self.assertFalse(gate(BASE, None, 1001))
        self.assertTrue(gate(BASE, ["accepter", "stamp"], 1002))
        self.assertTrue(gate("b"*40, None, 1003))
        self.assertFalse(gate("b"*40, None, 1004))
        self.assertTrue(gate("b"*40, None, 10000))
        self.assertEqual(api.request.call_count, 4)
        api.request.assert_called_with("actions/workflows/review.yml/dispatches",
                                      {"ref": "main", "inputs": {"pr": "7", "head": HEAD, "base": "b"*40}})

    @patch("merge_approved.trusted_run")
    def test_only_dispatch_completed_green_merge_once_per_status(self, trusted):
        api, state = Mock(), {}
        def merge(url):
            return dispatch_once(api, state, "o/r", "merge-approved.yml", "main", 7, HEAD, BASE, url, 1000)
        trusted.return_value = False
        self.assertFalse(merge("run1"))
        api.request.assert_not_called()
        trusted.return_value = True
        self.assertTrue(merge("run1"))
        self.assertFalse(merge("run1"))
        self.assertTrue(merge("run2"))
        self.assertEqual(api.request.call_count, 2)

    def test_quota_stops_before_next_pr_and_next_run_obeys_retry_deadline(self):
        api = Mock()
        error = GitHubRateLimit("quota", {"Retry-After": "800"})
        api.request.side_effect = [{"object": {"sha": BASE}}, error]
        numbers = [dict(item(7), updatedAt=NOW.isoformat()), dict(item(8), updatedAt=NOW.isoformat())]
        api.graphql.return_value = {"data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False},
                         "edges": [{"node": n, "cursor": str(n["number"])} for n in numbers]}}}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            with self.assertRaises(GitHubRateLimit):
                reconcile(api, "o/r", "main", "owner", path, [])
            self.assertEqual(api.request.call_count, 2)
            self.assertEqual(api.graphql.call_count, 1)
            self.assertEqual(json.loads(path.read_text())["retry_at"], error.retry_at)
            api.reset_mock()
            self.assertEqual(reconcile(api, "o/r", "main", "owner", path, []), ["quota"])
            api.request.assert_not_called()
            api.graphql.assert_not_called()
            api.quota_preflight.assert_not_called()

    @patch("review_sweep.sweep", return_value=[])
    @patch("review_sweep.candidates", return_value=iter(()))
    def test_event_recovery_resumes_cursor_after_quota_deadline(self, rows, inspect):
        api = Mock()
        api.request.return_value = {"object": {"sha": BASE}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({"cursor": "last-inspected", "retry_at": 10,
                                        "dispatches": {"expired": {"expires": 10},
                                                       "pending": {"expires": 100}}}))
            with patch("review_sweep.time.time", return_value=20):
                self.assertEqual(reconcile(api, "o/r", "main", "owner", path, []), [])
            api.quota_preflight.assert_called_once()
            resumed = json.loads(path.read_text())
            self.assertEqual(resumed["cursor"], "last-inspected")
            self.assertNotIn("retry_at", resumed)
            self.assertEqual(list(resumed["dispatches"]), ["pending"])
            self.assertEqual(rows.call_args.args[3]["cursor"], "last-inspected")
            self.assertEqual(inspect.call_args.kwargs["base"], BASE)

    @patch("merge_approved.trusted_run", return_value=True)
    def test_legacy_stale_result_targets_one_worker_and_never_follows_a_changed_main(self, trusted):
        def row(number, reason):
            pr = item(number, state="FAILURE")
            status = pr["commits"]["nodes"][0]["commit"]["status"]["context"]
            status.update(description=reason, updatedAt=(NOW + timedelta(seconds=1)).isoformat())
            pr["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
                "body": f"/orchestrateur accepter {HEAD} {BASE}\nLa règle de fond et ses deux bornes sont conservées.",
                "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
            return pr
        sent = []
        live = BASE
        def request(path, payload=None):
            if payload:
                sent.append((path, payload))
            elif path.startswith("pulls/"):
                return {"state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": HEAD}}
            elif path == "git/ref/heads/main":
                return {"object": {"sha": live}}
            else:
                self.fail(path)
        api = Mock()
        api.request.side_effect = request
        reason = "Actualiser la branche de la PR depuis main."
        prs = [row(1, "Une autre erreur."), row(2, reason), row(3, reason)]
        state = {}
        sweep(api, "o/r", "main", "owner", prs, [], state=state, base=BASE)
        self.assertEqual(sent, [("actions/workflows/merge-approved.yml/dispatches",
                                 {"ref": "main", "inputs": {"pr": "2", "head": HEAD, "base": BASE}})])
        self.assertEqual(trusted.call_args.kwargs, {"conclusion": "failure"})
        live = "f" * 40
        sweep(api, "o/r", "main", "owner", prs, [], state=state, base=BASE)
        self.assertEqual(len(sent), 1)

    @patch("review_sweep.time.sleep")
    @patch("merge_approved.trusted_run", side_effect=[False, True])
    def test_exact_wake_waits_for_gate_once_and_also_advances_only_the_fair_slice(self, trusted, pause):
        # GitHub can retain this snapshot even while main and the gate have
        # advanced. It is not the live branch reference used by the worker.
        pr = dict(item(9, state="SUCCESS"), state="OPEN", baseRefName="main", baseRefOid="c" * 40)
        status = pr["commits"]["nodes"][0]["commit"]["status"]["context"]
        status["updatedAt"] = (NOW + timedelta(seconds=1)).isoformat()
        pr["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur accepter {HEAD} {BASE}\nLe seuil et ses exceptions sont intégralement conservés.",
            "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
        sent = []
        def request(path, payload=None):
            if path == "git/ref/heads/main":
                return {"object": {"sha": BASE}}
            if path == "pulls/9":
                return {"state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": HEAD}}
            if payload:
                sent.append((path, payload))
                return
            self.fail(path)
        api = Mock()
        def query(text, variables):
            if "number" in variables:
                return {"data": {"repository": {"pullRequest": pr}}}
            return {"data": {"repository": {"pullRequests": {
                "edges": [], "pageInfo": {"hasNextPage": False}}}}}
        api.graphql.side_effect = query
        api.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            for expected_base in (BASE, BASE, "c"*40):
                self.assertEqual(reconcile(api, "o/r", "main", "owner", path, [],
                                           target=(9, HEAD, expected_base)), [])
        exact = [call for call in api.graphql.call_args_list if "number" in call.args[1]]
        fair = [call for call in api.graphql.call_args_list if "order" in call.args[1]]
        self.assertEqual(len(exact), 3)  # Stale merge intent is re-read before scope classification.
        self.assertEqual(len(fair), 1)  # A wake burst pays for only one fair slice.
        self.assertTrue(all(call.args[1]["order"] == {"field": "CREATED_AT", "direction": "ASC"}
                            and call.args[1]["limit"] == 2 for call in fair))
        self.assertEqual(sent, [("actions/workflows/merge-approved.yml/dispatches",
                                 {"ref": "main", "inputs": {"pr": "9", "head": HEAD, "base": BASE}})])
        pause.assert_called_once_with(8)
        self.assertEqual(trusted.call_count, 2)

    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route", return_value=None)
    @patch("review_sweep.datetime", wraps=datetime)
    def test_valid_and_stale_target_bursts_advance_persisted_fair_cursor_within_budget(self, clock, classify, website):
        clock.now.return_value = NOW
        def waiting(number):
            row = dict(item(number), state="OPEN", baseRefName="main")
            row["comments"]["nodes"] = [{"author": {"login": BOT, "__typename": "User"},
                "body": NATIVE_REQUEST + "\n\n" + MARKER.format(head=HEAD, base=BASE),
                "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
            return row
        for scenario in ("current", "changed-head", "changed-base", "missing-pr"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as folder:
                scans, api = [], Mock()
                def query(text, variables):
                    if "number" in variables:
                        target = None if scenario == "missing-pr" else waiting(99)
                        if scenario == "changed-head":
                            target["headRefOid"] = "f" * 40
                        return {"data": {"repository": {"pullRequest": target}}}
                    self.assertEqual(variables["order"], {"field": "CREATED_AT", "direction": "ASC"})
                    self.assertEqual(variables["limit"], 2)
                    after = int(variables["after"] or 0)
                    numbers = [after + 1, after + 2]
                    scans.extend(numbers)
                    return {"data": {"repository": {"pullRequests": {
                        "edges": [{"cursor": str(n), "node": waiting(n)} for n in numbers],
                        "pageInfo": {"hasNextPage": after < 4}}}}}
                def request(endpoint, payload=None):
                    self.assertIsNone(payload)  # No stale target or fair waiting PR can mutate anything.
                    self.assertEqual(endpoint, "git/ref/heads/main")
                    return {"object": {"sha": BASE}}
                api.graphql.side_effect = query
                api.request.side_effect = request
                path = Path(folder) / "state.json"
                for tick, expected_cursor in ((0, "2"), (1, "2"), (61, "4")):
                    summary = []
                    expected_base = "c" * 40 if scenario == "changed-base" else BASE
                    with patch("review_sweep.time.time", return_value=NOW.timestamp() + tick):
                        self.assertEqual(reconcile(api, "o/r", "main", "owner", path, summary,
                                                   target=(99, HEAD, expected_base)), [])
                    self.assertEqual(json.loads(path.read_text())["cursor"], expected_cursor)
                    count = int(summary[0].split()[0])
                    self.assertEqual(count, (1 if scenario == "current" else 0) + (0 if tick == 1 else 2))
                    self.assertLessEqual(count, 4)
                self.assertEqual(scans, [1, 2, 3, 4])
                self.assertEqual(api.reserve, 150)
                self.assertEqual(api.quota_preflight.call_count, 3)

    @patch("review_sweep.owner_website_change", return_value=False)
    @patch("review_sweep.project_admin_route", return_value=None)
    @patch("merge_approved.trusted_run", return_value=True)
    def test_target_and_fair_slice_share_one_merge_budget_and_deduplicate_cursor_target(self, trusted, classify, website):
        def accepted(number):
            row = dict(item(number, state="SUCCESS"), state="OPEN", baseRefName="main")
            row["commits"]["nodes"][0]["commit"]["status"]["context"]["updatedAt"] = (NOW + timedelta(seconds=1)).isoformat()
            row["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
                "body": f"/orchestrateur accepter {HEAD} {BASE}\nLe seuil et toutes ses exceptions sont conservés dans le cas indépendant.",
                "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
            return row
        api, writes = Mock(), []
        def query(text, variables):
            if "number" in variables:
                return {"data": {"repository": {"pullRequest": accepted(1)}}}
            return {"data": {"repository": {"pullRequests": {
                "edges": [{"cursor": str(n), "node": accepted(n)} for n in (1, 2)],
                "pageInfo": {"hasNextPage": True}}}}}
        def request(endpoint, payload=None):
            if payload:
                writes.append((endpoint, payload))
                return
            if endpoint == "git/ref/heads/main":
                return {"object": {"sha": BASE}}
            if endpoint.startswith("pulls/"):
                return {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}}
            self.fail(endpoint)
        api.graphql.side_effect = query
        api.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            path, summary = Path(folder) / "state.json", []
            self.assertEqual(reconcile(api, "o/r", "main", "owner", path, summary, target=(1, HEAD, BASE)), [])
            self.assertEqual(json.loads(path.read_text())["cursor"], "2")
            self.assertTrue(summary[0].startswith("2 PR ouvertes examinées"))
        self.assertEqual(writes, [("actions/workflows/merge-approved.yml/dispatches",
                                  {"ref": "main", "inputs": {"pr": "1", "head": HEAD, "base": BASE}})])
        trusted.assert_called_once()


class MergeAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.api, self.state = Mock(), {}
        self.rows, self.reads, self.writes = [], [], []
        self.api.request.side_effect = self.request
        self.clock = self.enterContext(patch("review_sweep.datetime", wraps=datetime))
        self.clock.now.return_value = NOW
        self.enterContext(patch("review_sweep.owner_website_change", return_value=False))
        self.enterContext(patch("review_sweep.project_admin_route", return_value=None))
        self.enterContext(patch("merge_approved.trusted_run", return_value=True))

    def accepted(self, number, merge_state="CLEAN", gate_state="SUCCESS"):
        row = dict(item(number, state=gate_state), state="OPEN", baseRefName="main",
                   mergeStateStatus=merge_state, createdAt=NOW.isoformat(), changedFiles=1,
                   author={"login": "author"}, headRepository={"nameWithOwner": "author/r"},
                   files={"nodes": [{"path": f"contributions/simplify/lot-{number:012d}.json", "changeType": "ADDED"}],
                          "pageInfo": {"hasNextPage": False}})
        gate = row["commits"]["nodes"][0]["commit"]["status"]["context"]
        gate["updatedAt"] = (NOW - timedelta(seconds=1)).isoformat()
        if gate_state == "FAILURE":
            gate["description"] = "Actualiser la branche de la PR depuis main."
        row["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur accepter {HEAD} {BASE}\nLe seuil et toutes ses exceptions sont conservés dans le cas indépendant.",
            "createdAt": (NOW - timedelta(seconds=2)).isoformat(),
            "updatedAt": (NOW - timedelta(seconds=2)).isoformat()}]
        self.rows.append(row)
        return row

    def request(self, path, payload=None):
        if payload is not None:
            self.assertEqual(path, "actions/workflows/merge-approved.yml/dispatches")
            self.writes.append(payload["inputs"])
            return
        self.reads.append(path)
        if path == "git/ref/heads/main":
            return {"object": {"sha": BASE}}
        if path.startswith("pulls/"):
            return {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}}
        self.fail(path)

    def inspect(self, seconds=0, **options):
        self.clock.now.return_value = NOW + timedelta(seconds=seconds)
        self.summary = []
        self.assertEqual(sweep(self.api, "o/r", "main", "owner", self.rows, self.summary,
                               state=self.state, base=BASE, **options), [])

    def test_blocked_a_yields_to_b_then_resumes_once_without_losing_acceptance(self):
        for merge_state in ("BLOCKED", "DIRTY", "UNKNOWN"):
            with self.subTest(merge_state=merge_state):
                self.rows, self.state, self.writes, self.reads = [], {}, [], []
                a = self.accepted(1, merge_state)
                self.accepted(2)
                self.inspect()
                self.assertEqual(self.writes, [{"pr": "2", "head": HEAD, "base": BASE}])
                retained = self.state["substantive_reviews"]["1"]
                self.assertEqual(retained["state"], "accepted_waiting_merge")
                self.assertEqual(retained["merge_state"], merge_state)
                self.assertEqual(retained["merge_deferred_reason"], "github_" + merge_state.lower())
                self.assertEqual(retained["observed_at"], NOW.isoformat())
                self.assertNotIn("merge-approved.yml:1", self.state["dispatches"])
                self.assertFalse(any(path.startswith("pulls/1") for path in self.reads))
                a["mergeStateStatus"] = "CLEAN"
                self.inspect(1)
                self.assertEqual([row["pr"] for row in self.writes], ["2", "1"])
                self.assertNotIn("merge_deferred_reason", self.state["substantive_reviews"]["1"])
                self.inspect(2)
                self.assertEqual([row["pr"] for row in self.writes], ["2", "1"])
                self.assertFalse(any(path.startswith("actions/runs?") for path in self.reads))

    def test_existing_sync_and_optional_check_routes_still_reach_the_worker(self):
        for merge_state, gate_state in (("BLOCKED", "FAILURE"), ("BEHIND", "FAILURE"),
                                        ("BEHIND", "SUCCESS"), ("UNSTABLE", "SUCCESS")):
            with self.subTest(merge_state=merge_state, gate_state=gate_state):
                self.rows, self.state, self.writes = [], {}, []
                self.accepted(1, merge_state, gate_state)
                self.inspect()
                self.assertEqual(self.writes, [{"pr": "1", "head": HEAD, "base": BASE}])

    def test_blocked_target_does_not_consume_the_fair_slice_admission(self):
        self.accepted(1, "BLOCKED")
        self.accepted(2)
        self.inspect(merge_only_numbers=(1,))
        self.assertEqual(self.writes, [{"pr": "2", "head": HEAD, "base": BASE}])

    def test_blocked_state_does_not_suppress_repair_of_a_stale_gate(self):
        a = self.accepted(1, "BLOCKED")
        a["commits"]["nodes"][0]["commit"]["status"]["context"]["targetUrl"] = (
            "https://github.com/o/r/actions/runs/1#base-" + "f" * 40)
        writes = []
        def request(path, payload=None):
            if payload is not None:
                writes.append((path, payload))
                return
            return self.request(path)
        self.api.request.side_effect = request
        self.inspect()
        self.assertEqual(writes, [("actions/workflows/review.yml/dispatches",
                                   {"ref": "main", "inputs": {"pr": "1", "head": HEAD, "base": BASE}})])
        self.assertNotIn("merge_deferred_reason", self.state["substantive_reviews"]["1"])

    def test_existing_dispatch_lease_is_unchanged_when_ci_blocks_then_recovers(self):
        a = self.accepted(1)
        self.inspect()
        lease = deepcopy(self.state["dispatches"]["merge-approved.yml:1"])
        a["mergeStateStatus"] = "BLOCKED"
        self.reads = []
        self.inspect(5)
        self.assertEqual(self.state["dispatches"]["merge-approved.yml:1"], lease)
        a["mergeStateStatus"] = "CLEAN"
        self.inspect(10)
        self.assertEqual(self.state["dispatches"]["merge-approved.yml:1"], lease)
        self.assertEqual(self.writes, [{"pr": "1", "head": HEAD, "base": BASE}])
        self.assertEqual(self.reads, [])  # No probe of an incomplete run inventory or extra dispatch.

    def test_post_merge_wake_purges_terminal_acceptance_and_keeps_fair_cursor_and_backoff(self):
        old_base = "a" * 40
        event = {"inputs": {"mode": "merge", "pr": "99", "head": HEAD, "base": old_base}}
        for backoff in (None, "soft", "hard"):
            with self.subTest(backoff=backoff), tempfile.TemporaryDirectory() as folder:
                self.rows, self.state, self.writes, self.reads = [], {}, [], []
                self.api.reset_mock()
                target = self.accepted(99)
                history = [comment("owner", target["comments"]["nodes"][0]["body"].replace(BASE, old_base))]
                observe_review(self.state, "o/r", target, old_base, history,
                               (history[0], HEAD, old_base, "accepter"), "accepter", NOW, False)
                self.state["cursor"] = "7"
                if backoff:
                    self.state.update(retry_at=NOW.timestamp() + 3600, retry_kind=backoff)
                target["state"] = "MERGED"
                def query(text, variables):
                    if "number" in variables:
                        self.assertEqual(variables["number"], 99)
                        return {"data": {"repository": {"pullRequest": target}}}
                    self.assertEqual(variables["order"], {"field": "CREATED_AT", "direction": "ASC"})
                    self.assertEqual((variables["after"], variables["limit"]), ("7", 2))
                    edges = []
                    for number in (8, 9):
                        row = dict(item(number), state="OPEN", baseRefName="main")
                        row["comments"]["nodes"] = [{"author": {"login": BOT, "__typename": "User"},
                            "body": NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD, base=BASE),
                            "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
                        edges.append({"cursor": str(number), "node": row})
                    return {"data": {"repository": {"pullRequests": {
                        "edges": edges, "pageInfo": {"hasNextPage": True}}}}}
                self.api.graphql.side_effect = query
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(self.state))
                with patch("review_sweep.time.time", return_value=NOW.timestamp()):
                    result = run_event(self.api, "o/r", "main", "owner", path, [], "workflow_dispatch", event)
                saved = json.loads(path.read_text())
                self.assertEqual(result, ["quota"] if backoff else [])
                self.assertEqual(self.writes, [])
                self.assertEqual(self.api.graphql.call_count, 0 if backoff else 2)
                self.assertEqual(saved["cursor"], "7" if backoff else "9")
                if backoff:
                    self.assertIn("99", saved["substantive_reviews"])
                    self.assertEqual(saved["retry_at"], NOW.timestamp() + 3600)
                    self.assertEqual(self.reads, [] if backoff == "hard" else ["git/ref/heads/main"])
                else:
                    self.assertNotIn("99", saved["substantive_reviews"])
                    worklist = json.loads(path.with_name("review-worklist.json").read_text())
                    self.assertNotIn(99, [row["pr"] for row in worklist["items"]])

    def remember_acceptance(self, row, seconds=0):
        verdict = row["comments"]["nodes"][0]
        history = [{"body": verdict["body"], "user": {"login": "owner"},
                    "created_at": verdict["createdAt"], "updated_at": verdict["updatedAt"]}]
        observe_review(self.state, "o/r", row, BASE, history,
                       (history[0], HEAD, BASE, "accepter"), "accepter", NOW + timedelta(seconds=seconds), False)

    def prepare_persisted_queue(self):
        self.priority_prs = {row["number"]: row for row in self.rows}
        self.priority_queries, self.priority_dispatches = [], []
        def query(text, variables):
            self.priority_queries.append(dict(variables))
            if "number" in variables:
                row = self.priority_prs.get(variables["number"])
                if isinstance(row, Exception):
                    raise row
                return {"data": {"repository": {"pullRequest": row}}}
            if variables["order"]["field"] == "UPDATED_AT":
                return {"data": {"repository": {"pullRequests": {
                    "edges": [], "pageInfo": {"hasNextPage": False}}}}}
            after = int(variables["after"] or 0)
            self.assertEqual(variables["limit"], 2)
            edges = []
            for offset in (after + 1, after + 2):
                row = dict(item(1000 + offset), state="OPEN", baseRefName="main")
                row["comments"]["nodes"] = [{"author": {"login": BOT, "__typename": "User"},
                    "body": NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD, base=BASE),
                    "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()}]
                edges.append({"cursor": str(offset), "node": row})
            return {"data": {"repository": {"pullRequests": {
                "edges": edges, "pageInfo": {"hasNextPage": True}}}}}
        def request(path, payload=None):
            if payload is not None:
                self.assertIn(path, ("actions/workflows/merge-approved.yml/dispatches",
                                     "actions/workflows/review.yml/dispatches"))
                self.priority_dispatches.append((path, payload["inputs"]))
                return
            if path.startswith("pulls/"):
                row = self.priority_prs[int(path.split("/")[1])]
                return {"state": "open", "draft": False, "head": {"sha": row["headRefOid"]},
                        "base": {"ref": "main", "sha": BASE}}
            return self.request(path)
        self.api.graphql.side_effect = query
        self.api.request.side_effect = request

    def reconcile_persisted(self, path, seconds=0, **options):
        self.clock.now.return_value = NOW + timedelta(seconds=seconds)
        self.summary = []
        with patch("review_sweep.time.time", return_value=NOW.timestamp() + seconds):
            result = reconcile(self.api, "o/r", "main", "owner", path, self.summary, **options)
        self.state = json.loads(path.read_text())
        return result

    def test_next_broad_or_heartbeat_serves_new_acceptance_before_historical_hints_once(self):
        for mode in ({"broad_wake": True}, {"heartbeat": True}):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                self.rows, self.state = [], {}
                for number in range(1, 36):
                    old = self.accepted(number)
                    self.remember_acceptance(old)
                    self.state["substantive_reviews"][str(number)]["last_verdict_at"] = (
                        NOW - timedelta(hours=3)).isoformat()
                    old["state"] = "MERGED"
                fresh = self.accepted(99)
                self.remember_acceptance(fresh)
                self.state.update(last_broad_at=NOW.timestamp()-1, last_inspection_at=NOW.timestamp()-1)
                self.prepare_persisted_queue()
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(self.state))
                self.assertEqual(self.reconcile_persisted(path, **mode), [])
                self.assertEqual(self.priority_queries[0]["number"], 99)
                self.assertEqual(self.state["cursor"], "2")
                self.assertEqual(self.priority_dispatches, [("actions/workflows/merge-approved.yml/dispatches",
                    {"pr": "99", "head": HEAD, "base": BASE})])
                # The delayed exact wake now only confirms the same dispatch;
                # an old terminal hint is removed without delaying this target.
                self.assertEqual(self.reconcile_persisted(path, 1, target=(99, HEAD, BASE)), [])
                self.assertEqual(len(self.priority_dispatches), 1)
                self.assertEqual(self.state["cursor"], "4")
                self.assertNotIn("1", self.state["substantive_reviews"])

    def test_persisted_blocked_a_yields_to_target_b_and_resumes_once_with_fair_budget(self):
        a = self.accepted(1, "BLOCKED")
        self.remember_acceptance(a)
        self.accepted(2)
        self.prepare_persisted_queue()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps(self.state))
            self.assertEqual(self.reconcile_persisted(path, target=(2, HEAD, BASE)), [])
            self.assertEqual(self.summary[0].split()[0], "4")
            self.assertEqual(self.state["cursor"], "2")
            self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2"])
            self.assertEqual(self.state["substantive_reviews"]["1"]["merge_deferred_reason"], "github_blocked")
            a["mergeStateStatus"] = "CLEAN"
            # B gets its rotation turn; the following writer recovers A. No
            # new exact signal for A is needed and the cursor never stops.
            for second in (1, 2, 3):
                self.assertEqual(self.reconcile_persisted(path, second), [])
            self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2", "1"])
            self.assertEqual(self.state["cursor"], "8")
            self.assertEqual(self.api.reserve, 150)

    def test_lost_sync_recheck_recovers_current_head_despite_old_active_dispatch(self):
        from verdict_proof import PROOF_PREFIX
        pr = self.accepted(9)
        self.inspect()  # The old-head worker was admitted before synchronizing.
        new_head = "a" * 40
        pr["headRefOid"] = new_head
        pr["commits"]["nodes"][0]["commit"].update(oid=new_head, status=None)
        self.prepare_persisted_queue()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps(self.state))
            self.assertEqual(self.reconcile_persisted(path), [])
            self.assertEqual(self.priority_dispatches, [("actions/workflows/review.yml/dispatches",
                {"pr": "9", "head": new_head, "base": BASE})])
            gate = deepcopy(item(9, state="SUCCESS")["commits"]["nodes"][0]["commit"]["status"])
            gate["context"].update(description=PROOF_PREFIX + "f" * 64, updatedAt=NOW.isoformat())
            pr["commits"]["nodes"][0]["commit"]["status"] = gate
            self.assertEqual(self.reconcile_persisted(path, 1), [])
            self.assertEqual(self.reconcile_persisted(path, 2, target=(9, HEAD, BASE)), [])
            self.assertEqual(self.priority_dispatches, [
                ("actions/workflows/review.yml/dispatches", {"pr": "9", "head": new_head, "base": BASE}),
                ("actions/workflows/merge-approved.yml/dispatches", {"pr": "9", "head": new_head, "base": BASE})])
            self.assertEqual(self.state["cursor"], "6")
            self.assertEqual(self.state["substantive_reviews"]["9"]["head"], new_head)

    def test_background_rest_reserve_keeps_accepted_merge_lane_running(self):
        from types import SimpleNamespace
        accepted = self.accepted(9)
        self.remember_acceptance(accepted)
        self.prepare_persisted_queue()
        self.api.usage = SimpleNamespace(remaining={"core": "380"})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps(self.state))
            self.assertEqual(self.reconcile_persisted(path, broad_wake=True), [])
            self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["9"])
            self.assertFalse(any("order" in query for query in self.priority_queries))

    def test_same_target_and_priority_reuses_read_and_repairs_acceptance_without_waiting_for_broad(self):
        pr = self.accepted(9)
        self.remember_acceptance(pr)
        pr["commits"]["nodes"][0]["commit"]["status"] = None
        self.prepare_persisted_queue()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps(self.state))
            self.assertEqual(self.reconcile_persisted(path, target=(9, HEAD, BASE)), [])
            self.assertEqual(len([v for v in self.priority_queries if "number" in v]), 1)
            self.assertEqual(self.priority_dispatches, [("actions/workflows/review.yml/dispatches",
                {"pr": "9", "head": HEAD, "base": BASE})])
            self.assertEqual(self.state["cursor"], "2")

    def test_unreadable_priority_keeps_intent_and_allows_b_then_recovers_once(self):
        for error in (HTTPError("https://api.github.com/graphql", 403, "locked", {}, None),
                      RuntimeError("Échec GraphQL : NOT_FOUND")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as folder:
                self.rows, self.state = [], {}
                a = self.accepted(1)
                self.remember_acceptance(a)
                self.accepted(2)
                self.prepare_persisted_queue()
                self.priority_prs[1] = error
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(self.state))
                self.assertEqual(self.reconcile_persisted(path, target=(2, HEAD, BASE)), [1])
                self.assertEqual(self.state["cursor"], "2")
                self.assertEqual(self.state["substantive_reviews"]["1"]["priority_checked_at"], NOW.timestamp())
                self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2"])
                self.priority_prs[1] = a
                for second in (1, 2, 3):
                    self.assertEqual(self.reconcile_persisted(path, second), [])
                self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2", "1"])

    def test_unavailable_pending_recheck_yields_then_recovers_without_extra_reads(self):
        for error in (HTTPError("https://api.github.com/graphql", 404, "absent", {}, None),
                      RuntimeError("Échec GraphQL : NOT_FOUND")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as folder:
                self.rows, self.state = [], {}
                first = self.accepted(1)
                self.accepted(2)
                self.prepare_persisted_queue()
                self.priority_prs[1] = error
                start = NOW.timestamp() - 600
                self.state["pending_rechecks"] = {
                    "1": {"head": HEAD, "since": start}, "2": {"head": HEAD, "since": start + 1}}
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(self.state))

                def checked():
                    return [row["number"] for row in self.priority_queries if "number" in row]

                self.assertEqual(self.reconcile_persisted(path), [1])
                self.assertEqual(checked(), [1])
                self.assertEqual(self.state["cursor"], "2")
                self.assertEqual(self.state["pending_rechecks"]["1"]["since"], start)
                self.assertEqual(self.priority_dispatches, [])
                self.assertEqual(self.reconcile_persisted(path, 1), [])
                self.assertEqual(checked(), [1, 2])
                self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2"])
                self.assertEqual(self.state["cursor"], "4")
                self.assertEqual(list(self.state["pending_rechecks"]), ["1"])

                self.priority_prs[1] = first
                # The acceptance slot independently observes the completed merge.
                self.priority_prs[2]["state"] = "MERGED"
                self.assertEqual(self.reconcile_persisted(path, 299), [])
                self.assertEqual(checked(), [1, 2, 2])
                self.assertEqual(self.reconcile_persisted(path, 300), [])
                self.assertEqual(checked(), [1, 2, 2, 1])
                self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2", "1"])
                self.assertEqual(self.state["pending_rechecks"], {})

    def test_sparse_inspections_do_not_retry_an_unavailable_pr_ahead_of_waiting_work(self):
        with tempfile.TemporaryDirectory() as folder:
            self.accepted(1)
            self.accepted(2)
            self.prepare_persisted_queue()
            self.priority_prs[1] = RuntimeError("Échec GraphQL : NOT_FOUND")
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({"pending_rechecks": {
                str(n): {"head": HEAD, "since": n} for n in (1, 2)}}))
            self.assertEqual(self.reconcile_persisted(path), [1])
            self.assertEqual(self.reconcile_persisted(path, 600), [])
            self.assertEqual([row[1]["pr"] for row in self.priority_dispatches], ["2"])
            self.assertEqual(self.state["pending_rechecks"]["1"]["since"], 1)

    def test_pending_recheck_quota_failure_still_pauses_the_whole_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            self.accepted(1)
            self.accepted(2)
            self.prepare_persisted_queue()
            stop = GitHubRateLimit("quota")
            stop.retry_at = NOW.timestamp() + 600
            self.priority_prs[1] = stop
            pending = {str(n): {"head": HEAD, "since": n} for n in (1, 2)}
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({"pending_rechecks": pending}))
            with self.assertRaises(GitHubRateLimit):
                self.reconcile_persisted(path)
            self.assertEqual(self.reconcile_persisted(path, 301), ["quota"])
            self.assertEqual(self.state["pending_rechecks"], pending)
            self.assertEqual(self.state["retry_at"], stop.retry_at)
            self.assertEqual(len(self.priority_queries), 1)
            self.assertEqual(self.priority_dispatches, [])

    def test_incomplete_priority_scope_is_retained_and_terminal_or_changed_scope_is_purged(self):
        for change in ("partial", "closed", "draft", "other-file", "corriger"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                self.rows, self.state = [], {}
                pr = self.accepted(9)
                self.remember_acceptance(pr)
                if change == "partial":
                    pr["files"]["pageInfo"]["hasNextPage"] = True
                elif change == "closed":
                    pr["state"] = "MERGED"
                elif change == "draft":
                    pr["isDraft"] = True
                elif change == "other-file":
                    pr["files"]["nodes"][0]["path"] = "scripts/dispatch.py"
                else:
                    pr["comments"]["nodes"][0]["body"] = pr["comments"]["nodes"][0]["body"].replace("accepter", "corriger")
                    gate = pr["commits"]["nodes"][0]["commit"]["status"]["context"]
                    gate.update(state="FAILURE", description="Décision de l’orchestrateur : corriger. Voir sa revue sur la PR.")
                self.prepare_persisted_queue()
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(self.state))
                self.assertEqual(self.reconcile_persisted(path), [])
                saved = self.state["substantive_reviews"].get("9", {})
                self.assertEqual(saved.get("state", "").startswith("accepted_"), change == "partial")
                self.assertEqual(self.priority_dispatches, [])
                self.assertEqual(self.state["cursor"], "2")

    def test_priority_never_spends_background_backoff_or_advances_after_quota_read_failure(self):
        self.remember_acceptance(self.accepted(9))
        self.prepare_persisted_queue()
        for kind in ("soft", "hard"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "state.json"
                self.state.update(cursor="17", retry_at=NOW.timestamp()+3600, retry_kind=kind)
                path.write_text(json.dumps(self.state))
                before = path.read_text()
                self.assertEqual(self.reconcile_persisted(path, broad_wake=True), ["quota"])
                self.assertEqual(path.read_text(), before)
                self.assertEqual(self.priority_queries, [])
        self.state.pop("retry_at")
        self.state.pop("retry_kind")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps(self.state))
            self.priority_prs[9] = GitHubRateLimit("quota")
            with self.assertRaises(GitHubRateLimit):
                self.reconcile_persisted(path)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["cursor"], "17")
            self.assertNotIn("priority_checked_at", saved["substantive_reviews"]["9"])
            self.assertEqual(saved["retry_kind"], "hard")
            self.assertEqual(self.priority_dispatches, [])


REPO = {"id": 1, "full_name": "owner/project"}
FORK = {"id": 2, "full_name": "contributor/project"}
DISPATCH = "actions/workflows/review.yml/dispatches"


def stamp(seconds):
    return (NOW + timedelta(seconds=seconds)).isoformat()


def admission_fixture(number=9, *, source=FORK):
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
        return direct_gate_pending(runs, REPO["full_name"], "main", pr or admission_fixture()[0], BASE, decided_at, now)

    def test_active_signal_delivery_gap_and_active_gate_each_defer_recovery(self):
        for source in (REPO, FORK):
            with self.subTest(source=source):
                pr, signal, gate = admission_fixture(source=source)
                for state in ("queued", "in_progress"):
                    self.assertTrue(self.pending([dict(signal, status=state)], pr=pr))
                completed = dict(signal, status="completed", conclusion="success", updated_at=stamp(-30))
                self.assertTrue(self.pending([dict(completed, updated_at=stamp(-2))], pr=pr))
                self.assertFalse(self.pending([completed], pr=pr))  # no gate delivered
                for state in ("queued", "in_progress"):
                    self.assertTrue(self.pending([dict(gate, status=state), completed], pr=pr))
                self.assertFalse(self.pending([gate], pr=pr))  # generic run title has no PR head

    def test_requires_trusted_signal_and_explicit_link_to_exact_pair(self):
        _, signal, _ = admission_fixture()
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
        self.assertFalse(self.pending([admission_fixture(10)[1]]))  # different PR, same commits
        self.assertFalse(self.pending([signal], pr=dict(admission_fixture()[0], headRepository=None)))

    def test_after_delivery_gap_only_current_active_direct_gate_can_defer(self):
        _, signal, gate = admission_fixture()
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
        _, signal, gate = admission_fixture()
        completed = dict(signal, status="completed", conclusion="success", updated_at=stamp(-30))
        for runs in ([signal], [gate, completed]):
            with self.subTest(runs=len(runs)):
                self.assertTrue(self.pending(runs, decided_at=NOW - timedelta(seconds=41)))
                for seconds in (40, 1):
                    self.assertFalse(self.pending(runs, decided_at=NOW - timedelta(seconds=seconds)))
                self.assertFalse(self.pending(runs, now=NOW + timedelta(seconds=81)))

    def test_newer_completed_or_failed_run_ends_deferral_even_with_old_active_peers(self):
        _, signal, gate = admission_fixture()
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
        pr, signal, _ = admission_fixture(number)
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

    def test_live_pr_disconnect_reports_only_that_pr_and_continues_without_retry(self):
        for number in (9, 10):
            self.add(number)["updatedAt"] = stamp(-1200)
        def request(endpoint, payload=None):
            if endpoint == "pulls/9":
                self.reads.append(endpoint)
                raise RemoteDisconnected("Remote end closed connection without response")
            return self.request(endpoint, payload)
        self.api.request.side_effect = request
        summary = []
        self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, summary,
                               state=self.state, base=BASE), [9])
        self.assertIn("- #9 · incident GitHub (RemoteDisconnected)", summary)
        self.assertEqual(self.reads.count("pulls/9"), 1)
        self.assertNotIn("review.yml:9", self.state["dispatches"])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "10", "head": HEAD, "base": BASE}})])

    def test_live_pr_disconnect_handling_excludes_quota_and_ambiguous_dispatch(self):
        self.add(9)["updatedAt"] = stamp(-1200)
        self.api.request.side_effect = GitHubRateLimit("quota")
        with self.assertRaises(GitHubRateLimit):
            self.inspect()
        def request(endpoint, payload=None):
            result = self.request(endpoint, payload)
            if payload is not None:
                raise RemoteDisconnected()
            return result
        self.api.request.side_effect = request
        with self.assertRaises(RemoteDisconnected):
            self.inspect()
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])

    def test_overdue_native_request_is_recoverable_work_without_more_api_reads_or_comments(self):
        pr = self.add(9)
        pr["commits"]["nodes"][0]["commit"]["status"] = item()["commits"]["nodes"][0]["commit"]["status"]
        request = pr["comments"]["nodes"][0]
        request.update(createdAt=stamp(-5400), updatedAt=stamp(-5400),
                       body=NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD, base="a"*40))
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.writes, [])
        work = self.state["substantive_reviews"]["9"]
        self.assertEqual(work["state"], "review_overdue")
        self.assertEqual(work["base"], BASE)
        self.assertFalse(work["request_matches_pair"])
        self.assertIsNone(work["last_verdict"])

    def pending_first_review(self):
        pr = self.add(9)
        pr["updatedAt"] = stamp(-1200)
        pr["commits"]["nodes"][0]["commit"]["status"] = deepcopy(item()["commits"]["nodes"][0]["commit"]["status"])
        gate = pr["commits"]["nodes"][0]["commit"]["status"]["context"]
        gate["targetUrl"] = f"https://github.com/{REPO['full_name']}/actions/runs/1#base-{'a'*40}"
        pr["comments"]["nodes"][0].update(createdAt=stamp(-5400), updatedAt=stamp(-5400),
            body=NATIVE_REQUEST + "\n" + MARKER.format(head=HEAD, base="a"*40))
        return pr, gate

    def v2_replay_filing(self):
        pr, gate = self.pending_first_review()
        pr["files"]["nodes"][0]["changeType"] = "MODIFIED"
        self.state["simplify_lane"] = {"rows": {"9": {
            "pr": 9, "unit": "lot", "owner": "contributor", "stage": "v2"}}}
        return pr, gate

    def test_replay_tracks_actual_gate_through_moving_bases_without_minting_admission(self):
        from review_sweep import review_admission
        pr, gate = self.v2_replay_filing()
        # The bot's first request predates the last successful technical check.
        gate["targetUrl"] = f"https://github.com/{REPO['full_name']}/actions/runs/12#base-{BASE}"
        self.assertEqual(self.inspect(), [])
        self.state["worklist_main_sha"] = "b" * 40
        rows, _ = review_worklist(self.state, NOW)
        self.assertEqual(rows[0]["first_review_gate_base"], BASE)
        self.assertEqual(rows[0]["first_review_gate_at"], gate["updatedAt"])
        self.assertFalse(rows[0]["first_review_ready"])
        self.assertEqual(review_admission(rows, "b" * 40, NOW)["candidates"], [])
        self.state["pending_rechecks"] = {"9": {"head": HEAD, "since": 1}}
        for n in range(2):
            base = str(n+3) * 40
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", [pr], [],
                                   base=base, state=self.state, simplify_recheck_numbers=(9,) if n else ()), [])
            row = self.state["substantive_reviews"]["9"]
            self.assertEqual(row["gate_repair_deferred"], "first_review_replay")
            self.assertTrue(row["gate_repair_required"])
            self.assertFalse(row["first_review_ready"])
            self.assertEqual(row["waiting_since"], stamp(-5400))
            self.assertEqual(row["first_review_gate_base"], BASE)
        self.assertEqual((self.reads, self.writes, self.state["pending_rechecks"]), ([], [], {}))

    def test_replay_does_not_reset_fallback_delay_or_block_explicit_recheck(self):
        pr, gate = self.v2_replay_filing()
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [])
        self.clock.now.return_value = NOW + timedelta(minutes=16)
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])
        self.state.pop("dispatches", None)
        self.state.pop("last_background_repair_at", None)
        self.clock.now.return_value = NOW
        self.assertEqual(self.inspect(recheck_numbers=(9,)), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH, DISPATCH])

    def missed_first_dispatch(self):
        # #11173 still showed its much older status after the green refresh.
        pr, gate = self.v2_replay_filing()
        gate["updatedAt"] = stamp(-3600)
        old = "4" * 40
        self.api.usage.remaining = {"core": "1000"}
        self.clock.now.return_value = NOW - timedelta(seconds=179.75)
        with patch("orchestrator_gate.base_tip", return_value=old):
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base=old, recheck_numbers=(9,)), [])
        self.assertEqual([body["inputs"]["base"] for _, body in self.writes], [old])
        self.writes.clear()
        self.reads.clear()
        self.clock.now.return_value = NOW
        run = admission_fixture()[2]
        run.update(event="workflow_dispatch", display_title=f"revue #9 {HEAD} {old}",
                   workflow_id=42, head_sha=old, status="completed", conclusion="success",
                   created_at=stamp(-180), updated_at=stamp(-140))
        self.runs[:] = [run]
        self.state["worklist_main_sha"] = BASE
        lane = self.state["simplify_lane"]
        lane.update(refreshed_at=NOW.timestamp(), checked={"9": NOW.timestamp() - 179.75})
        lane["rows"]["10"] = dict(lane["rows"]["9"], pr=10)
        return pr, gate, run

    def test_missed_first_gate_uses_one_existing_slot_and_one_retarget(self):
        pr, gate, run = self.missed_first_dispatch()
        tick = NOW.timestamp()
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick)["pr"], 9)
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick + 1)["pr"], 10)
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": BASE}})])
        self.assertEqual(len(self.reads), 3)
        row = self.state["substantive_reviews"]["9"]
        self.assertFalse(row["first_review_ready"])
        self.assertEqual(row["first_review_gate_base"], "a" * 40)
        self.assertEqual(row["waiting_since"], stamp(-5400))
        self.reads.clear()
        self.state = json.loads(json.dumps(self.state))
        self.runs[:] = [dict(run, head_sha=BASE, display_title=f"revue #9 {HEAD} {BASE}",
                            created_at=stamp(1), updated_at=stamp(40))]
        for lag in (150, 300, 610, 1200):
            self.clock.now.return_value = NOW + timedelta(seconds=lag)
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base="7" * 40, recheck_numbers=(9,)), [])
        self.assertEqual((len(self.writes), self.reads), (1, []))

    def test_missed_first_gate_requires_unique_terminal_dispatch_and_no_competitor(self):
        pr, gate, run = self.missed_first_dispatch()
        original = deepcopy(self.state)
        for runs in ([], [dict(run, status="in_progress")], [dict(run, conclusion="failure")],
                     [dict(run, head_repository=FORK)], [dict(run, updated_at=stamp(-5))],
                     [run, dict(run, id=999)], [run, dict(run, status="queued", display_title="revue #9")],
                     [run, dict(run, status="queued", display_title=f"revue #9 {'f'*40} {BASE}")],
                     [run, admission_fixture()[1]],
                     [run, dict(run, display_title=f"revue #9 {HEAD} {BASE}", head_sha=BASE)]):
            with self.subTest(runs=runs):
                self.state = deepcopy(original)
                self.runs[:] = runs
                self.reads.clear()
                for lag in (0, 60, 300, 900):
                    self.clock.now.return_value = NOW + timedelta(seconds=lag)
                    self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
                self.assertEqual(len(self.reads), 1)
                self.assertTrue(self.reads[0].startswith("actions/runs?"))
                self.assertEqual(self.writes, [])

    def test_missed_first_gate_keeps_general_suppression_and_freshness_guards(self):
        pr, gate, run = self.missed_first_dispatch()
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.inspect(critical_only=True), [])
        for remaining in ({}, {"core": "400"}, {"core": "404"}):
            self.api.usage.remaining = remaining
            self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.api.usage.remaining = {"core": "1000"}
        original = deepcopy(self.state)
        for updated in (stamp(-110), stamp(-1800 + 1), None):
            self.state = deepcopy(original)
            gate["updatedAt"] = updated
            self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        gate.update(updatedAt=stamp(-3600), targetUrl=f"https://github.com/{REPO['full_name']}/actions/runs/4#base-{'4'*40}")
        self.state = deepcopy(original)
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual((self.reads, self.writes), ([], []))

    def test_missed_first_gate_keeps_quota_and_live_pair_checks(self):
        self.missed_first_dispatch()
        original = deepcopy(self.state)
        with patch("orchestrator_gate.base_tip", return_value="9" * 40):
            self.assertEqual(self.inspect(recheck_numbers=(9,)), [])
        for endpoint in ("actions/runs?", "git/ref/heads/"):
            self.state = deepcopy(original)
            self.api.usage.remaining = {"core": "1000"}
            def drop(path, payload=None):
                result = self.request(path, payload)
                if path.startswith(endpoint):
                    self.api.usage.remaining["core"] = "400"
                return result
            self.api.request.side_effect = drop
            self.assertEqual(self.inspect(recheck_numbers=(9,)), [])
        self.state = deepcopy(original)
        self.api.usage.remaining = {"core": "1000"}
        self.api.request.side_effect = GitHubRateLimit("quota")
        with self.assertRaises(GitHubRateLimit):
            self.inspect(recheck_numbers=(9,))
        self.assertEqual(self.writes, [])

    def test_replay_cannot_delay_a_new_verdict(self):
        pr, gate = self.v2_replay_filing()
        self.assertEqual(self.inspect(), [])
        pr["comments"]["nodes"].append({"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur corriger {HEAD} {BASE}\nExemple de divergence confirmé après revue de la nouvelle base.",
            "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()})
        self.assertEqual(self.inspect(), [])
        self.assertNotIn("first_review_gate_base", self.state["substantive_reviews"]["9"])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])

    def test_first_review_repair_is_immediate_then_coalesced_across_main_advances(self):
        pr, gate = self.pending_first_review()
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": BASE}})])
        self.reads.clear()
        for number in range(2, 12):
            base = f"{number:040x}"
            self.clock.now.return_value = NOW + timedelta(minutes=number)
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base=base), [])
            work = self.state["substantive_reviews"]["9"]
            self.assertEqual(work["base"], base)
            self.assertEqual(work["state"], "review_overdue")
            self.assertEqual(work["waiting_since"], stamp(-5400))
            self.assertTrue(work["gate_repair_required"])
            self.assertEqual(work["gate_repair_deferred"], "repair_in_flight")
            self.assertFalse(work["first_review_ready"])
        self.assertEqual(self.reads, [])
        self.assertEqual(len(self.writes), 1)
        self.writes.clear()
        # A real decision cannot inherit the old pending status. Its exact
        # current pair must go through the trusted gate before any merge.
        pr["comments"]["nodes"].append({"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur accepter {HEAD} {BASE}\nLa règle et ses exceptions donnent la même issue dans le cas indépendant.",
            "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()})
        self.clock.now.return_value = NOW
        self.assertEqual(self.inspect(), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])
        self.assertNotIn("gate_repair_deferred", self.state["substantive_reviews"]["9"])

    def test_blocked_oldest_yields_to_ready_filing_and_resumes_at_original_age(self):
        first, gate = self.pending_first_review()
        second = deepcopy(first)
        second["number"] = 10
        second["comments"]["nodes"][0]["createdAt"] = stamp(-3600)
        second["commits"]["nodes"][0]["commit"]["status"]["context"]["targetUrl"] = (
            f"https://github.com/{REPO['full_name']}/actions/runs/2#base-{BASE}")
        self.rows.append(second)
        def order():
            return [r["pr"] for r in review_worklist(self.state, NOW)[0]]
        self.inspect()
        self.inspect()
        self.assertEqual(order(), [10, 9])
        self.assertTrue(self.state["substantive_reviews"]["10"]["first_review_ready"])
        self.assertFalse(self.state["substantive_reviews"]["9"]["first_review_ready"])
        gate["targetUrl"] = f"https://github.com/{REPO['full_name']}/actions/runs/3#base-{BASE}"
        self.inspect()
        self.assertEqual(order(), [9, 10])
        self.assertTrue(self.state["substantive_reviews"]["9"]["first_review_ready"])
        self.assertEqual(self.state["substantive_reviews"]["9"]["waiting_since"], stamp(-5400))
        self.assertIsNone(self.state["substantive_reviews"]["9"]["last_verdict"])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])

    def test_one_old_gate_repair_per_pass_and_lost_dispatch_retries_after_expiry(self):
        first, _ = self.pending_first_review()
        self.rows.append(dict(deepcopy(first), number=10))
        self.inspect()
        self.assertEqual(self.state["substantive_reviews"]["10"]["gate_repair_deferred"], "repair_budget")
        self.inspect()
        self.assertEqual([payload["inputs"]["pr"] for _, payload in self.writes], ["9"])
        self.clock.now.return_value = NOW + timedelta(seconds=61)
        self.inspect()
        self.assertEqual([payload["inputs"]["pr"] for _, payload in self.writes], ["9", "10"])
        self.clock.now.return_value = NOW + timedelta(minutes=31)
        self.inspect()
        self.assertEqual([payload["inputs"]["pr"] for _, payload in self.writes], ["9", "10", "9"])
        self.assertTrue(all(path == DISPATCH for path, _ in self.writes))

    def test_recheck_wake_does_not_replay_semantic_waits_after_main_advances(self):
        # A gate that is still waiting for review wakes the queue. That wake must
        # not re-run the next open filing merely because its status names the
        # previous main: doing so walks every open PR and exhausts the hourly budget.
        first, gate = self.pending_first_review()
        second = dict(deepcopy(first), number=10)
        self.rows.append(second)
        self.inspect(refresh_base_drift=False)
        self.assertEqual(self.writes, [])
        gate["state"] = "ERROR"
        gate["description"] = "Contrôle indisponible."
        self.inspect(refresh_base_drift=False, recheck_numbers=(9,))
        self.assertEqual([payload["inputs"]["pr"] for _, payload in self.writes], ["9"])

    def test_first_review_deferral_never_hides_changed_head_error_untrusted_status_or_correction(self):
        for change in ("new-head", "missing-request", "error", "transient", "untrusted", "actor-type", "foreign-run",
                       "wrong-commit", "corriger", "ambiguous", "explicit-recheck"):
            with self.subTest(change=change):
                self.rows.clear()
                self.runs.clear()
                self.reads.clear()
                self.writes.clear()
                self.state.clear()
                pr, gate = self.pending_first_review()
                if change == "new-head":
                    pr["comments"]["nodes"][0]["body"] = NATIVE_REQUEST + "\n" + MARKER.format(head="c"*40, base=BASE)
                elif change == "missing-request":
                    pr["comments"]["nodes"] = []
                elif change == "error":
                    gate.update(state="ERROR", description="Incident GitHub.")
                elif change == "transient":
                    gate["description"] = "Contrôle en cours."
                elif change == "untrusted":
                    gate["creator"]["login"] = "other"
                elif change == "actor-type":
                    gate["creator"] = {"login": BOT, "__typename": "User"}
                elif change == "foreign-run":
                    gate["targetUrl"] = f"https://github.com/other/repo/actions/runs/1#base-{'a'*40}"
                elif change == "wrong-commit":
                    pr["commits"]["nodes"][0]["commit"]["oid"] = "c"*40
                elif change in ("corriger", "ambiguous"):
                    action = "corriger" if change == "corriger" else "invalide"
                    pr["comments"]["nodes"].append({"author": {"login": "owner", "__typename": "User"},
                        "body": f"/orchestrateur {action} {HEAD} {BASE}\nLa condition décisive ne figure pas dans le cas de contrôle.",
                        "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()})
                self.assertEqual(self.inspect(recheck_numbers=(9,) if change == "explicit-recheck" else ()), [])
                self.assertTrue(any(path == DISPATCH for path, _ in self.writes))
                self.assertFalse(any("merge-approved" in path for path, _ in self.writes))
                self.assertNotIn("gate_repair_deferred", self.state["substantive_reviews"]["9"])

    def pending_corrected_review(self):
        pr, gate = self.pending_first_review()
        gate["description"] = CORRECTED_REVIEW
        pr["comments"]["nodes"].insert(0, {"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur corriger {'c'*40} {'a'*40}\nLa condition décisive doit être précisée dans les deux issues du cas.",
            "createdAt": stamp(-7200), "updatedAt": stamp(-7200)})
        return pr, gate

    def test_targeted_fair_slice_admits_one_initial_and_throttles_the_next(self):
        import review_sweep as worker
        pr, gate = self.pending_first_review()
        pr.update(state="OPEN", baseRefName="main")
        row = dict(pr=9, unit="lot", owner="contributor")
        self.assertTrue(simplify_lane_matches(pr, row, "main"))
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(worker, "simplify_admission_candidate", return_value=row) as choose, \
                patch.object(worker, "candidates", return_value=()), \
                patch.object(worker, "base_tip", return_value=BASE), \
                patch.object(worker.time, "time", return_value=NOW.timestamp()):
            path = Path(folder) / "state.json"
            self.api.graphql.side_effect = lambda q, v: {"data": {"repository": {
                "pullRequest": pr if v["number"] == 9 else None}}}
            for _ in range(2):
                self.assertEqual(reconcile(self.api, worker.REVIEWER_LEASE_REPOSITORY, "main", "owner",
                                           path, [], target=(99, HEAD, BASE)), [])
            self.assertEqual(choose.call_count, 1)
            self.assertEqual([payload["inputs"]["pr"] for _, payload in self.writes], ["9"])

    def test_reserved_simplification_recovers_corrected_old_gate_and_coalesces_head(self):
        pr, gate = self.pending_corrected_review()
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [])  # the ordinary anti-churn path
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual([payload["inputs"]["pr"] for _, payload in self.writes], ["9"])
        self.clock.now.return_value = NOW + timedelta(minutes=2)
        self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                               state=self.state, base="d"*40, simplify_recheck_numbers=(9,)), [])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.state["substantive_reviews"]["9"]["waiting_since"], stamp(-5400))

    def test_reserved_simplification_without_gate_dispatches_without_premature_request(self):
        pr = self.add(9)
        pr["updatedAt"] = stamp(-1200)
        pr["comments"]["nodes"] = []
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": BASE}})])

    def test_reserved_simplification_keeps_direct_gate_deduplication(self):
        self.add(9)  # direct signal for this exact pair is still in flight
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual(self.writes, [])

    def test_reserved_simplification_does_not_replay_rejected_head(self):
        pr, gate = self.pending_corrected_review()
        pr["comments"]["nodes"][0]["body"] = pr["comments"]["nodes"][0]["body"].replace("c"*40, HEAD)
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual(self.writes, [])

    def test_simplify_lane_matches_bot_owner_from_both_author_queries(self):
        import re
        from review_sweep import ONE, PAGE

        row = dict(pr=11101, unit="lot-000018765556", owner="nanocorp-app[bot]")
        pr, _, _ = admission_fixture(row["pr"], source=REPO)
        pr["files"]["nodes"][0]["path"] = f"contributions/simplify/{row['unit']}.json"
        actor = {"login": "nanocorp-app", "__typename": "Bot"}
        for name, query in (("page", PAGE), ("one", ONE)):
            with self.subTest(query=name):
                # Project the PR author, not the nested comment author, onto the requested fields.
                fields = re.search(r"\bauthor\s*\{([^}]*)\}", query.split("comments", 1)[0])[1].split()
                pr["author"] = {key: value for key, value in actor.items() if key in fields}
                self.assertTrue(simplify_lane_matches(pr, row, "main"))
                pr["author"]["__typename"] = "User"
                self.assertFalse(simplify_lane_matches(pr, row, "main"))

    @patch("review_sweep.get_ledger")
    def test_simplify_lane_rotates_only_initial_review_grants_and_caches_snapshot(self, ledger):
        def grant(n, **overrides):
            return dict({"mission": "simplify", "basis": "initial", "status": "review",
                         "unit": "lot", "owner": "contributor", "pr": n}, **overrides)
        ledger.return_value = {"version": 1, "assignments": {
            "1": grant(9), "2": grant(10), "3": grant(11, status="released"),
            "4": grant(12, basis="shorten-x"), "5": grant(13, mission="red-team")}}
        tick = NOW.timestamp()
        a = simplify_admission_candidate(self.api, self.state, tick)
        b = simplify_admission_candidate(self.api, self.state, tick + 60)
        c = simplify_admission_candidate(self.api, self.state, tick + 120, skip={10})
        self.assertEqual([a["pr"], b["pr"], c["pr"]], [10, 9, 9])
        ledger.assert_called_once_with(self.api)
        pr = self.add(9)
        self.assertTrue(simplify_lane_matches(pr, b, "main"))
        pr["files"]["nodes"][0]["path"] = "contributions/red-team/lot.json"
        self.assertFalse(simplify_lane_matches(pr, b, "main"))
        self.api.usage.remaining = {"core": "400"}
        self.assertIsNone(simplify_admission_candidate(self.api, self.state, tick + 360))
        ledger.assert_called_once_with(self.api)

    def test_initial_rotation_prefers_unreserved_head_without_dropping_reserved_work(self):
        tick = NOW.timestamp()
        lane = {"rows": {str(n): {"pr": n} for n in (9, 10)}, "refreshed_at": tick,
                "checked": {"9": tick - 5, "10": tick - 50}}
        self.state["simplify_lane"] = lane
        self.state["substantive_reviews"] = {"10": {"head": HEAD, "last_verdict": None}}
        dispatch = {"pair": [HEAD, BASE, [None, None, None]], "expires": tick + 90}
        self.state["dispatches"] = {"review.yml:10": deepcopy(dispatch)}
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick)["pr"], 9)
        self.assertEqual(lane["checked"]["10"], tick - 50)
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick + 90)["pr"], 10)
        self.assertEqual(self.state["dispatches"]["review.yml:10"], dispatch)
        self.assertFalse(self.writes)

    def test_initial_rotation_uses_the_reservation_written_by_sweep(self):
        pr = self.add(9)
        pr["updatedAt"] = stamp(-1200)
        pr["comments"]["nodes"] = []
        self.assertEqual(self.inspect(simplify_recheck_numbers=(9,)), [])
        self.assertEqual(len(self.writes), 1)
        tick = NOW.timestamp()
        self.state["simplify_lane"] = {"rows": {"9": {"pr": 9}, "8": {"pr": 8}},
                                       "checked": {}, "refreshed_at": tick}
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick + 65)["pr"], 8)
        self.assertEqual(len(self.writes), 1)

    def test_initial_rotation_keeps_live_fallback_and_new_heads(self):
        tick = NOW.timestamp()
        self.state["simplify_lane"] = {"rows": {"10": {"pr": 10}, "9": {"pr": 9}},
                                       "checked": {}, "refreshed_at": tick}
        self.state["substantive_reviews"] = {"10": {"head": HEAD}, "9": {"head": HEAD}}
        self.state["dispatches"] = {f"review.yml:{n}": {
            "pair": [HEAD, BASE, [None, None, None]], "expires": tick + 200} for n in (9, 10)}
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick)["pr"], 10)
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick + 31)["pr"], 9)
        self.state["substantive_reviews"]["9"]["head"] = "e" * 40
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick + 62)["pr"], 9)
        self.assertEqual(simplify_admission_candidate(self.api, self.state, tick + 93, skip={9})["pr"], 10)
        self.assertFalse(self.writes)

    def test_ten_main_advances_do_not_repeat_gate_for_admitted_correction_but_new_verdict_does(self):
        pr, gate = self.pending_corrected_review()
        for number in range(2, 12):
            base = f"{number:040x}"
            self.clock.now.return_value = NOW + timedelta(minutes=number)
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base=base), [])
            work = self.state["substantive_reviews"]["9"]
            self.assertEqual(work["base"], base)
            self.assertEqual(work["state"], "review_overdue")
            self.assertEqual(work["waiting_since"], stamp(-5400))
            self.assertTrue(work["gate_repair_required"])
            self.assertEqual(work["gate_repair_deferred"], "corrected_verdict_pending")
        self.assertEqual(self.reads, [])
        self.assertEqual(self.writes, [])
        pr["comments"]["nodes"].append({"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur accepter {HEAD} {BASE}\nLe cas corrigé et la contre-épreuve conservent toutes les conditions.",
            "createdAt": NOW.isoformat(), "updatedAt": NOW.isoformat()})
        self.clock.now.return_value = NOW
        self.assertEqual(self.inspect(), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])
        self.assertNotIn("gate_repair_deferred", self.state["substantive_reviews"]["9"])

    def test_correction_deferral_requires_trusted_admission_after_the_latest_verdict(self):
        for change in ("new-head", "missing-request", "error", "failure", "transient", "first-review-message",
                       "untrusted", "actor-type", "foreign-run", "wrong-commit", "current-corriger",
                       "old-acceptance", "ambiguous", "edited-verdict", "simultaneous-verdict", "explicit-recheck"):
            with self.subTest(change=change):
                self.rows.clear()
                self.runs.clear()
                self.reads.clear()
                self.writes.clear()
                self.state.clear()
                pr, gate = self.pending_corrected_review()
                previous, request = pr["comments"]["nodes"]
                if change == "new-head":
                    request["body"] = NATIVE_REQUEST + "\n" + MARKER.format(head="f"*40, base=BASE)
                elif change == "missing-request":
                    pr["comments"]["nodes"].remove(request)
                elif change in ("error", "failure"):
                    gate["state"] = change.upper()
                elif change == "transient":
                    gate["description"] = "Contrôle en cours."
                elif change == "first-review-message":
                    gate["description"] = "Dossier conforme. Revue attendue."
                elif change == "untrusted":
                    gate["creator"]["login"] = "other"
                elif change == "actor-type":
                    gate["creator"] = {"login": BOT, "__typename": "User"}
                elif change == "foreign-run":
                    gate["targetUrl"] = f"https://github.com/other/repo/actions/runs/1#base-{'a'*40}"
                elif change == "wrong-commit":
                    pr["commits"]["nodes"][0]["commit"]["oid"] = "f"*40
                elif change == "current-corriger":
                    previous["body"] = previous["body"].replace("c"*40, HEAD)
                elif change == "old-acceptance":
                    previous["body"] = previous["body"].replace("/orchestrateur corriger", "/orchestrateur accepter")
                elif change == "ambiguous":
                    previous["body"] = previous["body"].replace("/orchestrateur corriger", "/orchestrateur invalide")
                elif change in ("edited-verdict", "simultaneous-verdict"):
                    previous["updatedAt"] = NOW.isoformat() if change == "edited-verdict" else gate["updatedAt"]
                self.assertEqual(self.inspect(recheck_numbers=(9,) if change == "explicit-recheck" else ()), [])
                self.assertTrue(any(path == DISPATCH for path, _ in self.writes))
                self.assertFalse(any("merge-approved" in path for path, _ in self.writes))
                self.assertNotIn("gate_repair_deferred", self.state["substantive_reviews"]["9"])

    def recheck_queue(self, target):
        def query(text, variables):
            if "number" in variables:
                self.assertEqual(variables["number"], 9)
                return {"data": {"repository": {"pullRequest": target}}}
            self.assertEqual(variables["order"], {"field": "CREATED_AT", "direction": "ASC"})
            self.assertEqual(variables["limit"], 2)
            after = int(variables["after"] or 0)
            edges = []
            for number in (after + 1, after + 2):
                pr = admission_fixture(number)[0]
                pr["commits"]["nodes"][0]["commit"]["status"] = deepcopy(item()["commits"]["nodes"][0]["commit"]["status"])
                pr["commits"]["nodes"][0]["commit"]["status"]["context"]["targetUrl"] = (
                    f"https://github.com/{REPO['full_name']}/actions/runs/1#base-{BASE}")
                edges.append({"cursor": str(number), "node": pr})
            return {"data": {"repository": {"pullRequests": {
                "edges": edges, "pageInfo": {"hasNextPage": True}}}}}
        self.api.graphql.side_effect = query

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_stale_recheck_preserves_priority_but_only_dispatches_current_pair_once(self, tick):
        pr, _ = self.pending_corrected_review()
        self.recheck_queue(pr)
        with tempfile.TemporaryDirectory() as folder:
            checkpoint = Path(folder) / "checkpoint.json"
            for cursor, scanned in (("2", 3), ("2", 1)):
                summary = []
                self.assertEqual(reconcile(self.api, REPO["full_name"], "main", "owner", checkpoint,
                                           summary, target=(9, HEAD, "a"*40), recheck=True), [])
                state = json.loads(checkpoint.read_text())
                self.assertEqual(state["cursor"], cursor)
                self.assertTrue(any(f"{scanned} PR ouvertes examinées" in line for line in summary))
                self.assertEqual(state["dispatches"]["review.yml:9"]["pair"][:2], [HEAD, BASE])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": BASE}})])
        self.assertEqual(self.api.reserve, 150)
        self.assertEqual(self.api.quota_preflight.call_count, 2)

    def test_recheck_burst_keeps_only_one_pending_and_uses_live_base(self):
        from types import SimpleNamespace
        pr, _ = self.pending_first_review()
        self.api.usage = SimpleNamespace(remaining={"core": "380"})
        self.api.graphql.side_effect = lambda *a: {"data": {"repository": {
            "pullRequest": pr, "pullRequests": {"edges": [], "pageInfo": {"hasNextPage": False}}}}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            for i in range(12):
                latest = f"{i + 20:040x}"
                self.clock.now.return_value = NOW + timedelta(seconds=i)
                with patch("review_sweep.time.time", return_value=NOW.timestamp()+i), patch(
                        "review_sweep.base_tip", return_value=latest):
                    self.assertEqual(reconcile(self.api, REPO["full_name"], "main", "owner", path, [],
                                               target=(9, HEAD, "a"*40), recheck=True), [])
            state = json.loads(path.read_text())
            self.assertEqual(list(state["pending_rechecks"]), ["9"])
            self.assertEqual(self.writes, [])
            # The next paid admission uses the tip observed now, not any of
            # the twelve event bases. A protected revalidation is still needed.
            self.api.usage.remaining["core"] = "1200"
            latest = "e"*40
            live = {"state": "open", "draft": False, "head": {"sha": HEAD},
                    "base": {"ref": "main", "sha": latest}, "title": pr.get("title")}
            self.clock.now.return_value = NOW + timedelta(seconds=70)
            with patch("review_sweep.time.time", return_value=NOW.timestamp()+70), patch(
                    "review_sweep.base_tip", return_value=latest), patch(
                    "review_sweep.live_pr", return_value=live):
                self.assertEqual(reconcile(self.api, REPO["full_name"], "main", "owner", path, [],
                                           target=(9, HEAD, "a"*40), recheck=True), [])
            self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
                "pr": "9", "head": HEAD, "base": latest}})])
            self.assertEqual(json.loads(path.read_text())["pending_rechecks"], {})

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_stale_recheck_preserves_scope_revision_backoff_and_merge_admission_guards(self, tick):
        for change in ("changed-head", "closed", "draft", "branch", "scope", "partial-files", "live-head",
                       "live-base", "soft-backoff", "hard-backoff", "merge-only"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                self.rows.clear()
                self.runs.clear()
                self.reads.clear()
                self.writes.clear()
                self.api.reset_mock()
                pr, _ = self.pending_corrected_review()
                if change == "changed-head":
                    pr["headRefOid"] = "f"*40
                elif change == "closed":
                    pr["state"] = "CLOSED"
                elif change == "draft":
                    pr["isDraft"] = True
                elif change == "branch":
                    pr["baseRefName"] = "other"
                elif change == "scope":
                    pr["files"]["nodes"][0]["path"] = "scripts/review_sweep.py"
                elif change == "partial-files":
                    pr["files"]["pageInfo"]["hasNextPage"] = True
                self.recheck_queue(pr)
                def request(endpoint, payload=None):
                    result = self.request(endpoint, payload)
                    if endpoint == "pulls/9" and change == "live-head":
                        result["head"]["sha"] = "f"*40
                    if endpoint == "git/ref/heads/main" and change == "live-base" and self.reads.count(endpoint) > 1:
                        result["object"]["sha"] = "f"*40
                    return result
                self.api.request.side_effect = request
                checkpoint = Path(folder) / "checkpoint.json"
                backoff = change.endswith("-backoff")
                if backoff:
                    checkpoint.write_text(json.dumps({"retry_at": NOW.timestamp() + 3600,
                                                       "retry_kind": change.split("-")[0], "cursor": "17"}))
                errors = reconcile(self.api, REPO["full_name"], "main", "owner", checkpoint, [],
                                   target=(9, HEAD, "a"*40), recheck=change != "merge-only")
                self.assertEqual(errors, ["quota"] if backoff else [])
                self.assertEqual(self.writes, [])
                if backoff:
                    self.api.quota_preflight.assert_not_called()
                    self.api.request.assert_not_called()
                    self.api.graphql.assert_not_called()
                    self.assertEqual(json.loads(checkpoint.read_text())["cursor"], "17")
                else:
                    self.assertEqual(json.loads(checkpoint.read_text())["cursor"], "2")

    def stale_merge_wake(self):
        pr, gate = self.pending_first_review()
        # The accepted head has a sealed status on the base that just changed.
        from verdict_proof import PROOF_PREFIX
        gate.update(state="SUCCESS", description=PROOF_PREFIX + "f"*64)
        pr["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur accepter {HEAD} {'a'*40}\nLa règle et ses exceptions donnent la même issue dans le cas indépendant.",
            "createdAt": stamp(-2000), "updatedAt": stamp(-2000)}]
        self.recheck_queue(pr)
        event = {"inputs": {"mode": "merge", "pr": "9", "head": HEAD, "base": "a"*40}}
        return pr, gate, event

    def superseded_acceptance(self):
        # #11828: verdict on A, revalidated on B, merge wake on C naming B.
        pr, gate, event = self.stale_merge_wake()
        old = "4" * 40
        self.api.usage.remaining = {"core": "1000"}
        self.clock.now.return_value = NOW - timedelta(seconds=171.75)
        with patch("orchestrator_gate.base_tip", return_value=old):
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base=old, merge_only_numbers=(9,), retarget_merge=True), [])
            gate.update(updatedAt=stamp(-123), targetUrl=f"https://github.com/{REPO['full_name']}/actions/runs/209#base-{old}")
            self.clock.now.return_value = NOW - timedelta(seconds=62)
            with patch("merge_approved.trusted_run", return_value=True):
                self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                       state=self.state, base=old, merge_only_numbers=(9,)), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH, "actions/workflows/merge-approved.yml/dispatches"])
        self.clock.now.return_value = NOW
        self.writes.clear()
        self.reads.clear()
        run = admission_fixture()[2]
        run.update(event="workflow_dispatch", display_title=f"revue #9 {HEAD} {old}",
                   workflow_id=42, head_sha=old, status="completed", conclusion="success",
                   created_at=stamp(-172), updated_at=stamp(-107))
        worker = dict(run, id=210, path=".github/workflows/merge-approved.yml", workflow_id=43,
                      display_title=f"fusion 9 {HEAD} {old}", created_at=stamp(-62), updated_at=stamp(-16))
        self.runs[:] = [run, worker]
        current = {"state": "success", "creator": {"login": BOT, "type": "Bot"}, "context": "orchestrateur/revue",
                   "description": gate["description"], "target_url": gate["targetUrl"], "updated_at": stamp(-123)}
        def request(endpoint, payload=None):
            if endpoint == f"commits/{HEAD}/statuses?per_page=100":
                self.reads.append(endpoint)
                return [current]
            return self.request(endpoint, payload)
        self.api.request.side_effect = request
        event["inputs"]["base"] = old
        self.wake_options = dict(merge_only_numbers=(9,), retarget_merge=True, merge_signal_base=old)
        return pr, gate, event, current

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_superseded_acceptance_dispatches_one_full_gate_on_stale_merge_wake(self, tick):
        pr, gate, event, current = self.superseded_acceptance()
        with tempfile.TemporaryDirectory() as folder:
            checkpoint = Path(folder) / "state.json"
            checkpoint.write_text(json.dumps(self.state))
            for _ in range(2):
                self.assertEqual(run_event(self.api, REPO["full_name"], "main", "owner", checkpoint,
                                           [], "workflow_dispatch", event), [])
            self.state = json.loads(checkpoint.read_text())
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": BASE}})])
        self.assertEqual(sum(r.startswith("actions/runs?") for r in self.reads), 1)
        self.assertTrue(self.state["dispatches"]["review.yml:9"]["accepted_probed"])
        self.assertEqual(self.state["dispatches"]["merge-approved.yml:9"]["pair"][1], "4"*40)
        # Another success on C cannot retarget again on D even if its own merge was requested.
        gate["targetUrl"] = f"https://github.com/{REPO['full_name']}/actions/runs/300#base-{BASE}"
        self.clock.now.return_value = NOW + timedelta(seconds=170)
        self.state["dispatches"]["merge-approved.yml:9"]["pair"][1] = BASE
        self.reads.clear()
        self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [], state=self.state,
                               base="7"*40, merge_only_numbers=(9,), retarget_merge=True, merge_signal_base=BASE), [])
        self.assertEqual((self.reads, len(self.writes)), ([], 1))

    def test_superseded_acceptance_needs_exact_event_and_both_live_reservations(self):
        pr, gate, event, current = self.superseded_acceptance()
        original = deepcopy(self.state)
        for opts in ({}, {"critical_only": True}, {"recheck_numbers": (9,)},
                     dict(self.wake_options, merge_signal_base="3"*40), dict(self.wake_options, retarget_merge=False)):
            self.assertEqual(self.inspect(**opts), [])
        self.state = deepcopy(original)
        self.state["dispatches"]["merge-approved.yml:9"]["expires"] = NOW.timestamp()
        self.assertEqual(self.inspect(**self.wake_options), [])
        self.state = deepcopy(original)
        self.state["dispatches"]["merge-approved.yml:9"]["pair"][2][1] = "different proof"
        self.assertEqual(self.inspect(**self.wake_options), [])
        self.state = deepcopy(original)
        gate["creator"]["__typename"] = "User"
        gate["creator"]["login"] = BOT
        self.assertEqual(self.inspect(**self.wake_options), [])
        self.assertEqual((self.reads, self.writes), ([], []))

    def test_superseded_acceptance_rejects_competing_work_and_untrusted_dispatch(self):
        self.superseded_acceptance()
        original = deepcopy(self.state)
        run, worker = self.runs
        for runs in ([], [dict(run, status="queued")], [dict(run, conclusion="failure")],
                     [dict(run, head_repository=FORK)], [dict(run, head_sha=BASE)], [dict(run, id=200)],
                     [dict(run, updated_at=stamp(-130))], [dict(run, created_at=stamp(-120))],
                     [run, dict(run, id=888)], [run, dict(worker, status="in_progress")],
                     [run, dict(worker, display_title=f"fusion 9 {HEAD} {BASE}")],
                     [run, dict(run, display_title="revue #9", id=305, updated_at=stamp(-5))],
                     [run, dict(run, id=999, display_title=f"revue #9 {HEAD} {BASE}")],
                     [run, admission_fixture()[1]]):
            with self.subTest(runs=runs):
                self.state = deepcopy(original)
                self.runs[:] = runs
                self.reads.clear()
                for _ in range(2):
                    self.assertEqual(self.inspect(**self.wake_options), [])
                self.assertEqual(len(self.reads), 1)
                self.assertEqual(self.writes, [])

    def test_superseded_acceptance_requires_latest_matching_bot_proof(self):
        pr, gate, event, current = self.superseded_acceptance()
        original, saved = deepcopy(self.state), deepcopy(current)
        for change in (dict(state="failure"), dict(context="other"), dict(creator={"type":"User","login":BOT}),
                       dict(description="different proof"), dict(target_url="wrong run"), dict(updated_at=stamp(-10))):
            self.state = deepcopy(original)
            current.update(saved)
            current.update(change)
            self.assertEqual(self.inspect(**self.wake_options), [])
            self.assertEqual(self.writes, [])

    def test_superseded_acceptance_keeps_live_pair_quota_and_backoff(self):
        self.superseded_acceptance()
        original = deepcopy(self.state)
        for balance in ({}, {"core": "400"}, {"core": "405"}):
            self.api.usage.remaining = balance
            self.assertEqual(self.inspect(**self.wake_options), [])
        self.assertEqual(self.reads, [])
        self.api.usage.remaining = {"core": "1000"}
        with patch("orchestrator_gate.base_tip", return_value="9"*40):
            self.assertEqual(self.inspect(**self.wake_options), [])
        read = self.api.request.side_effect
        for endpoint in ("actions/runs?", "commits/", "git/ref/heads/"):
            self.state = deepcopy(original)
            self.api.usage.remaining = {"core": "1000"}
            def drop(path, payload=None):
                result = read(path, payload)
                if path.startswith(endpoint):
                    self.api.usage.remaining["core"] = "400"
                return result
            self.api.request.side_effect = drop
            self.assertEqual(self.inspect(**self.wake_options), [])
        self.state = deepcopy(original)
        self.api.usage.remaining = {"core": "1000"}
        self.api.request.side_effect = GitHubRateLimit("quota")
        with self.assertRaises(GitHubRateLimit):
            self.inspect(**self.wake_options)
        self.assertEqual(self.writes, [])

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_stale_merge_wake_repairs_current_pair_then_consumes_fresh_gate_once(self, tick):
        pr, gate, event = self.stale_merge_wake()
        def request(endpoint, payload=None):
            if endpoint == "actions/runs/2":
                self.reads.append(endpoint)
                return {"id": 2, "repository": REPO, "path": ".github/workflows/review.yml",
                        "head_sha": BASE, "head_branch": "main", "status": "completed", "conclusion": "success"}
            return self.request(endpoint, payload)
        self.api.request.side_effect = request
        target = {"ref": "main", "inputs": {"pr": "9", "head": HEAD, "base": BASE}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            # Duplicate old-base wakes do not spend extra fair slices.
            for step in range(4):
                if step == 2:
                    gate["targetUrl"] = f"https://github.com/{REPO['full_name']}/actions/runs/2#base-{BASE}"
                reads_before = len(self.reads)
                self.assertEqual(run_event(self.api, REPO["full_name"], "main", "owner",
                                           path, [], "workflow_dispatch", event), [])
                self.assertEqual(json.loads(path.read_text())["cursor"], "2")
                if step < 2:
                    self.assertEqual(self.writes, [(DISPATCH, target)])
                    self.assertNotIn("actions/runs/2", self.reads)
                else:
                    self.assertEqual(self.writes, [(DISPATCH, target),
                        ("actions/workflows/merge-approved.yml/dispatches", target)])
                if step in (1, 3):
                    self.assertEqual(self.reads[reads_before:], ["git/ref/heads/main"])
        self.assertEqual(self.reads.count("actions/runs/2"), 1)
        self.assertEqual(len(self.reads), 9)
        self.assertEqual(self.api.graphql.call_count, 5)
        self.assertEqual(self.api.reserve, 150)
        self.assertEqual(self.api.quota_preflight.call_count, 4)

    @patch("review_sweep.time.time", return_value=NOW.timestamp())
    def test_stale_merge_wake_rejects_lost_scope_and_changed_authorization(self, tick):
        for change in ("changed-head", "closed", "draft", "branch", "scope", "partial-files", "live-head",
                       "live-base", "live-draft", "withdrawn", "superseded", "ambiguous", "foreign",
                       "soft-backoff", "hard-backoff"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                self.rows.clear()
                self.runs.clear()
                self.reads.clear()
                self.writes.clear()
                self.api.reset_mock()
                pr, _, event = self.stale_merge_wake()
                if change == "changed-head":
                    pr["headRefOid"] = "f"*40
                elif change == "closed":
                    pr["state"] = "CLOSED"
                elif change == "draft":
                    pr["isDraft"] = True
                elif change == "branch":
                    pr["baseRefName"] = "other"
                elif change == "scope":
                    pr["files"]["nodes"][0]["path"] = "scripts/review_sweep.py"
                elif change == "partial-files":
                    pr["files"]["pageInfo"]["hasNextPage"] = True
                elif change == "withdrawn":
                    pr["comments"]["nodes"].clear()
                elif change in ("superseded", "ambiguous"):
                    later = deepcopy(pr["comments"]["nodes"][0])
                    action = "corriger" if change == "superseded" else "ambigu"
                    later.update(body=later["body"].replace("accepter", action),
                                 createdAt=stamp(-10), updatedAt=stamp(-10))
                    pr["comments"]["nodes"].append(later)
                elif change == "foreign":
                    pr["comments"]["nodes"][0]["author"]["login"] = "contributor"
                def request(endpoint, payload=None):
                    result = self.request(endpoint, payload)
                    if endpoint == "pulls/9" and change == "live-head":
                        result["head"]["sha"] = "f"*40
                    if endpoint == "pulls/9" and change == "live-draft":
                        result["draft"] = True
                    if endpoint == "git/ref/heads/main" and change == "live-base" and self.reads.count(endpoint) > 1:
                        result["object"]["sha"] = "f"*40
                    return result
                self.api.request.side_effect = request
                path = Path(folder) / "state.json"
                backoff = change.endswith("-backoff")
                if backoff:
                    path.write_text(json.dumps({"retry_at": NOW.timestamp() + 3600,
                                                "retry_kind": change.split("-")[0], "cursor": "17"}))
                result = run_event(self.api, REPO["full_name"], "main", "owner",
                                   path, [], "workflow_dispatch", event)
                self.assertEqual(result, ["quota"] if backoff else [])
                self.assertEqual(self.writes, [])
                self.assertEqual(json.loads(path.read_text())["cursor"], "17" if backoff else "2")
                if backoff:
                    self.api.graphql.assert_not_called()

    def test_existing_fresh_read_removes_closed_work_without_an_extra_lookup(self):
        self.add_failed_dispatch()
        def request(endpoint, payload=None):
            result = self.request(endpoint, payload)
            if endpoint == "pulls/9":
                result["state"] = "closed"
            return result
        self.api.request.side_effect = request
        self.assertEqual(self.inspect(), [])
        self.assertNotIn("9", self.state["substantive_reviews"])
        self.assertEqual(self.reads.count("pulls/9"), 1)
        self.assertEqual(self.writes, [])

    def synced_gate(self):
        # #11317: an accepted H on M becomes S = merge(H, M). Main advances
        # while the gate for S/M starts, so that successful run sets no status.
        old_head, old_base = "3" * 40, "4" * 40
        pr, _, run = admission_fixture()
        pr["updatedAt"] = stamp(-260)
        pr["comments"]["nodes"] = [{"author": {"login": "owner", "__typename": "User"},
            "body": f"/orchestrateur accepter {old_head} {old_base}\nLe seuil et toutes ses exceptions sont conservés dans le cas indépendant.",
            "createdAt": stamp(-500), "updatedAt": stamp(-500)}]
        self.rows.append(pr)
        self.api.usage.remaining = {"core": "1000"}
        self.clock.now.return_value = NOW - timedelta(seconds=179.75)
        with patch("orchestrator_gate.base_tip", return_value=old_base):
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base=old_base), [])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": old_base}})])
        self.writes.clear()
        self.reads.clear()
        self.clock.now.return_value = NOW
        run.update(event="workflow_dispatch", display_title=f"revue #9 {HEAD} {old_base}",
                   workflow_id=42, head_sha=old_base, status="completed", conclusion="success",
                   created_at=stamp(-180), updated_at=stamp(-140))
        self.runs.append(run)
        commit = {"sha": HEAD, "parents": [{"sha": old_head}, {"sha": old_base}]}

        def request(endpoint, payload=None):
            if endpoint == f"git/commits/{HEAD}" and payload is None:
                self.reads.append(endpoint)
                return commit
            return self.request(endpoint, payload)

        self.api.request.side_effect = request
        return pr, run, commit

    def test_synced_acceptance_retargets_once_without_new_verdict_or_merge_dispatch(self):
        pr, run, commit = self.synced_gate()
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [(DISPATCH, {"ref": "main", "inputs": {
            "pr": "9", "head": HEAD, "base": BASE}})])
        self.assertEqual(self.state["substantive_reviews"]["9"]["state"], "accepted_needs_refresh")
        self.assertEqual(len(self.reads), 4)
        self.reads.clear()
        self.state = json.loads(json.dumps(self.state))
        self.runs[:] = [dict(run, head_sha=BASE, display_title=f"revue #9 {HEAD} {BASE}",
                            created_at=stamp(1), updated_at=stamp(40))]
        for n in range(1, 8):
            self.clock.now.return_value = NOW + timedelta(seconds=n * 165)
            self.assertEqual(sweep(self.api, REPO["full_name"], "main", "owner", self.rows, [],
                                   state=self.state, base=f"{n+5:040x}"), [])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.reads, [])
        # An edited verdict is new work, not covered by the previous reservation.
        pr["comments"]["nodes"][0]["body"] += " Vérification supplémentaire."
        self.assertEqual(self.inspect(), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH, DISPATCH])

    def test_synced_acceptance_requires_a_terminal_old_pair_and_no_competing_gate(self):
        pr, run, commit = self.synced_gate()
        original = deepcopy(self.state)
        for runs in ([], [dict(run, status="queued")], [dict(run, head_repository=FORK)],
                     [dict(run, conclusion="failure")], [dict(run, created_at=stamp(-181))],
                     [dict(run, updated_at=stamp(-1))], [dict(run, updated_at=None)],
                     [run, dict(run, id=999)], [run, dict(run, run_attempt=2, status="in_progress")],
                     [run, dict(run, display_title=f"revue #9 {HEAD} {BASE}", head_sha=BASE)],
                     [run, dict(run, display_title="revue #9", status="in_progress")]):
            with self.subTest(count=len(runs)):
                self.state = deepcopy(original)
                self.runs[:] = runs
                self.assertEqual(self.inspect(), [])
                self.assertEqual(self.writes, [])
        self.assertTrue(all(x.startswith("actions/runs?") for x in self.reads))
        self.runs[:] = [run]
        self.state = deepcopy(original)
        commit["parents"].reverse()
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [])

    def test_synced_gate_probes_are_bounded_and_respect_backoff(self):
        pr, run, commit = self.synced_gate()
        for remaining in ({}, {"core": "150"}, {"core": "400"}, {"core": "405"}):
            self.api.usage.remaining = remaining
            self.assertEqual(self.inspect(), [])
        self.api.usage.remaining = {"core": "1000"}
        self.assertEqual(self.inspect(critical_only=True), [])
        self.assertEqual(self.reads, [])
        run["status"] = "in_progress"
        for lag in (0, 60, 299, 300, 610, 1200):
            self.clock.now.return_value = NOW + timedelta(seconds=lag)
            self.state = json.loads(json.dumps(self.state))
            self.assertEqual(self.inspect(), [])
        self.assertEqual(len(self.reads), 2)
        self.assertEqual(self.writes, [])

    def test_quota_or_revision_change_during_sync_probe_cannot_dispatch(self):
        self.synced_gate()
        original = deepcopy(self.state)
        with patch("orchestrator_gate.base_tip", return_value="9" * 40):
            self.assertEqual(self.inspect(), [])
        self.state = original
        self.api.request.side_effect = GitHubRateLimit("quota")
        with self.assertRaises(GitHubRateLimit):
            self.inspect()
        self.assertEqual(self.writes, [])

    def test_synced_retarget_stops_if_another_process_consumes_the_budget(self):
        self.synced_gate()
        original = deepcopy(self.state)
        read = self.api.request.side_effect
        for endpoint in ("actions/runs?", "git/commits/", "git/ref/heads/"):
            self.state = deepcopy(original)
            self.api.usage.remaining = {"core": "1000"}

            def drop(path, payload=None):
                result = read(path, payload)
                if path.startswith(endpoint):
                    self.api.usage.remaining["core"] = "400"
                return result

            self.api.request.side_effect = drop
            self.assertEqual(self.inspect(), [])
            self.assertEqual(self.writes, [])

    def test_synced_retarget_requires_no_status_on_the_observed_head(self):
        pr, _, _ = self.synced_gate()
        commit = pr["commits"]["nodes"][0]["commit"]
        commit["oid"] = "f" * 40
        self.assertEqual(self.inspect(), [])
        commit.update(oid=HEAD, status=deepcopy(item()["commits"]["nodes"][0]["commit"]["status"]))
        commit["status"]["context"].update(state="FAILURE", targetUrl=f"https://example.org/#base-{'4'*40}")
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.writes, [])

    def add_failed_dispatch(self, number=9, *, age=60, conclusion="failure"):
        pr, _, run = admission_fixture(number)
        pr["updatedAt"] = stamp(-1200)
        pr["commits"]["nodes"][0]["commit"]["status"] = {"context": {
            "state": "ERROR", "updatedAt": stamp(-2), "description": "Incident GitHub.",
            "targetUrl": f"https://github.com/{REPO['full_name']}/actions/runs/{run['id']}#base-{BASE}",
            "creator": {"login": "github-actions", "__typename": "Bot"}}}
        run.update(event="workflow_dispatch", display_title=f"revue #{number} {HEAD} {BASE}",
                   workflow_id=42, status="completed", conclusion=conclusion,
                   created_at=stamp(-age), updated_at=stamp(-2))
        self.rows.append(pr)
        self.runs.append(run)
        self.state.setdefault("dispatches", {})[f"review.yml:{number}"] = {
            "pair": [HEAD, BASE, [None, None, None]], "requested_at": NOW.timestamp() - age - 5,
            "expires": NOW.timestamp() - age - 5 + 1800}
        return pr, run

    def test_terminal_failed_gate_releases_lease_promptly_and_old_failure_cannot_retry_twice(self):
        for conclusion in ("failure", "cancelled", "timed_out", "startup_failure"):
            for age in (60, 660):
                with self.subTest(conclusion=conclusion, age=age):
                    self.rows.clear()
                    self.runs.clear()
                    self.writes.clear()
                    self.state.clear()
                    self.clock.now.return_value = NOW
                    pr, run = self.add_failed_dispatch(age=age, conclusion=conclusion)
                    self.assertEqual(self.inspect(), [])
                    self.assertEqual([path for path, _ in self.writes], [DISPATCH])
                    lease = self.state["dispatches"]["review.yml:9"]
                    self.assertEqual(lease["failed_run"], [run["id"], 1])
                    self.assertEqual(lease["requested_at"], NOW.timestamp())
                    self.assertEqual(lease["expires"], NOW.timestamp() + 1800)
                    # A later inspection restores the replacement lease while
                    # GitHub still exposes the original failed run and status.
                    self.state = json.loads(json.dumps(self.state))
                    self.clock.now.return_value = NOW + timedelta(seconds=60)
                    run.update(run_attempt=2, created_at=stamp(1))
                    self.assertEqual(self.inspect(), [])
                    self.assertEqual([path for path, _ in self.writes], [DISPATCH])

    def test_cancelled_gate_before_publishing_status_recovers_a_legacy_lease(self):
        pr, _ = self.add_failed_dispatch(conclusion="cancelled")
        pr["commits"]["nodes"][0]["commit"]["status"] = None
        del self.state["dispatches"]["review.yml:9"]["requested_at"]
        self.assertEqual(self.inspect(), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])

    def test_newer_active_run_or_attempt_keeps_the_lease(self):
        _, failed = self.add_failed_dispatch()
        original = deepcopy(self.state)
        for field in ("id", "run_attempt"):
            with self.subTest(field=field):
                active = dict(failed, status="in_progress", conclusion=None,
                              **{field: failed[field] + 1})
                self.runs[:] = [failed, active]
                self.assertEqual(self.inspect(), [])
                self.assertEqual({k: v for k, v in self.state.items() if k != "substantive_reviews"},
                                 {k: v for k, v in original.items() if k != "substantive_reviews"})
                self.assertEqual(self.writes, [])

    def test_active_rerun_of_consumed_failure_prevents_another_replacement(self):
        _, failed = self.add_failed_dispatch()
        self.assertEqual(self.inspect(), [])
        replacement = dict(failed, id=failed["id"] + 1, created_at=stamp(1), updated_at=stamp(50))
        rerun = dict(failed, run_attempt=2, status="in_progress", conclusion=None, updated_at=stamp(55))
        self.runs[:] = [replacement, failed, rerun]
        self.clock.now.return_value = NOW + timedelta(seconds=60)
        original = deepcopy(self.state)
        self.assertEqual(self.inspect(), [])
        self.assertEqual({k: v for k, v in self.state.items() if k != "substantive_reviews"},
                                 {k: v for k, v in original.items() if k != "substantive_reviews"})
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])
        rerun.update(status="completed", conclusion="failure")
        self.assertEqual(self.inspect(), [])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH, DISPATCH])
        self.assertEqual(self.state["dispatches"]["review.yml:9"]["failed_run"], [replacement["id"], 1])

    def test_malformed_newer_exact_pair_run_cannot_expose_an_old_failure(self):
        _, failed = self.add_failed_dispatch()
        original = deepcopy(self.state)
        for change in (dict(run_attempt=None), dict(head_repository=None), dict(created_at=None),
                       dict(status=None), dict(workflow_id=None)):
            with self.subTest(change=change):
                self.runs[:] = [failed, dict(failed, id=failed["id"] + 1, **change)]
                self.assertEqual(self.inspect(), [])
                self.assertEqual({k: v for k, v in self.state.items() if k != "substantive_reviews"},
                                 {k: v for k, v in original.items() if k != "substantive_reviews"})
                self.assertEqual(self.writes, [])

    def test_semantic_failure_does_not_release_a_failed_workflow_lease(self):
        pr, _ = self.add_failed_dispatch()
        pr["commits"]["nodes"][0]["commit"]["status"]["context"].update(
            state="FAILURE", description="Correction demandée par la revue.")
        original = deepcopy(self.state)
        self.assertEqual(self.inspect(), [])
        self.assertEqual({k: v for k, v in self.state.items() if k != "substantive_reviews"},
                                 {k: v for k, v in original.items() if k != "substantive_reviews"})
        self.assertEqual(self.writes, [])
        self.assertEqual(self.reads, [])

    def test_unknown_foreign_or_unbound_run_cannot_release_a_lease(self):
        _, run = self.add_failed_dispatch()
        original = deepcopy(self.state)
        variants = (dict(path=".github/workflows/other.yml"), dict(event="workflow_run"),
                    dict(display_title="revue #9"), dict(display_title=f"revue #10 {HEAD} {BASE}"),
                    dict(head_sha=HEAD), dict(head_branch="other"), dict(repository=FORK),
                    dict(head_repository=FORK), dict(repository=dict(REPO, id=None)),
                    dict(workflow_id=None), dict(id="209"), dict(run_attempt=None),
                    dict(created_at=stamp(-66)), dict(created_at=stamp(1)), dict(created_at=None),
                    dict(status="in_progress"), dict(conclusion="success"), dict(conclusion="skipped"))
        for change in variants:
            with self.subTest(change=change):
                self.runs[:] = [dict(run, **change)]
                self.assertEqual(self.inspect(), [])
                self.assertEqual({k: v for k, v in self.state.items() if k != "substantive_reviews"},
                                 {k: v for k, v in original.items() if k != "substantive_reviews"})
                self.assertEqual(self.writes, [])

    def test_ambiguous_same_second_or_newly_delivered_run_retains_lease(self):
        _, run = self.add_failed_dispatch()
        lease = self.state["dispatches"]["review.yml:9"]
        lease["requested_at"] = datetime.fromisoformat(run["created_at"]).timestamp() + .2
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [])
        self.reads.clear()
        lease["requested_at"] = NOW.timestamp() - 1
        run["created_at"] = stamp(0)
        self.assertEqual(self.inspect(), [])
        self.assertEqual(self.writes, [])
        self.assertEqual(self.reads, [])  # Allow the new dispatch delivery gap.

    def test_failed_lease_and_direct_gate_overlap_share_one_bounded_probe(self):
        self.add_failed_dispatch()
        self.add(10)
        self.assertEqual(self.inspect(), [])
        probes = [path for path in self.reads if path.startswith("actions/runs?")]
        self.assertEqual(len(probes), 1)
        self.assertEqual(parse_qs(urlsplit(probes[0]).query)["per_page"], ["50"])
        self.assertEqual([path for path, _ in self.writes], [DISPATCH])
        self.assertNotIn("review.yml:10", self.state["dispatches"])

    def test_quota_while_resolving_failed_lease_never_releases_or_dispatches(self):
        self.add_failed_dispatch()
        original = deepcopy(self.state)
        self.api.request.side_effect = GitHubRateLimit("quota")
        with self.assertRaises(GitHubRateLimit):
            self.inspect()
        self.assertEqual({k: v for k, v in self.state.items() if k != "substantive_reviews"},
                                 {k: v for k, v in original.items() if k != "substantive_reviews"})
        self.assertEqual(self.writes, [])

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
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(run_event(self.api, REPO["full_name"], "main", "owner", Path(folder) / "checkpoint",
                                       [], "workflow_dispatch", event), [])
        self.assertFalse(any(p.startswith("actions/runs?") for p in self.reads))
        self.assertEqual([p for p, _ in self.writes], [DISPATCH])


import io
import unittest
import zipfile
from datetime import datetime, timezone, timedelta
from review_sweep import (latency_event, latency_report, latency_summary, latency_stamp, LATENCY_REPO, latency_collect, latency_member)

LATENCY_TEST_A, LATENCY_TEST_B, LATENCY_TEST_BASE, LATENCY_TEST_B2 = (x*40 for x in "abcd")
LATENCY_TEST_T = datetime(2026, 12, 1, tzinfo=timezone.utc)
LATENCY_TEST_URL = "https://github.com/" + LATENCY_REPO + "/actions/runs/"
def latency_test_ts(s): return latency_stamp(LATENCY_TEST_T+timedelta(seconds=s))
def LATENCY_TEST_E(pr, head, k, s, **kw):
    return dict(schema=1, pr=pr, head=head, kind=k, at=latency_test_ts(s),
                evidence_url=LATENCY_TEST_URL+f"{s}-{pr}-{k}", provenance="verified.run", **kw)
def latency_test_verdict(pr, head, s, d, base=LATENCY_TEST_BASE):
    return LATENCY_TEST_E(pr, head, "verdict", s, base=base, decision=d)


class ReviewLatencyMetrics(unittest.TestCase):
    def test_pending_delays_and_fifo(self):
        f=[LATENCY_TEST_E(1,LATENCY_TEST_A,"head_observed",0), LATENCY_TEST_E(1,LATENCY_TEST_A,"structurally_ready",4),latency_test_verdict(1,LATENCY_TEST_A,14,"corriger"),
           LATENCY_TEST_E(1,LATENCY_TEST_B,"head_observed",32),LATENCY_TEST_E(1,LATENCY_TEST_B,"material_return",33,previous_head=LATENCY_TEST_A,material_change=True,compare_url=LATENCY_TEST_URL+"77"),
           LATENCY_TEST_E(1,LATENCY_TEST_B,"structurally_ready",50),LATENCY_TEST_E(1,LATENCY_TEST_B,"structurally_ready",80,base=LATENCY_TEST_B2),
           LATENCY_TEST_E(2,LATENCY_TEST_A,"head_observed",1),LATENCY_TEST_E(2,LATENCY_TEST_A,"structurally_ready",2)]
        r=latency_report(f+[f[-1]],latency_test_ts(100),current_heads={1:LATENCY_TEST_B,2:LATENCY_TEST_A})
        self.assertEqual([x["pr"] for x in r["fifo"]],[1,2])
        self.assertEqual(r["latencies"]["ready_to_verdict"],{"n":1,"p50_s":10,"p95_s":10})
        self.assertEqual(r["returned_corrections"]["previous_corriger_to_observation"]["p50_s"],18)
        self.assertEqual(r["latencies"]["push_to_ready"]["n"],0)
        self.assertEqual(r["corrected_heads_still_waiting"],1)
        self.assertEqual(r["pending_ready_age"]["p95_s"],98)
        self.assertFalse(r["objectives"]["done_3d"])
    def test_digest_and_return_evidence(self):
        f=[LATENCY_TEST_E(1,LATENCY_TEST_A,"structurally_ready",0,contribution_digest="1"*64,contribution_path="abc"),
           latency_test_verdict(1,LATENCY_TEST_A,1,"corriger"),LATENCY_TEST_E(1,LATENCY_TEST_B,"head_observed",2),
           LATENCY_TEST_E(1,LATENCY_TEST_B,"structurally_ready",3,contribution_digest="2"*64,contribution_path="abc")]
        self.assertEqual(latency_report(f,latency_test_ts(5),current_heads={1:LATENCY_TEST_B})["corrected_heads_still_waiting"],1)
        f[-1]["contribution_digest"]="1"*64
        self.assertEqual(latency_report(f,latency_test_ts(5),current_heads={1:LATENCY_TEST_B})["corrected_heads_still_waiting"],0)
    def test_push_bounds_and_late_readiness(self):
        self.assertRaises(ValueError,latency_event,LATENCY_TEST_E(4,LATENCY_TEST_A,"push_received",6))
        f=[dict(LATENCY_TEST_E(4,LATENCY_TEST_A,"push_received",6),provenance="github.push.received"),
           latency_test_verdict(4,LATENCY_TEST_A,35,"accepter"),LATENCY_TEST_E(4,LATENCY_TEST_A,"structurally_ready",36)]
        r=latency_report(f,latency_test_ts(40))
        self.assertEqual(r["latencies"]["push_to_verdict"]["p50_s"],29)
        self.assertEqual(r["latencies"]["ready_to_verdict"]["n"],0)
        self.assertIsNone(r["depth_observed"])
        self.assertRaises(ValueError,latency_event,dict(f[0],evidence_url="https://github.com.evil.test/a"))
    def test_rounds_reversal_and_exact_merge(self):
        f=[latency_test_verdict(1,LATENCY_TEST_A,1,"corriger"),latency_test_verdict(1,LATENCY_TEST_A,3,"corriger",LATENCY_TEST_B2),
           latency_test_verdict(1,LATENCY_TEST_B,10,"accepter"),LATENCY_TEST_E(1,LATENCY_TEST_B,"merged",30,base=LATENCY_TEST_B2)]
        r=latency_report(f,latency_test_ts(40),current_heads={})
        self.assertEqual(r["corriger_rounds_per_pr"],{"1":1})
        self.assertEqual(r["latencies"]["accept_to_exact_merge"]["n"],0)
        self.assertEqual(r["rectifications"],[])
        f[-1].update(base=LATENCY_TEST_BASE,provenance="github.pull_request.merged_at")
        self.assertEqual(latency_report(f,latency_test_ts(40))["latencies"]["accept_to_exact_merge"]["p50_s"],20)
        f.insert(3,latency_test_verdict(1,LATENCY_TEST_B,20,"corriger"))
        self.assertEqual(latency_report(f,latency_test_ts(40))["latencies"]["accept_to_exact_merge"]["n"],0)
        f.append(LATENCY_TEST_E(1,LATENCY_TEST_B,"verdict_rectified",31,supersedes_url=f[2]["evidence_url"],reason="reviewer_misread"))
        self.assertEqual(len(latency_report(f,latency_test_ts(40))["objectives"]["misread_reversals"]),1)
    def test_goals_and_percentiles(self):
        f=[]; snaps=[]
        for i in range(3):
            s=i*86400
            f.extend([LATENCY_TEST_E(i+1,LATENCY_TEST_A,"structurally_ready",s+100),latency_test_verdict(i+1,LATENCY_TEST_A,s+101,"accepter")])
            snaps.append({"at":latency_test_ts(s),"complete":True,"corrections_waiting":0})
        snaps.extend({"at": latency_test_ts(k), "complete": True, "corrections_waiting": 0}
                     for k in range(600, 3*86400, 600))
        kw=dict(current_heads={},depth_history=snaps,coverage_start=latency_test_ts(0),coverage_verified=True)
        out=latency_report(f,latency_test_ts(3*86400),**kw)["objectives"]
        self.assertTrue(out["done_3d"]); self.assertIsNone(out["backlog_zero_by_48h_and_still_zero"])
        self.assertEqual(latency_summary(range(1,101))["p95_s"],95)
        snaps.append({"at":latency_test_ts(100000),"complete":True,"corrections_waiting":1})
        self.assertFalse(latency_report(f,latency_test_ts(3*86400),**kw)["objectives"]["done_3d"])
    def test_artifacts_and_empty_pipeline(self):
        b=io.BytesIO()
        with zipfile.ZipFile(b,"w") as z:z.writestr("review-events.jsonl","")
        self.assertEqual(latency_member(b.getvalue(),"review-events.jsonl"),"")
        self.assertRaises(ValueError,latency_member,b.getvalue(),"other")
        data={"events?per_page=100":[], "actions/artifacts?per_page=100&page=1":{"artifacts":[],},
              "pulls?base=main&state=open&sort=created&direction=asc&per_page=100&page=1":[]}
        result,state=latency_collect(data.__getitem__,latency_test_ts(10))
        self.assertTrue(result["inventory_complete"])
        self.assertFalse(result["objectives"]["done_3d"]); self.assertEqual(state["facts"],[])
    def test_no_certification_for_unknown_current_heads(self):
        r=latency_report([],latency_test_ts(60),current_heads={1:LATENCY_TEST_A},
                         coverage_verified=True,coverage_start=latency_test_ts(0))
        self.assertEqual(r["unreconciled_current_prs"], [1])
        self.assertFalse(r["coverage_verified"])
        data=[latency_test_verdict(2,LATENCY_TEST_A,0,"corriger"),
              LATENCY_TEST_E(2,LATENCY_TEST_B,"head_observed",20),
              LATENCY_TEST_E(2,LATENCY_TEST_B,"structurally_ready",25)]
        r=latency_report(data,latency_test_ts(60),current_heads={2:LATENCY_TEST_B},
                         coverage_verified=True,coverage_start=latency_test_ts(0))
        self.assertEqual(r["unreconciled_current_prs"], [2]); self.assertFalse(r["coverage_verified"])
    def test_48h_deadline_does_not_shift_to_a_new_window(self):
        history=[{"at":"2026-12-08T09:13:00Z","complete":True,"corrections_waiting":1}]
        r=latency_report([],"2026-12-09T10:00:00Z",current_heads={},coverage_verified=True,
                         coverage_start="2026-12-09T09:50:00Z",depth_history=history)
        self.assertEqual(r["objectives"]["backlog_48h_deadline"],"2026-12-08T09:12:00Z")
        self.assertFalse(r["objectives"]["backlog_zero_by_48h_and_still_zero"])
        self.assertFalse(r["objectives"]["done_3d"])
    def test_reversal_without_attribution_blocks_success(self):
        f=[latency_test_verdict(9,LATENCY_TEST_A,1,"accepter"), latency_test_verdict(9,LATENCY_TEST_A,2,"corriger")]
        out=latency_report(f,latency_test_ts(10))
        self.assertEqual(len(out["rectifications"]),1)
        self.assertIsNone(out["rectifications"][0]["reason"])
        self.assertEqual(out["objectives"]["misread_reversals"],[])
    def test_push_matches_repo_ref_and_head(self):
        pr=lambda n,repo,ref: {"number":n,"head":{"repo":{"full_name":repo},"sha":LATENCY_TEST_A,"ref":ref}}
        pulls=[pr(1,LATENCY_REPO,"a"),pr(2,"other/fork","a"),pr(3,LATENCY_REPO,"b")]
        push={"id":"12345","type":"PushEvent","repo":{"name":LATENCY_REPO},"created_at":latency_test_ts(5),
              "payload":{"ref":"refs/heads/a","head":LATENCY_TEST_A}}
        def get(path,binary=False):
            if path.startswith("actions/artifacts?"):return {"artifacts":[]}
            if path.startswith("pulls?"):return pulls
            if path.startswith("events?"):return [push]
            raise AssertionError(path)
        result,state=latency_collect(get,latency_test_ts(10))
        self.assertEqual([r["pr"] for r in result["rows"] if r["first_push"]],[1])
        self.assertEqual(state["facts"][0]["at"],latency_test_ts(5))
    def test_reject_candidate_artifact_without_downloading(self):
        raw={"name":"review-latency-v1-32-1","id":12,"created_at":latency_test_ts(5),
             "workflow_run":{"id":32}}
        def get(path,binary=False):
            if path.startswith("actions/artifacts?"):return {"artifacts":[raw]}
            if path.startswith("actions/runs"):return {"id":32,"run_attempt":1,
                "head_branch":"candidate","path":".github/workflows/review.yml",
                "repository":{"full_name":LATENCY_REPO},"head_repository":{"full_name":LATENCY_REPO}}
            if path.startswith(("pulls?","events?")):return []
            raise AssertionError("unexpected data download")
        result,state=latency_collect(get,latency_test_ts(10))
        self.assertTrue(result["gaps"]); self.assertEqual(state["facts"],[])

    def test_reject_conflicting_evidence(self):
        e=latency_test_verdict(4,LATENCY_TEST_A,35,"accepter")
        self.assertRaises(ValueError,latency_report,[e,dict(e,decision="corriger")],latency_test_ts(40))

    def test_protected_merge_dates_across_a_worker_verified_chain(self):
        a, b, c, d, original_base = (x*40 for x in "abcde")
        blob, commit = "e"*40, "f"*40
        e = lambda head, k, t, **kw: LATENCY_TEST_E(19, head, k, t, **kw)
        v = lambda head, base, t, decision: latency_test_verdict(19, head, t, decision, base)
        def worker(head, k, t, run, provenance, **kw):
            return dict(e(head, k, t, **kw), evidence_url=LATENCY_TEST_URL+str(run)+"/attempts/1", provenance=provenance)
        req = worker(a, "sync_requested", 4, 100, "worker.update_branch.acknowledged", base=c)
        sync = worker(b, "synchronized", 8, 100, "worker.parents_and_diff_verified", base=c, previous_head=a, contribution_blob=blob)
        start = worker(b, "merge_started", 22, 200, "worker.protected_merge.started", base=c)
        finish = worker(b, "merged", 24, 200, "worker.parents_verified", base=c, merge_sha=commit, parents=[c,b])
        source = v(a, original_base, 1, "accepter")
        def journey(events):
            r = latency_report(events, latency_test_ts(100))
            return next(row for row in r["rows"] if row["head"] == b)["protected_merge_journey"]
        j = journey([source, req, sync, start, finish])
        self.assertEqual(j["initial_accept_to_observation_s"], 23)
        self.assertEqual(j["initial_accept_to_merge_start_s"], 21)
        self.assertEqual(j["sync_stages"][0]["request_to_sync_s"], 4)
        self.assertIsNone(j["sync_stages"][0]["sync_to_reaccept_s"])
        self.assertIsNone(j["initial_accept_to_exact_merge_s"])
        j = journey([source, req, sync, v(b, c, 15, "accepter"), start, finish])
        self.assertEqual((j["initial_accept"]["at"], j["sync_stages"][0]["sync_to_reaccept_s"]), (source["at"], 7))
        actual = dict(e(b,"merged",23,base=c,merge_sha=commit), provenance="github.pull_request.merged_at")
        self.assertEqual(journey([source, req, sync, actual, finish])["initial_accept_to_exact_merge_s"], 22)
        self.assertIsNone(journey([source, req, sync, dict(actual, merge_sha=a), finish])["exact_merge"])
        for bad in (dict(sync,provenance="unbound"),dict(sync,previous_head=d),dict(sync,contribution_blob="")):
            self.assertIsNone(journey([source, req, bad, finish]))
        self.assertIsNone(journey([source, req, sync, dict(finish,parents=[b,c])]))
        for interrupt in (v(a,c,6,"corriger"),v(d,c,6,"corriger"),
                          e(a,"verdict_invalidated",6,base=original_base),
                          e(a,"closed",6),v(d,c,6,"accepter")):
            self.assertIsNone(journey([source, req, interrupt, sync, finish]))
            # A genuinely fresh authorization can still start another episode.
            self.assertEqual(journey([source, req, interrupt, sync, v(b,c,15,"accepter"),finish])["initial_accept"]["at"],
                             latency_test_ts(15))
        self.assertIsNone(journey([source, req, dict(sync, evidence_url=LATENCY_TEST_URL+"101/attempts/1"),
                                   finish])["sync_stages"][0]["requested"])
        # Two hops with different verified fiche blobs cannot join.
        first = dict(sync, head=d, previous_head=a, at=latency_test_ts(5))
        self.assertEqual(len(journey([source, first, dict(sync,previous_head=d), finish])["sync_stages"]), 2)
        self.assertIsNone(journey([source, first, dict(sync,previous_head=d,contribution_blob=a),finish]))

class ReviewLatencyBackfill(unittest.TestCase):
    def fixture(self, status=True):
        from review_sweep import LATENCY_REPO as repo
        n=7; h,b,old="a"*40,"b"*40,"c"*40
        path="contributions/simplify/lot-example.json"
        rec={"number":n,"state":"open","base":{"ref":"main","sha":b},"changed_files":1,"updated_at":latency_test_ts(40),
             "head":{"sha":h,"ref":"pr-fix","repo":{"full_name":repo}}}
        target=f"https://github.com/{repo}/actions/runs/123#base-{b}"
        def contents(val):
            import base64
            raw=json.dumps(val).encode()
            return {"path":path,"sha":hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest(),
                    "encoding":"base64","content":base64.b64encode(raw).decode()}
        data={
            "pulls/7":rec, "pulls/7/files?per_page=100":[{"filename":path,"status":"modified"}],
            "issues/7/comments?per_page=100&page=1":[{"id":100,"user":{"login":"AlexMasmej"},
              "created_at":latency_test_ts(1),"updated_at":latency_test_ts(1),
              "body":f"/orchestrateur corriger {old} {b}\n\n"+"texte motivé "*5}],
            f"commits/{h}/statuses?per_page=100&page=1":[{"context":"orchestrateur/revue",
             "creator":{"login":"github-actions[bot]"},"target_url":target,"created_at":latency_test_ts(10),
             "id":1234,"state":"pending","description":"Dossier conforme. Test."}] if status else [],
            "actions/runs/123":{"path":".github/workflows/review.yml","head_sha":b,"head_branch":"main",
                                "repository":{"full_name":repo},"display_title":"revue #7"},
            f"contents/{path}?ref={old}":contents({"x":1}),f"contents/{path}?ref={h}":contents({"x":2})}
        return repo,rec,data
    def test_proven_changed_file_and_first_gate(self):
        from review_sweep import latency_backfill, latency_report
        repo,p,data=self.fixture()
        out=latency_backfill(data.__getitem__,repo,p,"AlexMasmej",latency_test_ts(80),[])
        result=latency_report(out,latency_test_ts(80),current_heads={7:p["head"]["sha"]})
        self.assertEqual(result["corrected_structurally_ready_waiting"],1)
        self.assertEqual(result["fifo"][0]["first_ready"],latency_test_ts(10))
        self.assertEqual(result["latencies"]["push_to_ready"]["n"],0)
    def test_wrong_workflow_and_edited_decision(self):
        from review_sweep import latency_backfill
        repo,p,data=self.fixture()
        data["actions/runs/123"]["path"]=".github/workflows/candidate.yml"
        with self.assertRaises(ValueError): latency_backfill(data.__getitem__,repo,p,"AlexMasmej",latency_test_ts(80),[])
        data["issues/7/comments?per_page=100&page=1"][0]["updated_at"]=latency_test_ts(30)
        with self.assertRaises(ValueError): latency_backfill(data.__getitem__,repo,p,"AlexMasmej",latency_test_ts(80),[])
    def test_exclusion_requires_complete_files(self):
        from review_sweep import latency_backfill
        repo,p,data=self.fixture(False)
        p["title"]="[ADMIN] maintenance"
        data["pulls/7/files?per_page=100"]=[{"filename":"docs/only.md","status":"modified"}]
        self.assertEqual(latency_backfill(data.__getitem__,repo,p,"AlexMasmej",latency_test_ts(80),[])[0]["kind"],"outside_filing")
        p["changed_files"]=2
        with self.assertRaises(ValueError):latency_backfill(data.__getitem__,repo,p,"AlexMasmej",latency_test_ts(80),[])
    def test_rotation_bypasses_error_and_bounds_reads(self):
        from review_sweep import latency_collect
        repo,p,data=self.fixture(False)
        others=[dict(p,number=i) for i in range(1,7)]
        calls=[]
        def fetch(path,binary=False):
            calls.append(path)
            if path.startswith("actions/artifacts?"):return {"artifacts":[]}
            if path.startswith("pulls?"): return others
            if path=="events?per_page=100":return []
            raise ValueError("temporarily unavailable")
        result,state=latency_collect(fetch,latency_test_ts(100),backfill_limit=5)
        self.assertEqual(result["backfill"]["visited"],[1,2,3,4,5])
        self.assertEqual(state["backfill_after"],5)
        self.assertFalse(result["coverage_verified"])
        self.assertNotIn("pulls/6",calls)


class RolloutCohortTests(unittest.TestCase):
    def test_new_arrivals_and_legacy_service_are_separate(self):
        cut = int((datetime(2026, 12, 6, 9, 24, 4, tzinfo=timezone.utc)-LATENCY_TEST_T).total_seconds())
        facts = [LATENCY_TEST_E(1, LATENCY_TEST_A, "structurally_ready", cut-7200),
                 latency_test_verdict(1, LATENCY_TEST_A, cut+60, "corriger"),
                 LATENCY_TEST_E(2, LATENCY_TEST_B, "structurally_ready", cut+40),
                 latency_test_verdict(2, LATENCY_TEST_B, cut+80, "accepter"),
                 LATENCY_TEST_E(3, LATENCY_TEST_A, "structurally_ready", cut+30)]
        r = latency_report(facts, latency_test_ts(cut+80))["objectives"]["since_rollout"]
        self.assertEqual(r["verdicts"], 2)
        self.assertEqual(r["older_admissions_served"], 1)
        self.assertEqual(r["admissions"], 2)
        self.assertEqual(r["admitted_without_observed_verdict_at_cut"], 1)
        self.assertEqual(r["completed_stage_seconds"]["ready_to_verdict"]["p95_s"], 7260)
        self.assertEqual(r["newly_admitted_decided_stage_seconds"]["ready_to_verdict"]["p50_s"], 40)
        self.assertEqual(r["corriger_rounds_in_window_by_pr"], {"1": 1, "2": 0})
        self.assertIsNone(latency_report([], latency_test_ts(0))["objectives"]["since_rollout"])


class LegacyLatencyReceiptTests(unittest.TestCase):
    def test_archived_log_requires_matching_pr_in_trusted_preamble_and_exact_status(self):
        from review_sweep import latency_archived_gate
        base, repo = LATENCY_TEST_BASE, LATENCY_REPO
        run = dict(id=10, run_attempt=1, path=".github/workflows/review.yml", head_branch="main",
                   head_sha=base, repository={"full_name":repo}, head_repository={"full_name":repo},
                   display_title="Orchestrateur des contributions")
        job = dict(id=11, run_id=10, head_sha=base, status="completed", name="gate",
                   started_at=latency_test_ts(0), completed_at=latency_test_ts(40))
        status = dict(state="pending", description="Dossier conforme.", created_at=latency_test_ts(7),
                      target_url=LATENCY_TEST_URL+"10#base-"+base)
        lines = ["##[group]Run python3 -I run_module('orchestrator_gate')",
                 "  PR_NUMBER: 82", "##[endgroup]", "Contrôle pending : Dossier conforme."]
        def get(path, binary=False):
            if path=="actions/runs/10": return run
            if path=="actions/runs/10/attempts/1/jobs?per_page=100": return {"total_count":1,"jobs":[job]}
            self.assertEqual(path,"actions/jobs/11/logs")
            self.assertTrue(binary)
            return "\n".join(latency_test_ts(5)+" "+line for line in lines).encode()
        check=lambda n: latency_archived_gate(get,repo,n,status,base)
        self.assertTrue(check(82))
        self.assertFalse(check(83))
        status["created_at"]=latency_test_ts(31)
        self.assertFalse(check(82))
        status["created_at"]=latency_test_ts(7)
        run["head_branch"]="candidate"
        self.assertFalse(check(82))
        run["head_branch"]="main"
        lines[1],lines[2]=lines[2],lines[1]
        self.assertFalse(check(82))


import review_sweep as v2_worker


def v2_grant(number, basis="initial", **overrides):
    return dict({"mission": "simplify", "basis": basis, "status": "review",
                 "unit": "lot-" + str(number), "owner": "contributor", "pr": number}, **overrides)


class SimplifyV2AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.state = {}
        self.now = 1800000000
        self.ledger = {"version": 1, "assignments": {
            str(n): v2_grant(n, basis) for n, basis in
            [(1, "initial"), (2, "initial"), (3, "findings-a"), (4, "shorten-b"), (5, "shorten-c")]}}
        self.ready = patch.object(v2_worker, "background_repair_ready", return_value=True).start()
        self.read = patch.object(v2_worker, "get_ledger", return_value=self.ledger).start()
        self.addCleanup(patch.stopall)

    def choose(self, skip=()):
        result = v2_worker.simplify_admission_candidate(self.api, self.state, self.now, skip=skip)
        self.now += 30
        return result

    def stale_v2(self):
        for key in ("1", "2", "3"):
            self.ledger["assignments"][key]["status"] = "done"
        self.state["worklist_main_sha"] = "b"*40
        then = datetime.fromtimestamp(self.now - 2000, timezone.utc).isoformat()
        rows = self.state["substantive_reviews"] = {
            key: dict(head="c"*40, first_review_gate_base="a"*40, requested_at=then,
                      first_review_gate_at=then, observed_at=then, last_verdict=None)
            for key in ("4", "5")}
        return rows

    def test_sparse_v2_rotation_fifo_once_even_when_read_fails(self):
        rows = self.stale_v2()
        self.assertEqual(self.choose()["pr"], 4)
        self.assertTrue(rows["4"]["first_refresh_selected"])
        self.state = json.loads(json.dumps(self.state))
        self.now += 3600
        self.assertEqual(self.choose()["pr"], 5)
        self.assertEqual(self.read.call_count, 2)
        self.assertNotIn("dispatches", self.state)

    def test_oldest_first_conformity_precedes_pr_number(self):
        rows = self.stale_v2()
        rows["5"]["requested_at"] = datetime.fromtimestamp(self.now-3000, timezone.utc).isoformat()
        self.assertEqual(self.choose()["pr"], 5)
        self.assertTrue(rows["5"]["first_refresh_selected"])

    def test_no_priority_for_fresh_exact_reserved_or_unknown_gate(self):
        for reason in ("fresh", "exact", "reserved", "unknown"):
            with self.subTest(reason=reason):
                self.state = {}
                rows = self.stale_v2()
                if reason == "fresh":
                    rows["4"]["first_review_gate_at"] = datetime.fromtimestamp(self.now-1799, timezone.utc).isoformat()
                elif reason == "exact":
                    rows["4"]["first_review_gate_base"] = self.state["worklist_main_sha"]
                elif reason == "reserved":
                    self.state["dispatches"] = {"review.yml:4": {
                        "pair": ["c"*40, "a"*40, [None]*3], "expires": self.now+600}}
                else:
                    rows["4"].pop("first_review_gate_at")
                self.assertEqual(self.choose()["pr"], 5)
                self.assertNotIn("first_refresh_selected", rows["4"])

    def test_changed_author_head_gets_one_read_before_stale_first_reviews(self):
        rows = self.stale_v2()
        rows["5"].update(state="awaiting_correction", last_verdict={"decision": "corriger", "head": "c"*40})
        self.ledger["assignments"]["5"].update(checked_head="d"*40, file_matches=True)
        self.assertEqual(self.choose()["pr"], 5)
        self.assertEqual(self.choose()["pr"], 4)
        self.assertEqual(rows["5"]["last_verdict"]["head"], "c"*40)

    def test_unchanged_correction_does_not_consume_the_only_slot(self):
        rows = self.stale_v2()
        rows["5"].update(state="awaiting_correction", last_verdict={"decision": "corriger", "head": "c"*40})
        rows["4"].clear()
        self.assertEqual(self.choose()["pr"], 4)
        self.now += 6 * 3600
        self.assertEqual(self.choose()["pr"], 5)

    def test_hidden_pins_rejoin_after_the_next_visible_snapshot(self):
        grants = deepcopy(self.ledger["assignments"])
        observed = datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        index = dict(schema=1, complete=True, observed_at=observed, entries=[{"pr": 4}])
        self.ledger.update(updated_at=observed, open_contributions=index)
        self.assertEqual(self.choose()["pr"], 4)
        self.assertIsNone(self.choose(skip={4}))
        self.read.assert_called_once_with(self.api)
        index["entries"].append({"pr": 5})
        self.now += v2_worker.SIMPLIFY_SNAPSHOT_INTERVAL
        self.assertEqual(self.choose()["pr"], 5)
        self.assertEqual(self.ledger["assignments"], grants)

    def test_only_a_recent_complete_snapshot_can_defer_rotation(self):
        def utc(offset):
            return datetime.fromtimestamp(self.now + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        index = dict(schema=1, complete=True, observed_at=utc(0), entries=[])
        self.ledger.update(updated_at=utc(0), open_contributions=index)
        visible = v2_worker.recent_open_contribution_numbers
        self.assertEqual(visible(self.ledger, self.now), set())
        for changes in (dict(complete=False), dict(observed_at=utc(-1801)), dict(observed_at=utc(61)),
                        dict(observed_at="invalid"), dict(entries=[{}]), dict(schema=2)):
            with self.subTest(changes=changes):
                self.assertIsNone(visible(dict(self.ledger, open_contributions={**index, **changes}), self.now))
        self.ledger["updated_at"] = utc(-1801)
        self.assertEqual(self.choose()["pr"], 2)

    def test_three_initial_slots_then_one_v2_and_round_robin(self):
        rows = [self.choose() for _ in range(8)]
        self.assertEqual([r["stage"] for r in rows], ["initial"] * 3 + ["v2"] + ["initial"] * 3 + ["v2"])
        self.assertEqual([r["pr"] for r in rows if r["stage"] == "v2"], [5, 4])
        self.read.assert_called_once_with(self.api)

    def test_v2_uses_all_slots_if_no_initial_or_correction(self):
        for key in ["1", "2", "3"]:
            self.ledger["assignments"][key]["status"] = "done"
        self.assertEqual([self.choose()["pr"] for _ in range(4)], [5, 4, 5, 4])

    def test_corrections_have_priority_over_v2_without_first_pass(self):
        self.ledger["assignments"]["1"]["status"] = "done"
        self.ledger["assignments"]["2"]["status"] = "released"
        self.assertEqual([self.choose()["stage"] for _ in range(4)], ["findings"] * 3 + ["v2"])

    def test_inflight_priority_cannot_starve_unreserved_v2_and_no_extra_read(self):
        head = "a" * 40
        self.state["substantive_reviews"] = {str(n): {"head": head} for n in (1, 2)}
        self.state["dispatches"] = {f"review.yml:{n}": {
            "pair": [head, "b" * 40, [None, None, None]], "expires": self.now + 180} for n in (1, 2)}
        self.assertEqual(self.choose()["stage"], "v2")
        self.read.assert_called_once_with(self.api)

    def test_exclude_conflicting_duplicate_or_untrusted_rows(self):
        self.ledger["assignments"].update({"6": v2_grant(6, "shorten-d", status="active"),
            "7": v2_grant(7, "shorten-e", mission="red-team"), "8": v2_grant(8, "unknown"),
            "duplicate": v2_grant(4, "shorten-other")})
        self.assertEqual(self.choose(skip={1, 2, 3, 5}), None)
        self.assertNotIn("4", self.state["simplify_lane"]["rows"])
        self.assertEqual(set(self.state["simplify_lane"]["rows"]), {"1", "2", "3", "5"})
        self.ready.return_value = False
        self.assertIsNone(self.choose())
        self.read.assert_called_once_with(self.api)

    def test_slot_survives_snapshot_refresh(self):
        for _ in range(3):
            self.choose()
        self.now += v2_worker.SIMPLIFY_SNAPSHOT_INTERVAL
        self.assertEqual(self.choose()["stage"], "v2")
        self.assertEqual(self.read.call_count, 2)
