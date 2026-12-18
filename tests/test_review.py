"""Regression tests for legal-evidence intake and exact-revision review."""
import base64
import hashlib
import io
import json
import subprocess
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from admin_ci import eligible_head
from dispatch import digest
from orchestrator_gate import (ADMIN_APPROVED, ADMIN_FAILED, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE, ADMIN_WAITING_TESTS,
                               GitHub, GitHubRateLimit, HTTP_MAX_BYTES, HTTP_TOTAL_SECONDS, StaleBranch,
                               GIT_HEAD_TIMEOUT, git_head, stage,
                               ADMIN_WORKFLOW, WEBSITE_STATUS, admin_status, check_assignment, check_basis,
                               direct_review_event, evaluate, explicit_tooling_route, main, owner_admin_change, owner_website_change,
                               resolve_pr, revision, signal_pr, verdict)
from validate_contribution import Invalid, load_json, red_team, simplify
from orchestrator_gate import (ADMIN_CLASSIFICATION, ADMIN_ROUTINE, OWNER_APPROVED, original_admin_title,
                               project_admin_route, routine_owner_pagination, routine_page_edit)


import os
import orchestrator_gate as ev


H, B = "a" * 40, "b" * 40
AT = "2026-12-06T04:03:02Z"
PR = {"number": 1, "head": {"sha": H, "repo": {"id": 22}, "ref": "contribution"},
      "base": {"sha": B, "repo": {"id": 11}, "ref": "main"}}


class CheckoutBlobTests(unittest.TestCase):
    def test_local_objects_by_sha_save_rest_without_caching_mutable_refs(self):
        raw = "Corpus vérifié".encode()
        sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()
        expected = [subprocess.CompletedProcess([], 0, str(len(raw)).encode()), subprocess.CompletedProcess([], 0, raw)]
        with patch.dict(os.environ, {"GITHUB_WORKSPACE": "/checkout"}), patch(
                "orchestrator_gate.run_checkout_git", side_effect=expected) as git:
            api = GitHub("o/r", "unused")
            api._request = Mock(return_value={"object": {"sha": H}})
            self.assertEqual(api.blob(sha), raw.decode())
            self.assertEqual(api.blob(sha), raw.decode())
            api._request.assert_not_called()
            self.assertEqual(api.usage.calls["checkout_blob"], 2)
            self.assertEqual(git.call_count, 2)
            self.assertEqual(git.call_args.args[0], ["git", "--no-replace-objects", "cat-file", "blob", sha])
            api.request("git/ref/heads/main")
            api.request("git/ref/heads/main")
            self.assertEqual(api._request.call_count, 2)

    def test_missing_or_wrong_object_falls_back_to_rest(self):
        with patch.dict(os.environ, {"GITHUB_WORKSPACE": "/checkout"}):
            for fake_size, fake_blob in [
                (subprocess.CompletedProcess([], 1, b""), None),
                (subprocess.CompletedProcess([], 0, b"4\n"), subprocess.CompletedProcess([], 0, b"fake")),
                (subprocess.CompletedProcess([], 0, b"999999999\n"), None),
            ]:
                with self.subTest(fake_size=fake_size), patch("orchestrator_gate.run_checkout_git",
                        side_effect=[fake_size] + ([fake_blob] if fake_blob else [])):
                    api = GitHub("o/r", "unused")
                    api._request = Mock(return_value={"encoding": "base64", "content": "dHJ1ZQ=="})
                    self.assertEqual(api.blob(H), "true")
                    api._request.assert_called_once_with(f"git/blobs/{H}", None, "GET")


class Evidence(unittest.TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.f = Path(d.name) / "events"
        env = patch.dict(os.environ, {"GITHUB_REPOSITORY": "AlexMasmej/code-du-travail", "GITHUB_RUN_ID": "17",
                         "GITHUB_RUN_ATTEMPT": "2", "REVIEW_EVENTS_FILE": str(self.f), "GITHUB_OUTPUT": ""})
        env.start()
        self.addCleanup(env.stop)

    def rows(self):
        return [json.loads(x) for x in self.f.read_text().splitlines()] if self.f.exists() else []

    def test_signal_is_upper_bound_only(self):
        run = {"name": "Signal de contribution", "id": 234, "event": "pull_request", "path": ".github/workflows/pr-signal.yml",
               "created_at": AT, "head_sha": H, "head_branch": "contribution", "repository": {"id": 11},
               "head_repository": {"id": 22}}
        ev.observe_review_signal(PR, {"workflow_run": run})
        for diff in ({"head_sha": B}, {"path": "untrusted"}, {"head_repository": {"id": 11}},
                     {"repository": {"id": 22}}, {"head_branch": "other"}, {"event": "push"}):
            ev.observe_review_signal(PR, {"workflow_run": dict(run, **diff)})
        [row] = self.rows()
        self.assertEqual((row["kind"], row["at"], row["head"]), ("head_observed", AT, H))
        self.assertNotIn("base", row)

    def test_active_gate_and_comment_time_have_separate_origins(self):
        c = {"id": 56, "created_at": AT, "updated_at": AT,
             "body": f"/orchestrateur corriger {H} {B}\n" + "Motif juridique établi. " * 3}
        snapshot = {"contribution_path": "contributions/fr/test.json", "contribution_blob": H,
                    "contribution_digest": ev.review_contribution_digest({"a": 1}), "selected": (c, H, B, "corriger")}
        ev.observe_review_gate(PR, snapshot, {"created_at": "2026-12-06T04:03:05Z"})
        ready, verdict = self.rows()
        self.assertTrue(ready["external"])
        self.assertEqual(ready["at"], "2026-12-06T04:03:05Z")
        self.assertEqual((verdict["at"], verdict["decision"]), (AT, "corriger"))
        self.assertTrue(verdict["evidence_url"].endswith("/pull/1#issuecomment-56"))
        self.assertTrue(ready["evidence_url"].endswith("/actions/runs/17/attempts/2"))

    def test_no_ready_without_ack_or_edited_verdict(self):
        c = {"id": 56, "created_at": AT, "updated_at": AT[:-2] + "3Z"}
        ev.observe_review_gate(PR, {"selected": (c, H, B, "accepter")}, {})
        self.assertEqual(self.rows(), [])

    def test_gate_hold_is_not_a_substantive_verdict(self):
        comment = {"id": 56, "created_at": AT, "updated_at": AT,
                   "body": f"/orchestrateur accepter {H} {B}\nPreuve incomplète."}
        ev.observe_review_gate(PR, {"selected": (comment, H, B, "corriger")}, {})
        self.assertEqual(self.rows(), [])

    def test_rectification_requires_explicit_reviewer_admission_and_earlier_valid_verdict(self):
        def row(n, action, login="reviewer"):
            return {"id": n, "created_at": AT, "updated_at": AT, "user": {"login": login},
                    "body": f"/orchestrateur {action} {H} {B}\n" + "Motif juridique établi. " * 3}
        old, new = row(12, "corriger"), row(56, "accepter")
        latest = (new, H, B, "accepter")
        self.assertIsNone(ev.review_rectification([old, new], "reviewer", latest, ()))
        new["body"] += "\n<!-- rectification-modele:12 -->"
        self.assertEqual(12, ev.review_rectification([old, new], "reviewer", latest, ()))
        # An admitted factual misreading can change the rationale while the
        # correct overall outcome remains corriger (e.g. a second defect stands).
        same = dict(new, body=new["body"].replace("accepter", "corriger"))
        self.assertEqual(12, ev.review_rectification([old, same], "reviewer", (same, H, B, "corriger"), ()))
        for variants in ([], [row(12, "corriger", "other")],
                         [dict(old, updated_at=AT + "1")], [row(55, "corriger")]):
            self.assertIsNone(ev.review_rectification(variants + [new], "reviewer", latest, ()))
        # On a duplicate gate status only a fresh event for this exact current
        # comment is retained; there is no second admission/status.
        snapshot = {"selected": latest, "rectifies": 12}
        self.assertTrue(ev.review_comment_is_current({"action": "created", "comment": {"id": 56}}, snapshot))
        for e in ({"action": "edited", "comment": {"id": 56}}, {"action": "created", "comment": {"id": 55}}, {}):
            self.assertFalse(ev.review_comment_is_current(e, snapshot))
        ev.observe_review_gate(PR, snapshot, None)
        _, event = self.rows()
        self.assertEqual(event["kind"], "verdict_rectified")
        self.assertEqual(event["reason"], "reviewer_misread")
        self.assertTrue(event["supersedes_url"].endswith("/pull/1#issuecomment-12"))

    def test_review_start_is_reported_by_the_reviewer_and_bound_to_verdict_pair(self):
        start = "2020-07-20T11:12:13Z"
        c = {"id": 56, "created_at": AT, "updated_at": AT, "user": {"login":"reviewer"},
             "body": f"/orchestrateur accepter {H} {B}\n" + "Motif juridique vérifié. " * 3
                     + f"\r\n<!-- debut-revue:{start} -->\r\n<!-- rectification-modele:12 -->"}
        from verdict_proof import selected_verdict
        for author in ("other", "reviewer"):
            comment = dict(c, user={"login":author})
            selected = selected_verdict([comment], "reviewer")
            ev.observe_review_gate(PR, {"selected":selected}, {})
        reported, decision = self.rows()
        self.assertEqual((reported["kind"], reported["at"], reported["provenance"]),
                         ("review_started", start, "reviewer.reported_start"))
        self.assertEqual((reported["head"], reported["base"], reported["evidence_url"]),
                         (H, B, decision["evidence_url"]))
        self.assertEqual((decision["kind"], decision["at"]), ("verdict", AT))

    def test_future_duplicate_malformed_or_quoted_start_never_supplies_a_measurement(self):
        good = "<!-- debut-revue:2020-07-20T11:12:13Z -->"
        for footer in (good + "\n" + good, good + "\n<!-- DEBUT-REVUE:x -->",
                       good.replace("2020", "2120"), good.replace("07-20", "02-31"),
                       good.replace("T", " "), good.replace("Z", "+00:00"), "> " + good,
                       good + "\nFin de la citation.", "```\n" + good + "\n```", good.replace("-->", ""), "```text\n" + good):
            with self.subTest(footer=footer):
                c = {"id": 56, "created_at": AT, "updated_at": AT, "user":{"login":"reviewer"},
                     "body": f"/orchestrateur accepter {H} {B}\n" + "Motif juridique vérifié. " * 3 + "\n" + footer}
                self.assertIsNone(ev.reviewer_reported_start(c))
                self.assertEqual(verdict([c], "reviewer", H, B), "accepter")

    def test_metadata_only_never_validates_a_verdict_or_a_previous_rectification(self):
        tag = "<!-- debut-revue:2020-07-20T11:12:13Z -->"
        c = {"id": 12, "created_at": AT, "updated_at": AT, "user":{"login":"reviewer"},
             "body": f"/orchestrateur accepter {H} {B}\nBref.\n" + tag}
        self.assertEqual(verdict([c], "reviewer", H, B), "corriger")
        ev.observe_review_gate(PR, {"selected":(c,H,B,"corriger")}, {})
        self.assertEqual(self.rows(), [])
        newer = dict(c, id=56, body=f"/orchestrateur corriger {H} {B}\n" + "Motif juridique vérifié. " * 3
                     + "\n<!-- rectification-modele:12 -->")
        self.assertIsNone(ev.review_rectification([c,newer], "reviewer", (newer,H,B,"corriger"), ()))
        c["body"]=c["body"].replace(tag, "<!-- debut-revue:invalide " + "X" * 90 + " -->")
        self.assertEqual(verdict([c], "reviewer", H, B), "corriger")

    def test_invalid_and_missing_times_and_paths(self):
        ev.record_review_event("head_observed", 2, H, provenance="test", evidence="https://evil.net")
        ev.record_review_event("head_observed", 2, "invalid", provenance="test")
        ev.record_review_event("head_observed", 2, H, provenance="test", at="2026-01-01")
        ev.review_comment_event("review_requested", 2, H, B, {"id": 2})
        self.assertEqual(self.rows(), [])
        with patch.dict(os.environ, {"REVIEW_EVENTS_FILE": "/dev/null/junk"}):
            ev.record_review_event("head_observed", 2, H, provenance="test")

    def test_digest_whitespace_order_and_unicode(self):
        self.assertEqual(ev.review_contribution_digest({"b": "é", "a": 1}), ev.review_contribution_digest({"a": 1, "b": "é"}))
        self.assertNotEqual(ev.review_contribution_digest({"n": 3}), ev.review_contribution_digest({"n": 4}))
        self.assertEqual(len(ev.review_contribution_digest({"bad": chr(0xd800)})), 64)


class ReviewTests(unittest.TestCase):
    def test_shared_quota_deadlines_and_successful_dispatch_at_reserve(self):
        api = GitHub("owner/repo", "test")
        for code, headers, deadline in (
            (429, {"Retry-After": "90"}, 1090),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1250"}, 1250),
            (429, {"Retry-After": "90", "X-RateLimit-Remaining": "0",
                   "X-RateLimit-Reset": "1250"}, 1250),
        ):
            with self.subTest(code=code, headers=headers):
                error = HTTPError(api.url, code, "limit", headers, BytesIO(b"{}"))
                with patch("orchestrator_gate.time.time", return_value=1000), patch(
                    "orchestrator_gate.urlopen", side_effect=error
                ), self.assertRaises(GitHubRateLimit) as caught:
                    api.request("pulls/149")
                self.assertEqual(caught.exception.retry_at, deadline)

        api.reserve = 150
        response = BytesIO(b"")
        response.headers = {"X-RateLimit-Remaining": "150", "X-RateLimit-Reset": "1250"}
        with patch("orchestrator_gate.time.time", return_value=1000), patch(
            "orchestrator_gate.urlopen", return_value=response
        ) as fetch:
            self.assertIsNone(api.request("actions/workflows/review.yml/dispatches", {"ref": "main"}))
            with self.assertRaises(GitHubRateLimit) as caught:
                api.request("pulls/159")
            self.assertEqual(caught.exception.retry_at, 1250)
            self.assertEqual(fetch.call_count, 1)

    def test_graphql_partial_rate_error_is_not_a_successful_page(self):
        response = BytesIO(b'{"data":{"repository":null},"errors":[{"type":"RATE_LIMITED"}]}')
        response.headers = {"X-RateLimit-Reset": "2500"}
        with patch("orchestrator_gate.time.time", return_value=2000), patch(
            "orchestrator_gate.urlopen", return_value=response
        ), self.assertRaises(GitHubRateLimit) as caught:
            GitHub("owner/repo", "test").graphql("query { viewer { login } }", {})
        self.assertEqual(caught.exception.retry_at, 2500)

    def test_installation_budget_caches_only_immutable_reads(self):
        api = GitHub("owner/repo", "test")
        git_object = "git/trees/" + "f" * 40
        responses = [BytesIO(b'{"tree": []}'), BytesIO(b'{"state":"pending"}'), BytesIO(b'{"state":"success"}')]
        with patch("orchestrator_gate.urlopen", side_effect=responses) as fetch:
            self.assertEqual(api.request(git_object), api.request(git_object))
            self.assertEqual(api.request("pulls/1")["state"], "pending")
            self.assertEqual(api.request("pulls/1")["state"], "success")
        self.assertEqual(fetch.call_count, 3)

    def test_stage_diagnostic_flushes_before_a_killed_job(self):
        class Stream(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flushes = 0

            def flush(self):
                self.flushes += 1
                super().flush()

        stream = Stream()
        with patch("sys.stdout", stream):
            stage("fiche")
        text = stream.getvalue()
        self.assertGreaterEqual(stream.flushes, 1)
        self.assertIn("orchestrateur · fiche · ", text)
        self.assertRegex(text, r"orchestrateur · fiche · [0-9]+\.[0-9]{3}s\n")

    def test_http_body_stops_at_a_total_deadline(self):
        class Endless:
            def __init__(self):
                self.headers = {"X-RateLimit-Remaining": "4000"}

            def read(self, n=-1):
                return b"x" * 65536

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        clock = iter((0.0, 0.0, HTTP_TOTAL_SECONDS + 1))
        with patch("orchestrator_gate.time.monotonic", side_effect=lambda: next(clock)), \
                patch("orchestrator_gate.urlopen", return_value=Endless()), \
                self.assertRaisesRegex(TimeoutError, "délai de lecture"):
            GitHub("owner/repo", "test").request("pulls/2432")

    def test_oversized_github_body_fails_closed(self):
        class Chunk:
            def __init__(self):
                self.headers = {}

            def read(self, n=-1):
                return b"0123456789"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("orchestrator_gate.HTTP_MAX_BYTES", 8), \
                patch("orchestrator_gate.urlopen", return_value=Chunk()), \
                self.assertRaisesRegex(TimeoutError, "trop volumineuse"):
            GitHub("owner/repo", "test").request("pulls/2432")
        self.assertGreater(HTTP_MAX_BYTES, 8)

    def test_git_rev_parse_timeout_fails_closed(self):
        with patch("orchestrator_gate.subprocess.check_output",
                   side_effect=subprocess.TimeoutExpired(["git", "rev-parse", "HEAD"], GIT_HEAD_TIMEOUT)):
            with self.assertRaisesRegex(OSError, "git rev-parse"):
                git_head()

    def test_mutable_reads_require_fresh_conditional_responses_and_isolate_mutations(self):
        api = GitHub("owner/repo", "test")
        def response(value, tag):
            result = BytesIO(json.dumps(value).encode())
            result.headers = {"ETag": tag, "X-RateLimit-Remaining": "4900"}
            return result
        def unchanged(tag):
            return HTTPError(api.url, 304, "Not Modified", {"ETag": tag,
                             "X-RateLimit-Remaining": "4900"}, BytesIO(b""))
        original = {"state": "open", "base": {"sha": "a" * 40}}
        changed = {"state": "closed", "base": {"sha": "b" * 40}}
        replies = [response(original, 'W/"first"'), unchanged('W/"first"'),
                   unchanged('W/"first"'), response(changed, '"second"'), unchanged('"second"')]
        with patch("orchestrator_gate.urlopen", side_effect=replies) as fetch:
            first = api.request("pulls/1")
            first["base"]["sha"] = "f" * 40
            second = api.request("pulls/1")
            self.assertEqual(second, original)
            second["state"] = "tampered"
            self.assertEqual(api.request("pulls/1"), original)
            self.assertEqual(api.request("pulls/1"), changed)
            self.assertEqual(api.request("pulls/1"), changed)
        self.assertEqual([call.args[0].get_header("If-none-match") for call in fetch.call_args_list],
                         [None, 'W/"first"', 'W/"first"', 'W/"first"', '"second"'])
        self.assertEqual(api.usage.calls["core"], 5)
        self.assertEqual(api.usage.calls["not_modified"], 3)

    def test_conditional_reads_never_hide_errors_or_accept_unbound_304(self):
        for code, headers in ((304, {"ETag": '"different"'}), (403, {}), (404, {}),
                              (429, {"Retry-After": "60"}), (500, {})):
            with self.subTest(code=code):
                api = GitHub("owner/repo", "test")
                initial = BytesIO(b'{"state":"open"}')
                initial.headers = {"ETag": '"first"'}
                error = HTTPError(api.url, code, "unavailable", headers, BytesIO(b"{}"))
                with patch("orchestrator_gate.urlopen", side_effect=[initial, error]):
                    api.request("pulls/1")
                    with self.assertRaises(GitHubRateLimit if code == 429 else HTTPError):
                        api.request("pulls/1")
                self.assertEqual(api.usage.calls["not_modified"], 0)
        for payload, method in ((None, None), ({"body": "test"}, "POST")):
            with self.subTest(method=method):
                api = GitHub("owner/repo", "test")
                with patch("orchestrator_gate.urlopen", side_effect=HTTPError(
                    api.url, 304, "Not Modified", {}, BytesIO(b""))
                ), self.assertRaises(HTTPError):
                    api.request("pulls/1", payload, method=method)

    def test_conditional_reads_bind_url_identity_and_method_and_bound_memory(self):
        api = GitHub("owner/repo", "test")
        requests = []
        def respond(request, **kwargs):
            requests.append(request)
            result = BytesIO(b'{"state":"open"}')
            result.headers = {"ETag": '"same"'}
            return result
        with patch("orchestrator_gate.CONDITIONAL_READ_LIMIT", 2), patch(
            "orchestrator_gate.urlopen", side_effect=respond
        ):
            api.request("pulls/1")
            api.request("pulls/1", {"body": "change"}, method="POST")
            api.request("pulls/1?page=2")
            api.headers["Authorization"] = "Bearer other"
            api.request("pulls/1")
            api.headers["Authorization"] = "Bearer test"
            api.request("pulls/1")  # First identity's oldest representation was evicted.
        self.assertTrue(all(request.get_header("If-none-match") is None for request in requests))
        self.assertEqual(len(api._conditional_reads), 2)

    def test_conditional_304_observes_quota_without_allowing_another_call(self):
        api = GitHub("owner/repo", "test")
        api.reserve = 150
        initial = BytesIO(b'{"state":"open"}')
        initial.headers = {"ETag": '"first"', "X-RateLimit-Remaining": "200"}
        current = HTTPError(api.url, 304, "Not Modified", {"ETag": '"first"',
                            "X-RateLimit-Remaining": "145", "X-RateLimit-Reset": "1250"}, BytesIO(b""))
        with patch("orchestrator_gate.time.time", return_value=1000), patch(
            "orchestrator_gate.urlopen", side_effect=[initial, current]
        ) as fetch:
            api.request("pulls/1")
            self.assertEqual(api.request("pulls/1"), {"state": "open"})
            with self.assertRaises(GitHubRateLimit) as caught:
                api.request("pulls/1", {"body": "must not write"}, method="PATCH")
        self.assertEqual(caught.exception.retry_at, 1250)
        self.assertEqual(api.usage.remaining["core"], "145")
        self.assertEqual(fetch.call_count, 2)

    def test_resolver_and_direct_gate_admit_only_above_shared_reserve(self):
        for resolve in (True, False):
            for remaining in (0, 145, 150):
                with self.subTest(resolve=resolve, remaining=remaining), TemporaryDirectory() as directory:
                    event = Path(directory) / "event.json"
                    event.write_text(json.dumps({"repository": {"default_branch": "main"}}))
                    response = BytesIO(json.dumps({"resources": {
                        "core": {"remaining": remaining, "reset": 1250},
                        "graphql": {"remaining": 4000, "reset": 1250}}}).encode())
                    response.headers = {}
                    with patch.dict("os.environ", {"GITHUB_EVENT_PATH": str(event),
                        "GITHUB_REPOSITORY": "owner/repo", "GH_TOKEN": "test"}), patch(
                        "sys.argv", ["gate"] + (["--resolve"] if resolve else [])
                    ), patch("orchestrator_gate.time.time", return_value=1000), patch(
                        "orchestrator_gate.ApiUsage.report_at_exit"
                    ), patch("orchestrator_gate.urlopen", return_value=response) as fetch, self.assertRaises(GitHubRateLimit):
                        main()
                    self.assertEqual(fetch.call_count, 1)
                    self.assertEqual(fetch.call_args.args[0].full_url, "https://api.github.com/rate_limit")

    def test_rate_limit_stops_the_pass_and_preserves_fork_permission_errors(self):
        api = GitHub("owner/repo", "test")
        for code, headers, body in ((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1796400000"}, b"{}"),
                                    (403, {}, b'{"message":"API rate limit exceeded for installation"}'),
                                    (429, {"Retry-After": "55"}, b"{}")):
            with self.subTest(code=code, headers=headers):
                error = HTTPError("https://api.github.com/", code, "Forbidden", headers, BytesIO(body))
                with patch("orchestrator_gate.urlopen", side_effect=error), self.assertRaises(GitHubRateLimit):
                    api.request("pulls/113")
        denied = b'{"message":"Resource not accessible by integration"}'
        error = HTTPError("https://api.github.com/", 403, "Forbidden", {}, BytesIO(denied))
        with patch("orchestrator_gate.urlopen", side_effect=error), self.assertRaises(HTTPError) as caught:
            api.request("pulls/113/update-branch", {"expected_head_sha": "a" * 40}, method="PUT")
        self.assertEqual(caught.exception.read(), denied)

    def test_admin_route_uses_actual_paths_and_ordinary_git_blobs_for_owner_only(self):
        head, base, blob = "a"*40, "b"*40, "c"*40
        def check(paths, *, author="owner", source="owner/repo", change=None, entry=None, count=None, truncated=False, common=base):
            files = [dict(filename=p, status="modified", sha=blob) for p in paths]
            if change:
                files[-1].update(change)
            entries = [dict(path=p, type="blob", mode="100644", sha=blob) for p in paths]
            if entry:
                entries[-1].update(entry)
            routes = {f"compare/{base}...{head}?per_page=1": {"files": files, "merge_base_commit":{"sha":common}},
                      f"git/trees/{head}?recursive=1": {"truncated": truncated, "tree": entries},
                      f"git/trees/{common}?recursive=1": {"truncated": False, "tree": entries}}
            api = Mock()
            api.request.side_effect = routes.__getitem__
            return owner_admin_change(api, "Owner/repo", author, source, head, base,
                                      count if count is not None else len(paths))

        for paths in (["AGENT.md", "AGENTS.md", "README.md", "docs/evaluation.md", "docs/review.md",
                       "scripts/measure.py", "tests/test_measure.py"],  # #74
                      ["AGENT.md", "AGENTS.md", "docs/review.md"],  # #75
                      ["AGENT.md", "scripts/dispatch.py", "tests/test_web_reservation.py"],  # #72
                      [ADMIN_WORKFLOW, ".github/workflows/review.yml", "scripts/orchestrator_gate.py"]):
            self.assertTrue(check(paths))
        self.assertTrue(check(["README.md"], common="e"*40))
        for bad in ("corpus/manifest.json", "contributions/simplify/a.json", "dist/index.html",
                    ".github/protection-main.json", "../../README.md", "api/mission.mjs"):
            self.assertFalse(check(["README.md", bad]))
        for kwargs in (dict(author="outsider"), dict(source="owner/fork"), dict(truncated=True), dict(count=2),
                       dict(change={"status": "renamed", "previous_filename": "corpus/manifest.json"}),
                       dict(entry={"mode": "120000"}), dict(entry={"type": "commit", "mode": "160000"}),
                       dict(entry={"sha": "0"*40})):
            self.assertFalse(check(["README.md"], **kwargs))

    def pagination_case(self, *, paths=None, number=74):
        repo, head, base = "AlexMasmej/code-du-travail", "a"*40, "b"*40
        owner = {"id": 26338480, "login": "AlexMasmej", "type": "User"}
        target = {"id": 1483092486, "full_name": repo, "default_branch": "main", "owner": owner}
        if paths is None:
            paths = ("AGENT.md", "AGENTS.md", "README.md", "docs/evaluation.md", "docs/review.md",
                     "scripts/measure.py", "tests/test_measure.py")
        pr = {"number": number, "state": "open", "draft": False, "changed_files": len(paths),
              "title": "[ADMIN] Fixer l’objectif global à 1\u202f000 pages A4 à droit constant",
              "user": owner.copy(), "base": {"repo": target, "ref": "main", "sha": base},
              "head": {"repo": target.copy(), "ref": "pagination", "sha": head}}
        files = [{"filename": path, "status": "modified", "sha": f"{i+1:040x}"} for i, path in enumerate(paths)]
        comparison = {"merge_base_commit": {"sha": base}, "files": files}
        trees = {sha: {"truncated": False, "tree": [
            {"type": "blob", "mode": "100644", "path": path, "sha": f"{offset+i:040x}", "size": 20}
            for i, path in enumerate(paths)]} for sha, offset in ((head, 1), (base, 21))}
        history = []
        run = {"id": 52, "workflow_id": 8, "run_attempt": 1, "event": "workflow_dispatch", "path": ADMIN_WORKFLOW,
               "display_title": f"maintenance #{number} {head} {base}", "status": "completed", "conclusion": "success",
               "head_sha": base, "head_branch": "main", "repository": target, "head_repository": target,
               "run_started_at": "2026-12-04T19:10:00Z"}
        jobs = [{"name": "tests-techniques", "conclusion": "success", "status": "completed",
                 "completed_at": "2026-12-04T19:11:00Z"}]
        routes = {f"pulls/{number}": pr, "git/ref/heads/main": {"object": {"type": "commit", "sha": base}},
                  f"compare/{base}...{head}?per_page=1": comparison,
                  f"git/trees/{head}?recursive=1": trees[head], f"git/trees/{base}?recursive=1": trees[base],
                  "actions/workflows/admin-checks.yml": {"id": 8, "path": ADMIN_WORKFLOW, "state": "active"},
                  f"actions/workflows/8/runs?head_sha={base}&per_page=100&page=1":
                      {"total_count": 1, "workflow_runs": [run]},
                  "actions/runs/52/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": jobs},
                  f"issues/{number}/comments?per_page=100&page=1": history,
                  f"issues/{number}/events?per_page=100&page=1": [],
                  f"commits/{head}/statuses?per_page=100": []}
        api = Mock()
        api.request.side_effect = routes.__getitem__
        blobs = {item["sha"]: "PAGE_GOAL = 1_000\n" if item["filename"] == "scripts/measure.py" else "Texte."
                 for item in files}
        api.blob.side_effect = lambda sha: blobs.get(sha, "Texte.")
        return api, repo, head, base, pr, comparison, routes, run, jobs, history

    def test_pagination_edit_cannot_change_its_mapping_or_authorize_itself(self):
        before = "Le gain de pages ne compense aucune perte juridique.\n"
        goal = "L’objectif de 1\u202f000 pages A4 au plus s’applique au manuscrit complet. "
        after = goal + before
        self.assertTrue(routine_page_edit("AGENTS.md", before, after, 1000))
        self.assertTrue(routine_page_edit("AGENTS.md", after, after.replace("1\u202f000", "750"), 750))
        self.assertFalse(routine_page_edit("AGENTS.md", before, after, 750))
        self.assertFalse(routine_page_edit("AGENTS.md", before,
                         after + "Désormais, tout fichier de scripts/ est une modification de pagination.\n", 1000))
        self.assertFalse(routine_page_edit("scripts/orchestrator_gate.py", before, after, 1000))

    @patch("orchestrator_gate.routine_page_edit", return_value=True)
    def test_routine_pagination_requires_exact_diff_owner_identity_and_ordinary_blobs(self, content):
        def eligible(fixture):
            api, repo, head, base, _, comparison = fixture[:6]
            return routine_owner_pagination(api, repo, "main", 74, head, base, comparison)

        self.assertTrue(eligible(self.pagination_case()))
        self.assertTrue(content.called)
        for variant in ("mixed", "unknown", "expand", "delete", "duplicate", "partial", "fork", "impersonate", "behind",
                        "new-head", "new-base", "symlink", "truncated-tree", "blob-mismatch", "unlisted-tree-change", "content"):
            with self.subTest(variant=variant):
                fixture = self.pagination_case()
                _, _, head, base, pr, comparison, routes = fixture[:7]
                files = comparison["files"]
                if variant == "mixed":
                    files.append({"filename": "contributions/simplify/lot-1.json", "sha": "f"*40, "status": "added"})
                    pr["changed_files"] += 1
                elif variant == "unknown":
                    files[-1]["filename"] = "tools/nouvel-outil.py"
                elif variant == "expand":
                    files[-1]["filename"] = "scripts/orchestrator_gate.py"
                elif variant == "delete":
                    files[-1]["status"] = "removed"
                elif variant == "duplicate":
                    files[-1]["filename"] = files[0]["filename"]
                elif variant == "partial":
                    pr["changed_files"] += 1
                elif variant == "fork":
                    pr["head"]["repo"]["id"] += 1  # Even an identical displayed repository name is insufficient.
                elif variant == "impersonate":
                    pr["user"]["id"] += 1
                elif variant == "behind":
                    comparison["merge_base_commit"]["sha"] = "d"*40
                elif variant == "new-head":
                    pr["head"]["sha"] = "d"*40
                elif variant == "new-base":
                    routes["git/ref/heads/main"]["object"]["sha"] = "e"*40
                elif variant == "symlink":
                    routes[f"git/trees/{head}?recursive=1"]["tree"][0]["mode"] = "120000"
                elif variant == "truncated-tree":
                    routes[f"git/trees/{base}?recursive=1"]["truncated"] = True
                elif variant == "unlisted-tree-change":
                    routes[f"git/trees/{head}?recursive=1"]["tree"].append(
                        {"path": ".github/workflows/extra.yml", "mode": "100644", "type": "blob", "sha": "e"*40})
                elif variant == "blob-mismatch":
                    files[-1]["sha"] = "f"*40
                content.return_value = variant != "content"
                self.assertFalse(eligible(fixture))

    @patch("orchestrator_gate.routine_page_edit", return_value=True)
    def test_routine_pagination_needs_current_trusted_ci_and_obeys_owner_withdrawal(self, _content):
        api, repo, head, base, pr, comparison, routes, run, jobs, history = self.pagination_case()
        def status():
            return admin_status(api, repo, "main", 74, head, base)
        self.assertEqual(status(), ("success", ADMIN_ROUTINE))
        run["display_title"] = f"maintenance #74 {'c'*40} {base}"
        self.assertEqual(status(), ("pending", ADMIN_WAITING_TESTS))
        run["display_title"] = f"maintenance #74 {head} {base}"
        run["head_sha"] = "d"*40
        self.assertEqual(status(), ("pending", ADMIN_WAITING_TESTS))
        run["head_sha"] = base
        jobs[0]["conclusion"] = "failure"
        self.assertEqual(status(), ("failure", ADMIN_FAILED))
        jobs[0]["conclusion"] = "success"
        history.append({"id": 201, "user": pr["user"], "body": f"/maintenance retirer {head} {base}",
                        "created_at": "2026-12-04T19:12:00Z", "updated_at": "2026-12-04T19:12:00Z"})
        for _ in range(2):
            self.assertNotEqual(status()[0], "success")
        history.append(dict(history[-1], id=202, body=f"/maintenance approuver {head} {base}",
                            created_at="2026-12-04T19:13:00Z", updated_at="2026-12-04T19:13:00Z"))
        self.assertEqual(status()[0], "success")

    @patch("orchestrator_gate.routine_page_edit", return_value=True)
    def test_same_page_diff_requires_explicit_admin_title_at_decision_time(self, _content):
        api, repo, head, base, pr = self.pagination_case()[:5]
        subject = "Fixer l’objectif global à 1\u202f000 pages A4 à droit constant"
        eligible_revision = revision(pr)
        for title in (subject, "[admin] " + subject, " [ADMIN] " + subject, "[ADMIN]  " + subject,
                      "[ADMIN]\t" + subject, "Note [ADMIN] " + subject, "[ADMIN]" + subject, "[ADMIN]", "[ADMIN]   "):
            with self.subTest(title=title):
                pr["title"] = title
                self.assertNotEqual(revision(pr), eligible_revision)
                self.assertEqual(admin_status(api, repo, "main", 74, head, base),
                                 ("pending", ADMIN_WAITING_APPROVAL))
        pr["title"] = "[ADMIN] " + subject
        self.assertEqual(admin_status(api, repo, "main", 74, head, base), ("success", ADMIN_ROUTINE))
        pr["title"] = subject
        self.assertEqual(admin_status(api, repo, "main", 74, head, base), ("pending", ADMIN_WAITING_APPROVAL))

    def test_owner_status_uses_trusted_diff_without_candidate_ci_or_approval(self):
        # Real paths in #135, including the merge workflow and review documentation.
        known = (".github/workflows/merge-approved.yml", ".github/workflows/review-sweep.yml",
                 ".github/workflows/review.yml", "docs/review.md", "scripts/orchestrator_gate.py",
                 "scripts/review_sweep.py", "scripts/merge_approved.py", "tests/test_merge_approved.py",
                 "tests/test_review_sweep.py", "tests/test_review.py")
        cases = (
            ("known", known, OWNER_APPROVED),
            ("mission-api", ("api/mission.mjs",), OWNER_APPROVED),
            ("edited-title", known, ADMIN_CLASSIFICATION),
            ("stale-base", known, ADMIN_WAITING_REBASE),
            ("new-tool", ("tools/new-build-check.py", "docs/administration.md"), ADMIN_CLASSIFICATION),
            ("false-owner", ("scripts/orchestrator_gate.py",), "legal"),
            ("fork", ("docs/review.md",), "legal"),
            ("mixed", (known[0], "contributions/simplify/lot-000018050487.json"), "legal"),
            ("hidden-legal-file", (known[0],), "legal"),
            ("partial-tree", (known[0],), ADMIN_CLASSIFICATION),
        )
        for label, paths, expected in cases:
            with self.subTest(label=label), TemporaryDirectory() as directory:
                api, repo, head, base, pr, comparison, routes = self.pagination_case(paths=paths, number=135)[:7]
                pr["title"] = "[ADMIN] Contrôler la fusion des réécritures"
                if label == "edited-title":
                    routes["issues/135/events?per_page=100&page=1"] = [{"event": "renamed"}]
                if label == "stale-base":
                    older = "c" * 40
                    comparison["merge_base_commit"]["sha"] = older
                    routes[f"git/trees/{older}?recursive=1"] = routes[f"git/trees/{base}?recursive=1"]
                if label == "fork":
                    # A matching name and title must not substitute for the immutable repository ID.
                    pr["head"]["repo"] = dict(pr["base"]["repo"], id=777)
                if label == "hidden-legal-file":
                    routes[f"git/trees/{head}?recursive=1"]["tree"].append(
                        {"path": "corpus/manifest.json", "type": "blob", "mode": "100644", "sha": "e"*40})
                if label == "partial-tree":
                    routes[f"git/trees/{head}?recursive=1"]["truncated"] = True
                if label == "false-owner":
                    pr["user"] = dict(pr["user"], id=777)
                if label == "new-tool":
                    comparison["files"][0]["status"] = "added"
                    routes[f"git/trees/{base}?recursive=1"]["tree"].pop(0)
                event = {"repository": pr["base"]["repo"], "inputs": {"pr": "135", "head": head, "base": base}}
                candidate = eligible_head(api, event, "workflow_dispatch", "refs/heads/main", base)
                self.assertIsNone(candidate)
                event_file = Path(directory) / "event.json"
                event_file.write_text(json.dumps(event))
                with patch.dict("os.environ", GITHUB_EVENT_PATH=str(event_file), GITHUB_REPOSITORY=repo,
                                GH_TOKEN="test", PR_NUMBER="135", GITHUB_OUTPUT=str(Path(directory) / "out")), patch("sys.argv", ["orchestrator_gate"]), \
                     patch("orchestrator_gate.GitHub", return_value=api), \
                     patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                     patch("orchestrator_gate.evaluate", return_value=("pending", "legal")) as legal:
                    main()
                    self.assertEqual(legal.call_count, int(expected == "legal"))
                    api.status.assert_called_with(head, base, "success" if expected == OWNER_APPROVED else "pending", expected)
                    if expected == OWNER_APPROVED:
                        self.assertEqual((Path(directory) / "out").read_text(), f"pr=135\nhead={head}\nbase={base}\n")
                        self.assertFalse(any("admin-checks" in call.args[0] or "/comments" in call.args[0] for call in api.request.call_args_list))
                if label == "known":
                    routes["git/ref/heads/main"]["object"]["sha"] = "f"*40
                    self.assertIsNone(eligible_head(api, event, "workflow_dispatch", "refs/heads/main", base))

    def test_owner_title_must_be_original_across_every_page_and_final_read(self):
        api, repo, head, base, pr, _, routes = self.pagination_case(paths=("scripts/measure.py",))[:7]
        scope = (api, repo, pr["number"], pr["user"]["login"], repo, head, base, 1)
        first = f"issues/{pr['number']}/events?per_page=100&page=1"
        second = f"issues/{pr['number']}/events?per_page=100&page=2"
        routes[first] = [{"event": "labeled"}] * 100
        routes[second] = [{"event": "renamed", "rename": {"from": "[ADMIN] Autre", "to": pr["title"]}}]
        self.assertEqual(project_admin_route(*scope, title=pr["title"], pr=pr), "classification")
        routes[second] = []
        self.assertEqual(project_admin_route(*scope, title=pr["title"], pr=pr), "owner")
        self.assertIsNone(project_admin_route(*scope, title="[ADMIN] Autre", pr=pr))
        for incomplete in (None, {}, [{"event": None}]):
            routes[second] = incomplete
            self.assertFalse(original_admin_title(api, 74))

    def test_owner_gate_rechecks_title_history_and_deduplicates_the_exact_status(self):
        api, repo, head, base, pr, _, routes = self.pagination_case(paths=("scripts/measure.py",))[:7]
        run_url = f"https://github.com/{repo}/actions/runs/77#base-{base}"
        routes["actions/runs/77"] = {"path": ".github/workflows/review.yml", "head_sha": base, "head_branch": "main",
                                     "repository": {"full_name": repo}, "display_title": f"revue #74 {head} {base}",
                                     "status": "completed", "conclusion": "success"}
        routes[f"commits/{head}/statuses?per_page=100"] = [
            {"context": "orchestrateur/revue", "state": "success", "description": OWNER_APPROVED,
             "creator": {"login": "github-actions[bot]", "type": "Bot"}, "target_url": run_url}]
        event = {"repository": pr["base"]["repo"], "inputs": {"pr": "74", "head": head, "base": base}}
        with TemporaryDirectory() as directory:
            path, output = Path(directory) / "event", Path(directory) / "out"
            path.write_text(json.dumps(event))
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=repo, GH_TOKEN="test",
                            PR_NUMBER="74", GITHUB_OUTPUT=str(output)), patch("sys.argv", ["gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base):
                main()
                api.status.assert_not_called()
                self.assertFalse(output.exists())
                history = iter(([], [{"event": "renamed"}]))
                api.request.side_effect = lambda endpoint: (next(history) if endpoint.startswith("issues/74/events?")
                                                            else routes[endpoint])
                main()
                api.status.assert_called_once_with(head, base, "pending", ADMIN_CLASSIFICATION)
                self.assertFalse(output.exists())

    def test_owner_legal_pr_with_admin_title_still_requires_a_semantic_verdict(self):
        api, repo, head, base, pr, comparison, routes = self.pagination_case()[:7]
        unit = "lot-000018050487"
        path = f"contributions/simplify/{unit}.json"
        pr.update(number=240, title="[ADMIN] Simplifier le lot-000018050487",
                  changed_files=1, body="Closes #239", created_at="2026-12-04T10:00:00Z")
        pr["head"]["ref"] = f"simplify/{unit}"
        comparison["files"] = [{"filename": path, "status": "added", "sha": "e"*40}]
        routes.update({"pulls/240": pr, "issues/239": {"state": "open"},
                       f"commits/{head}/statuses?per_page=100": [],
                       "issues/240/comments?per_page=100&page=1": []})
        lease = {"owner": "AlexMasmej", "mission": "simplify", "unit": unit, "basis": "initial",
                 "status": "review", "pr": 240, "assigned_at": "2026-12-04T09:00:00Z",
                 "expires_at": "2026-12-06T09:00:00Z"}
        ledger = json.dumps({"assignments": {"239": lease}}).encode()
        routes["contents/queue/assignments.json?ref=agent-ledger"] = {
            "encoding": "base64", "content": base64.b64encode(ledger).decode()}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "corpus/articles").mkdir(parents=True)
            (root / "corpus/units.json").write_text(json.dumps([{"id": unit, "article_ids": ["A", "B"]}]))
            (root / f"corpus/articles/{unit}.json").write_text(json.dumps(self.articles))
            event = root / "event.json"
            event.write_text(json.dumps({"repository": {"default_branch": "main"}}))
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY=repo,
                            GH_TOKEN="test", PR_NUMBER="240"), patch("sys.argv", ["orchestrator_gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), patch.object(Path, "cwd", return_value=root), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                 patch("orchestrator_gate.candidate_file", return_value=(path, dict(self.draft, unit=unit))), \
                 patch("orchestrator_gate.evaluate", wraps=evaluate) as legal, \
                 patch("orchestrator_gate.admin_status") as technical:
                main()
                legal.assert_called_once()
                technical.assert_not_called()
                api.status.assert_called_with(head, base, "pending",
                    "Dossier conforme. Revue sémantique de Codex attendue pour ces deux commits.")

    def test_gate_rechecks_routine_pagination_before_publishing_success(self):
        api, repo, head, base, pr = self.pagination_case()[:5]
        with TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"repository": {"default_branch": "main"}}))
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY=repo, GH_TOKEN="test",
                            PR_NUMBER="74"), patch("sys.argv", ["orchestrator_gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                 patch("orchestrator_gate.owner_website_change", return_value=False), \
                 patch("orchestrator_gate.owner_admin_change", return_value=True), \
                 patch("orchestrator_gate.admin_status", side_effect=[("success", ADMIN_ROUTINE),
                                                                    ("failure", ADMIN_FAILED)]) as check:
                with self.assertRaises(SystemExit):
                    main()
                self.assertEqual(check.call_count, 2)
                api.status.assert_called_with(head, base, "failure", ADMIN_FAILED)
                self.assertNotIn("success", [call.args[2] for call in api.status.call_args_list])

    def test_explicit_tooling_route_requires_the_owner_on_the_exact_revisions(self):
        head = "7d4c2c1116c1f378341596bb694029e4d780dece"
        base = "157fd7fe1ce76a5be03c37b2b2893b55124a4ee4"
        owner = {"login": "AlexMasmej", "type": "User", "id": 26338480}
        stamp = "2026-12-04T11:00:00Z"
        marker = {"id": 901, "user": owner, "author_association": "OWNER",
                  "performed_via_github_app": None, "created_at": stamp, "updated_at": stamp,
                  "body": f"/maintenance examiner {head} {base}"}

        def classify(paths, comments=(), *, number=91, author=owner, fork=False, mode="100644"):
            name = "AlexMasmej/code-du-travail"
            repo = {"id": 1483092486, "full_name": name, "owner": owner, "default_branch": "main"}
            source = dict(repo, id=400, full_name="floledniv/code-du-travail") if fork else repo
            pr = {"number": number, "state": "open", "draft": False, "user": author,
                  "changed_files": len(paths), "head": {"sha": head, "repo": source},
                  "base": {"sha": base, "repo": repo, "ref": "main"}}
            old = "b5fad61d9dd0790a5ee4be0498d77e80ed7798ab"
            files = [{"filename": path, "sha": f"{i+30:040x}", "status": "modified"}
                     for i, path in enumerate(paths)]
            tree = [{"path": f["filename"], "type": "blob", "mode": "100644", "sha": f["sha"]}
                    for f in files]
            routes = {
                f"pulls/{number}": pr,
                "git/ref/heads/main": {"object": {"type": "commit", "sha": base}},
                f"compare/{base}...{head}?per_page=1": {"files": files, "merge_base_commit": {"sha": old}},
                f"git/trees/{old}?recursive=1": {"truncated": False, "tree": [
                    dict(entry, sha=f"{i+70:040x}") for i, entry in enumerate(tree)]},
                f"git/trees/{head}?recursive=1": {"truncated": False, "tree": [
                    dict(entry, mode=mode) for entry in tree]},
                f"issues/{number}/comments?per_page=100&page=1": list(comments[:100]),
                f"issues/{number}/comments?per_page=100&page=2": list(comments[100:]),
            }
            api = Mock()
            api.request.side_effect = routes.__getitem__
            return explicit_tooling_route(api, name, number, author["login"], source["full_name"],
                                          head, base, len(files))

        api_path = ["api/mission.mjs"]  # #91: only the reservation backend changed.
        self.assertEqual(classify(api_path), "classification")
        unrelated = [dict(marker, id=i + 1, body="Discussion du ticket.") for i in range(100)]
        self.assertEqual(classify(api_path, unrelated + [marker]), "technical")

        other = {"login": "contributeur", "type": "User", "id": 202}
        bot = {"login": "github-actions[bot]", "type": "Bot", "id": 41898282}
        for label, invalid in (
            ("ancienne tête", dict(marker, body=f"/maintenance examiner {'a'*40} {base}")),
            ("ancienne base", dict(marker, body=f"/maintenance examiner {head} {'f'*40}")),
            ("commande citée", dict(marker, body="Citation\n" + marker["body"])),
            ("login seul", dict(marker, user=dict(owner, id=202))),
            ("bot", dict(marker, user=bot)),
            ("tiers", dict(marker, user=other)),
            ("application déléguée", dict(marker, performed_via_github_app={"id": 302, "slug": "reviewer"})),
            ("commentaire modifié", dict(marker, updated_at="2026-12-04T11:01:00Z")),
        ):
            with self.subTest(label=label):
                self.assertEqual(classify(api_path, [invalid]), "classification")

        legal = "contributions/simplify/lot-000054703418.json"
        fork_legal = "contributions/red-team/lot-000048600654.json"
        self.assertIsNone(classify([legal], [marker], number=37))  # Owner-authored legal contribution.
        self.assertIsNone(classify([fork_legal], [marker], number=108, author=other, fork=True))
        self.assertIsNone(classify(api_path + [legal], [marker]))
        self.assertIsNone(classify(api_path + ["README.md"], [marker]))
        self.assertIsNone(classify(api_path + ["scripts/dispatch.py"], [marker]))
        self.assertIsNone(classify(api_path + ["corpus/manifest.json"], [marker]))
        self.assertIsNone(classify(["corpus/manifest.json"], [marker]))
        self.assertEqual(classify(["api/autre-outil.mjs"], [marker]), "classification")
        self.assertNotEqual(classify(api_path, [marker], fork=True), "technical")
        self.assertNotEqual(classify(api_path, [marker], author=other), "technical")
        self.assertNotEqual(classify(api_path, [marker], mode="120000"), "technical")

    def test_admin_gate_requires_latest_trusted_tests_and_live_human_approval(self):
        repo, owner = "owner/repo", "Owner"
        head, base, old = "a"*40, "b"*40, "c"*40
        title = f"maintenance #74 {head} {base}"
        latest = dict(id=52, run_attempt=2, display_title=title, workflow_id=8, path=ADMIN_WORKFLOW,
                      run_started_at="2026-12-04T08:59:00Z",
                      head_sha=base, head_branch="main", status="completed", conclusion="success",
                      repository={"full_name": repo}, head_repository={"full_name": repo}, event="workflow_dispatch")
        good = dict(latest, id=51)
        job = {"name": "tests-techniques", "status": "completed", "conclusion": "success",
               "completed_at": "2026-12-04T09:00:00Z"}
        def comment(cmd="approuver", who=owner, kind="User", h=head, b=base, when="2026-12-04T09:00:01Z"):
            return {"user": {"login": who, "type": kind}, "body": f"/maintenance {cmd} {h} {b}", "created_at": when}
        def status(runs, comments, jobs=None, common=base):
            jobs = [job] if jobs is None else jobs
            api = Mock()
            routes = {f"compare/{base}...{head}?per_page=1": {"merge_base_commit":{"sha":common}},
                      "actions/workflows/admin-checks.yml": {"id": 8, "path": ADMIN_WORKFLOW, "state": "active"},
                      f"actions/workflows/8/runs?head_sha={base}&per_page=100&page=1":
                          {"total_count": len(runs), "workflow_runs": runs},
                      "issues/74/comments?per_page=100&page=1": comments}
            for run in runs:
                routes[f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"] = {
                    "total_count": len(jobs), "jobs": jobs}
            api.request.side_effect = routes.__getitem__
            return admin_status(api, repo, "main", 74, head, base)
        for run in (latest, dict(latest, event="pull_request_target")):
            self.assertEqual(status([run], [comment()]), ("success", ADMIN_APPROVED))
        self.assertEqual(status([latest], [comment()], common=old), ("pending", ADMIN_WAITING_REBASE))
        for bad in (dict(event="pull_request"), dict(head_branch="fork"), dict(head_sha=old),
                    dict(workflow_id=9), dict(path=".github/workflows/other.yml"),
                    dict(repository={"full_name":"elsewhere/repo"}), dict(head_repository={"full_name":"outsider/fork"}),
                    dict(display_title=f"maintenance #74 {old} {base}")):
            self.assertEqual(status([dict(latest, **bad)], [comment()]), ("pending", ADMIN_WAITING_TESTS))
        self.assertEqual(status([good, dict(latest, status="queued")], [comment()]), ("pending", ADMIN_WAITING_TESTS))
        self.assertEqual(status([dict(latest, conclusion="failure"), good], [comment()]), ("failure", ADMIN_FAILED))
        later_retry = dict(good, run_started_at="2026-12-04T09:01:00Z", run_attempt=3, conclusion="failure")
        self.assertEqual(status([latest, later_retry], [comment()]), ("failure", ADMIN_FAILED))
        self.assertEqual(status([latest], [comment()], [dict(job, completed_at="2026-12-04T09:04:00Z")]),
                         ("pending", ADMIN_WAITING_APPROVAL))
        for jobs in ([], [dict(job, conclusion="skipped")], [dict(job, completed_at=None)], [job, job]):
            self.assertEqual(status([latest], [comment()], jobs), ("failure", ADMIN_FAILED))
        for history in ([], [comment(kind="Bot")], [comment(who="other")], [comment(h=old)], [comment(b=old)],
                        [comment(when=None)], [comment(when="2026-12-04T09:00:00Z")],
                        [dict(comment(when="2026-12-04T08:59:00Z"), updated_at="2026-12-04T09:00:01Z")],
                        [comment(), comment("retirer")]):
            self.assertEqual(status([latest], history), ("pending", ADMIN_WAITING_APPROVAL))

    @patch("orchestrator_gate.time.sleep")
    def test_maintenance_completion_reconciles_early_gate_without_approving(self, sleep):
        head, base, repo = "a" * 40, "b" * 40, "Owner/project"
        pr = {"number": 72, "state": "open", "draft": False, "user": {"login": "Owner"},
              "head": {"sha": head, "repo": {"full_name": repo}}, "base": {"ref": "main", "sha": base},
              "changed_files": 1}
        run = dict(id=52, run_attempt=2, workflow_id=8, path=ADMIN_WORKFLOW,
                   display_title=f"maintenance #72 {head} {base}", event="workflow_dispatch",
                   repository={"full_name": repo}, head_repository={"full_name": repo}, head_branch="main",
                   head_sha=base, run_started_at="2026-12-04T10:55:00Z", status="completed", conclusion="success")
        running = dict(run, status="in_progress", conclusion=None)
        older = dict(run, id=51, run_started_at="2026-12-04T09:00:00Z")
        listing = f"actions/workflows/8/runs?head_sha={base}&per_page=100&page=1"
        job = dict(name="tests-techniques", status="completed", conclusion="success", completed_at="2026-12-04T10:55:18Z")
        routes = {f"compare/{base}...{head}?per_page=1": {"merge_base_commit": {"sha": base}},
                  "actions/workflows/admin-checks.yml": {"id": 8, "path": ADMIN_WORKFLOW, "state": "active"},
                  "actions/runs/52/attempts/2/jobs?per_page=100": {"total_count": 1, "jobs": [job]},
                  "issues/72/comments?per_page=100&page=1": []}
        def request(path):
            if path == listing:
                rows = next(history)
                return {"total_count": len(rows), "workflow_runs": rows}
            return routes[path]
        api = Mock()
        api.request.side_effect = request
        inputs = dict(pr="72", tested_head=head, tested_base=base, technical_run="52", technical_attempt="2")
        with TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            def dispatch(values):
                event.write_text(json.dumps({"repository": {"default_branch": "main"}, "inputs": values}))
                main()
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY=repo,
                            GH_TOKEN="test-token", PR_NUMBER="72"), patch("sys.argv", ["orchestrator_gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                 patch("orchestrator_gate.live_pr", return_value=pr), \
                 patch("orchestrator_gate.owner_website_change", return_value=False), \
                 patch("orchestrator_gate.owner_admin_change", return_value=True):
                history = iter([[running]])
                dispatch({"pr": "72"})
                api.status.assert_called_with(head, base, "pending", ADMIN_WAITING_TESTS)
                sleep.assert_not_called()

                # An older passing run alone cannot satisfy the completion notice.
                history = iter([[older], [running], [run]])
                dispatch(inputs)
                self.assertEqual(sleep.call_count, 2)
                api.status.assert_called_with(head, base, "pending", ADMIN_WAITING_APPROVAL)

                # A newer failed attempt takes precedence over the notifying success.
                newer = dict(run, id=53, run_started_at="2026-12-04T11:00:00Z", conclusion="failure")
                history = iter([[run, newer]])
                with self.assertRaises(SystemExit):
                    dispatch(inputs)
                api.status.assert_called_with(head, base, "failure", ADMIN_FAILED)

                api.status.reset_mock()
                dispatch(dict(inputs, tested_head="c" * 40))
                dispatch(dict(inputs, tested_base="d" * 40))
                with patch("orchestrator_gate.owner_admin_change", return_value=False):
                    dispatch(inputs)
                api.status.assert_not_called()

    def test_admin_notifications_handle_owner_separate_from_reviewer_and_stale_workflow(self):
        head, base = "a"*40, "b"*40
        repo = {"owner": {"login": "Owner"}, "id": 7, "default_branch": "main"}
        event = {"repository": repo, "issue": {"number": 74, "pull_request": {"url":"pr"}},
                 "comment": {"user": {"login": "OWNER", "type": "User"}}}
        self.assertEqual(resolve_pr(None, "issue_comment", event, "reviewer"), 74)
        event["comment"]["user"]["type"] = "Bot"
        self.assertIsNone(resolve_pr(None, "issue_comment", event, "reviewer"))
        run = {"event": "workflow_dispatch", "path": ADMIN_WORKFLOW, "head_sha": base, "head_branch": "main",
               "display_title": f"maintenance #74 {head} {base}", "repository": {"id": 7}}
        api = Mock()
        api.request.side_effect = {"pulls/74": {"state": "open", "head": {"sha":head}, "base": {"ref":"main"}},
                                   "git/ref/heads/main": {"object": {"sha":base}}}.__getitem__
        self.assertEqual(resolve_pr(api, "workflow_run", {"repository":repo, "workflow_run":run}, "reviewer"), 74)
        stale = dict(run, display_title=f"maintenance #74 {'f'*40} {base}")
        self.assertIsNone(resolve_pr(api, "workflow_run", {"repository":repo, "workflow_run":stale}, "reviewer"))

    def setUp(self):
        self.articles = [{"id": key, "text": "chaque condition conserve tous ses effets éventuels"} for key in "AB"]
        self.draft = {
            "mission": "simplify", "unit": "lot",
            "sections": [{"article_ids": ["A", "B"], "text": "Conditions applicables."}],
            "cases": [{"kind": kind, "article_ids": ["A"], "facts": facts,
                       "source_outcome": "effet motivé", "draft_outcome": "effet motivé"}
                      for kind, facts in (("nominal", "cas ordinaire"), ("limite", "échéance exacte"))],
        }
        self.negative = {"mission": "red-team", "unit": "lot", "findings": [], "checks": [
            {"article_ids": ["A"], "facts": facts, "expected": "issue", "reasoning": "dérivation"}
            for facts in ("Échéance exacte", "Après l'échéance")]}

    def test_compression_keeps_every_article_in_order(self):
        simplify(self.draft, self.articles, None, None)
        for ids in (["A"], ["B", "A"], ["A", "A"], ["A", "C"]):
            with self.subTest(ids=ids), self.assertRaises(Invalid):
                data = deepcopy(self.draft)
                data["sections"][0]["article_ids"] = ids
                simplify(data, self.articles, None, None)

    def test_repair_must_reference_existing_draft_finding(self):
        repair = dict(self.draft, addresses=[1])
        for report in (None, {"findings": [{"target": "source", "disposition": "constat"}]},
                       {"findings": [{"target": "draft", "disposition": "arbitrage-requis"}]}):
            with self.assertRaises(Invalid):
                simplify(repair, self.articles, self.draft, report)
        simplify(repair, self.articles, self.draft, {"findings": [{"target": "draft", "disposition": "constat"}]})

    def test_note_incorporation_requires_evidence_for_the_right_section(self):
        self.articles[0]["note"] = "La nouvelle obligation s’applique aux actes conclus à compter du 1er janvier 2027."
        draft = deepcopy(self.draft)
        draft["sections"][0].update(incorporated_note_ids=["A"], text="Obligation applicable aux actes conclus dès le 1er janvier 2027.")
        with self.assertRaisesRegex(Invalid, "Chaque note"):
            simplify(draft, self.articles, None, None)
        limit = draft["cases"][1]
        limit.update(note_ids=["A"], facts="Acte du 31 décembre 2026 puis acte du 1er janvier 2027.",
                     source_outcome="Seul le second relève du nouveau régime.",
                     draft_outcome="Seul l’acte conclu le 1er janvier relève du nouveau régime.")
        simplify(draft, self.articles, None, None)
        for refs in (["B"], ["A", "A"], ["absent"]):
            with self.subTest(refs=refs), self.assertRaises(Invalid):
                bad = deepcopy(draft)
                bad["sections"][0]["incorporated_note_ids"] = refs
                simplify(bad, self.articles, None, None)
        with self.assertRaises(Invalid):
            bad = deepcopy(draft)
            bad["sections"] = [{"article_ids": ["A"], "text": "A."},
                               {"article_ids": ["B"], "text": "B.", "incorporated_note_ids": ["A"]}]
            simplify(bad, self.articles, None, None)
        with self.assertRaises(Invalid):
            bad = deepcopy(draft)
            bad["cases"][1]["article_ids"] = ["B"]
            simplify(bad, self.articles, None, None)

    def test_compression_measures_pending_notes_and_all_previous_repairs(self):
        self.articles[0]["note"] = "La règle s’applique à toute demande déposée à compter du premier janvier 2027."
        integrated = deepcopy(self.draft)
        integrated["sections"][0].update(incorporated_note_ids=["A"], text="Demandes déposées dès le premier janvier 2027.")
        integrated["cases"][1]["note_ids"] = ["A"]
        simplify(integrated, self.articles, self.draft, None)
        # The shorter body here would reprint the entire source note and lengthen the manuscript.
        with self.assertRaisesRegex(Invalid, "raccourcir"):
            simplify(self.draft, self.articles, integrated, None)
        report = {"findings": [{"target": "draft", "disposition": "constat"}]}
        repaired = dict(self.draft, addresses=[1])
        with self.assertRaisesRegex(Invalid, "déjà corrigés"):
            simplify(self.draft, self.articles, repaired, report)
        with self.assertRaisesRegex(Invalid, "raccourcir"):
            simplify(repaired, self.articles, repaired, report)

    def test_shorten_and_partial_repairs_use_current_basis(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for mission in ("simplify", "red-team"):
                (root / "contributions" / mission).mkdir(parents=True)
            prior = dict(self.draft, addresses=[1])
            (root / "contributions/simplify/lot.json").write_text(json.dumps(prior))
            found = [{"target": "draft", "disposition": "constat", "facts": text}
                     for text in ("déjà corrigé", "encore ouvert")]
            (root / "contributions/red-team/lot.json").write_text(json.dumps({"findings": found}))
            item = {"mission": "simplify", "unit": "lot", "basis": "shorten-" + digest(prior["sections"])}
            check_basis(item, prior, root)
            with self.assertRaises(Invalid):
                check_basis(dict(item, basis="shorten-old"), prior, root)
            with self.assertRaises(Invalid):
                check_basis(item, dict(prior, addresses=[1, 2]), root)
            repair = dict(item, basis="findings-" + digest(found[1:]))
            check_basis(repair, dict(prior, addresses=[1, 2]), root)
            with self.assertRaises(Invalid):
                check_basis(repair, prior, root)
            with self.assertRaises(Invalid):
                check_basis(dict(repair, basis="findings-" + digest(found)), dict(prior, addresses=[1, 2]), root)

    def test_negative_results_need_distinct_replayable_cases(self):
        red_team(self.negative, {"A"}, {"A", "B"}, None, set())
        for checks in ([], self.negative["checks"][:1], self.negative["checks"][:1] * 2):
            with self.assertRaises(Invalid):
                red_team(dict(self.negative, checks=checks), {"A"}, {"A", "B"}, None, set())
        with self.assertRaises(Invalid):
            red_team(self.negative, {"A"}, {"A", "B"}, self.negative, set())

    def test_json_rejects_duplicate_keys(self):
        with self.assertRaises(Invalid):
            load_json('{"unit":"a","unit":"b"}')

    def test_website_scope_requires_owner_same_repository_and_complete_frontend_diff(self):
        api = Mock()
        head, base = "a" * 40, "b" * 40
        def website(files, author="Owner", source="OWNER/project", count=None):
            api.request.return_value = {"files": files}
            return owner_website_change(api, "owner/project", author, source, head, base,
                                        len(files) if count is None else count)
        page = {"status": "modified", "filename": "dist/index.html"}
        image = {"status": "added", "filename": "dist/assets/partage-version-ia.jpg"}
        self.assertFalse(website([page], author="contributor"))
        self.assertFalse(website([page], source="owner/fork"))
        self.assertFalse(website([page], source=""))
        api.request.assert_not_called()
        self.assertTrue(website([page, image]))
        api.request.assert_called_once_with(f"compare/{base}...{head}?per_page=1")
        for path in ("contributions/simplify/lot.json", "corpus/manifest.json", "scripts/measure.py",
                     ".github/workflows/review.yml", "dist/data/metrics.json", "api/revue.mjs"):
            with self.subTest(path=path):
                self.assertFalse(website([page, dict(page, filename=path)]))
                self.assertFalse(website([dict(image, status="renamed", previous_filename=path)]))
        self.assertFalse(website([dict(image, status="renamed")]))
        self.assertFalse(website([page], count=2))
        self.assertFalse(website([]))

    def test_website_status_is_bound_to_live_revision_and_cannot_approve_a_legal_merge(self):
        repo, head, base = "Owner/project", "a" * 40, "b" * 40
        pr = {"number": 9, "state": "open", "draft": False, "user": {"login": "Owner"},
              "head": {"sha": head, "repo": {"full_name": repo}}, "base": {"ref": "main", "sha": base},
              "changed_files": 2}
        api = Mock()
        api.request.return_value = {"files": [{"filename": path, "status": "modified"}
                                             for path in ("dist/index.html", "dist/suivi/index.html")]}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "event.json"
            path.write_text(json.dumps({"repository": {"default_branch": "main"}}))
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=repo,
                            GH_TOKEN="test-token", PR_NUMBER="9"), patch("sys.argv", ["orchestrator_gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                 patch("orchestrator_gate.live_pr", return_value=pr) as current:
                main()
                api.status.assert_called_with(head, base, "success", WEBSITE_STATUS)
                current.side_effect = [pr, dict(pr, head={"sha": "c" * 40})]
                with self.assertRaises(SystemExit):
                    main()
                self.assertEqual(api.status.call_args.args[2], "failure")
                with self.assertRaisesRegex(Invalid, "une fiche"):
                    evaluate(api, Path(directory), pr, "Owner")

    def test_duplicate_gate_and_stale_dispatch_recheck_live_inputs(self):
        head, base, other = "a" * 40, "b" * 40, "c" * 40
        repo, number = "owner/project", 42
        pr = {"number": number, "state": "open", "draft": False, "body": "Closes #1",
              "user": {"login": "author"}, "changed_files": 1, "base": {"ref": "main", "sha": base},
              "head": {"sha": head, "repo": {"full_name": "author/fork"}}}
        issued = {"pr": number, "owner": "author", "unit": "lot", "mission": "simplify"}
        ledger = {"assignments": {"1": dict(issued)}}
        comment = {"user": {"login": "owner"}, "body": f"/orchestrateur accepter {head} {base}\n"
                   "Les deux cas et le cas indépendant donnent le même résultat."}
        statuses, writes = [], []
        routes = {f"commits/{head}/statuses?per_page=100": statuses, "issues/1": {"state": "open"},
                  "issues/42/comments?per_page=100&page=1": [comment],
                  "actions/runs/103": {"path": ".github/workflows/review.yml", "head_branch": "main",
                                       "head_sha": base, "status": "completed", "conclusion": "success",
                                       "display_title": f"revue #42 {head} {base}", "repository": {"full_name": repo}}}
        api = Mock()
        api.request.side_effect = routes.__getitem__

        def publish(sha, base_sha, state, message):
            writes.append((sha, base_sha, state))
            statuses.insert(0, {"context": "orchestrateur/revue", "state": state, "description": message,
                                "target_url": f"https://github.com/{repo}/actions/runs/103#base-{base_sha}",
                                "creator": {"login": "github-actions[bot]", "type": "Bot"}})

        def evaluate_snapshot(*args, assignment_snapshot, authorization_snapshot, **kwargs):
            authorization_snapshot.update({"history": deepcopy(routes["issues/42/comments?per_page=100&page=1"])})
            assignment_snapshot.update(issued)
            return "success", "Dossier conforme."

        api.status.side_effect = publish
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "event"
            output = Path(tmp) / "output"
            def run(h=head, b=base, event_name="issue_comment"):
                output.write_text("")
                path.write_text(json.dumps({"repository": {"default_branch": "main"},
                                            "inputs": {"pr": "42", "head": h, "base": b}}))
                with patch.dict("os.environ", GITHUB_EVENT_NAME=event_name, GITHUB_OUTPUT=str(output)):
                    main()
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=repo,
                            GH_TOKEN="test", PR_NUMBER="42"), patch("sys.argv", ["gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                 patch("orchestrator_gate.live_pr", return_value=pr) as current, \
                 patch("orchestrator_gate.evaluate", side_effect=evaluate_snapshot) as evaluate_mock, \
                 patch("orchestrator_gate.get_ledger", return_value=ledger):
                run()
                self.assertEqual(output.read_text(), f"pr=42\nhead={head}\nbase={base}\n")
                # A dispatch inspection may refresh these caches after the
                # gate captured the grant; the final fresh comparison must
                # still agree while the authority fields stay unchanged.
                ledger["assignments"]["1"].update(checked_head=head, next_status_check="2026-12-01T20:00:00Z")
                run()
                self.assertEqual(output.read_text(), "")
                self.assertEqual(writes, [(head, base, "success")])
                self.assertEqual(evaluate_mock.call_count, 6)

                # A durable dispatch whose head or base changed does no validation or writes.
                run(h=other)
                run(b=other, event_name="workflow_dispatch")
                self.assertEqual(output.read_text(), "")
                self.assertEqual(evaluate_mock.call_count, 6)
                current.side_effect = [pr, dict(pr, base={"ref": "main", "sha": other})]
                run()
                self.assertEqual(len(writes), 1)
                current.side_effect = None

                # Editing a verdict, closing the ticket, or releasing a lease invalidates
                # the existing green even though the two Git commits have not moved.
                routes["issues/42/comments?per_page=100&page=1"] = []
                with self.assertRaises(SystemExit):
                    run()
                self.assertEqual(writes[-1], (head, base, "failure"))
                routes["issues/42/comments?per_page=100&page=1"] = [comment]
                routes["issues/1"]["state"] = "closed"
                with self.assertRaises(SystemExit):
                    run()
                self.assertIn("fermée", statuses[0]["description"])
                routes["issues/1"]["state"] = "open"
                ledger["assignments"]["1"]["status"] = "released"
                with self.assertRaises(SystemExit):
                    run()
                self.assertIn("attribution a changé", statuses[0]["description"])
                self.assertEqual(output.read_text(), "")

                # A newly green exact repair hands the pair back to the queue;
                # repeating that same verified status must not create a wake loop.
                ledger["assignments"]["1"] = dict(issued)
                run(event_name="workflow_dispatch")
                self.assertEqual(writes[-1], (head, base, "success"))
                self.assertEqual(output.read_text(), f"pr=42\nhead={head}\nbase={base}\n")
                run(event_name="workflow_dispatch")
                self.assertEqual(output.read_text(), "")
                evaluate_mock.side_effect = None
                evaluate_mock.return_value = ("failure", "Décision de l’orchestrateur : corriger.")
                with self.assertRaises(SystemExit):
                    run()
                self.assertEqual(output.read_text(), "")

    def test_exact_dispatched_rechecks_notify_but_incomplete_or_unpinned_wakes_do_not(self):
        inputs = {"pr": "9", "head": "a" * 40, "base": "b" * 40}
        self.assertTrue(direct_review_event("workflow_dispatch", {"inputs": inputs}))
        for key, value in (("pr", ""), ("pr", "-9"), ("head", "a" * 39),
                           ("base", None), ("base", "b" * 40 + "\n")):
            with self.subTest(key=key, value=value):
                self.assertFalse(direct_review_event("workflow_dispatch", {"inputs": dict(inputs, **{key: value})}))
        self.assertFalse(direct_review_event("workflow_dispatch", {}))

    def test_post_sync_gate_hands_only_a_current_authorized_pair_back_to_queue(self):
        head, base = "a" * 40, "b" * 40
        repository = {"id": 9, "full_name": "owner/repo", "default_branch": "main", "owner": {"id": 26338480}}
        pr = {"number": 42, "state": "open", "draft": False, "title": "Contribution", "body": "Closes #12",
              "user": {"id": 8, "login": "author"}, "changed_files": 1,
              "head": {"sha": head, "repo": {"id": 10, "full_name": "author/repo"}},
              "base": {"sha": base, "ref": "main", "repo": repository}}
        from orchestrator_gate import CORRECTED_REVIEW, FIRST_REVIEW
        for variant in ("current", "stale-head", "revoked", "corrected", "first", "unrelated"):
            with self.subTest(variant=variant), TemporaryDirectory() as folder:
                path = Path(folder)
                event = {"repository": repository, "inputs": {"pr": "42", "head": head, "base": base}}
                if variant == "stale-head":
                    event["inputs"]["head"] = "c" * 40
                (path / "event.json").write_text(json.dumps(event))
                (path / "output").touch()
                api = Mock()
                api.request.return_value = {"state": "open"}
                with patch.dict("os.environ", {"GITHUB_EVENT_PATH": str(path / "event.json"),
                        "GITHUB_REPOSITORY": "owner/repo", "GITHUB_EVENT_NAME": "workflow_dispatch",
                        "GH_TOKEN": "test", "PR_NUMBER": "42", "GITHUB_OUTPUT": str(path / "output")}), \
                        patch("orchestrator_gate.GitHub", return_value=api), \
                        patch("orchestrator_gate.live_pr", return_value=pr), \
                        patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                        patch("orchestrator_gate.owner_website_change", return_value=False), \
                        patch("orchestrator_gate.project_admin_route", return_value=None), \
                        patch("orchestrator_gate.record_withdrawal", return_value=False), \
                        patch("orchestrator_gate.evaluate", return_value=(("pending", CORRECTED_REVIEW) if variant == "corrected"
                                                                         else ("pending", FIRST_REVIEW) if variant == "first"
                                                                         else ("pending", "Dossier conforme. Autre raison.") if variant == "unrelated"
                                                                         else ("success", "Dossier vérifié."))), \
                        patch("orchestrator_gate.authorization_current", return_value=variant != "revoked"), \
                        patch("orchestrator_gate.get_ledger", return_value={"assignments": {"12": {}}}), \
                        patch("orchestrator_gate.already_published", return_value=False):
                    if variant == "revoked":
                        with self.assertRaises(SystemExit):
                            main()
                    else:
                        main()
                output = (path / "output").read_text()
                expected = f"pr=42\nhead={head}\nbase={base}\n" if variant in ("current", "corrected", "first") else ""
                self.assertEqual(output, expected + ("mode=recheck\n" if variant in ("corrected", "first") else ""))
                if variant == "stale-head":
                    api.status.assert_not_called()
                else:
                    self.assertEqual(api.status.call_args.args[2], {"current": "success", "corrected": "pending",
                                                                    "first": "pending", "unrelated": "pending", "revoked": "failure"}[variant])

    def test_only_real_contribution_signals_and_verdict_events_notify(self):
        run = {"name": "Signal de contribution", "path": ".github/workflows/pr-signal.yml",
               "repository": {"id": 9}, "event": "pull_request"}
        event = {"repository": {"id": 9}, "workflow_run": run}
        self.assertTrue(direct_review_event("issue_comment", {}))
        self.assertTrue(direct_review_event("workflow_run", event))
        for event_name in ("workflow_dispatch", "issues", "push"):
            self.assertFalse(direct_review_event(event_name, event))
        for change in ({"repository": {"id": 8}}, {"path": ".github/workflows/admin-checks.yml"},
                       {"event": "pull_request_target"}, {"name": "other"}):
            self.assertFalse(direct_review_event("workflow_run", dict(event, workflow_run=dict(run, **change))))

    def test_verdict_requires_reviewer_and_both_shas(self):
        head, base = "1" * 40, "2" * 40
        def comment(who, decision="accepter", h=head, b=base):
            return {"user": {"login": who}, "body": f"/orchestrateur {decision} {h} {b}\n" +
                    "Après comparaison des articles, le cas limite donne la même issue."}
        entries = [comment("outsider"), comment("Owner", h="0" * 40), comment("owner", b="3" * 40)]
        self.assertIsNone(verdict(entries, "owner", head, base))
        entries.append(comment("OWNER"))
        self.assertEqual("accepter", verdict(entries, "owner", head, base))
        entries.append(comment("owner", "corriger"))
        self.assertEqual("corriger", verdict(entries, "owner", head, base))

    def test_trusted_gate_integrates_tree_lease_structure_and_semantics(self):
        head, base, blob = "a" * 40, "b" * 40, "c" * 40
        pr = {"number": 42, "head": {"sha": head}, "base": {"sha": base},
              "body": "Closes #12", "user": {"login": "auteur"}, "changed_files": 1,
              "created_at": "2020-01-02T00:00:00Z"}
        path = "contributions/simplify/lot.json"
        item = {"owner": "auteur", "mission": "simplify", "unit": "lot", "basis": "initial",
                "status": "review", "pr": 42, "assigned_at": "2020-01-01T00:00:00Z",
                "expires_at": "2020-01-03T00:00:00Z"}
        ledger = json.dumps({"assignments": {"12": item}}).encode()
        routes = {"pulls/42/files?per_page=2": [{"filename": path, "sha": blob, "status": "added"}],
                  f"git/commits/{head}": {"tree": {"sha": "t0"}},
                  "contents/queue/assignments.json?ref=agent-ledger": {
                      "encoding": "base64", "content": base64.b64encode(ledger).decode()},
                  "issues/12": {"state": "open"},
                  f"compare/{base}...{head}?per_page=1": {"merge_base_commit": {"sha": base}},
                  "issues/42/comments?per_page=100&page=1": []}
        for i, part in enumerate(path.split("/")):
            entry = {"path": part, "type": "tree", "sha": f"t{i + 1}"}
            if i == 2:
                entry.update(type="blob", mode="100644", size=100, sha=blob)
            routes[f"git/trees/t{i}"] = {"truncated": False, "tree": [entry]}
        class API:
            request = staticmethod(routes.__getitem__)
            def blob(_, sha):
                self.assertEqual(sha, blob)
                return json.dumps(self.draft)
        with TemporaryDirectory() as directory, patch("orchestrator_gate.subprocess.check_output", return_value=base):
            root = Path(directory)
            (root / "corpus/articles").mkdir(parents=True)
            (root / "corpus/units.json").write_text(json.dumps([{"id": "lot", "article_ids": ["A", "B"]}]))
            (root / "corpus/articles/lot.json").write_text(json.dumps(self.articles))
            self.assertEqual("pending", evaluate(API(), root, pr, "owner")[0])
            routes["issues/42/comments?per_page=100&page=1"].append(
                {"user": {"login": "owner"}, "body": f"/orchestrateur accepter {head} {base}\n"
                 "Les conséquences concordent pour les deux articles, y compris le cas limite."})
            self.assertEqual("success", evaluate(API(), root, pr, "owner")[0])
            routes[f"compare/{base}...{head}?per_page=1"]["merge_base_commit"]["sha"] = "d" * 40
            self.assertEqual("success", evaluate(API(), root, pr, "owner", for_merge=False)[0])
            with self.assertRaisesRegex(StaleBranch, "Actualiser la branche"):
                evaluate(API(), root, pr, "owner")
            comments = routes["issues/42/comments?per_page=100&page=1"]
            comments.append({"user": {"login": "github-actions[bot]"},
                             "body": f"Actualisation demandée.\n<!-- actualisation-fork:{head} -->"})
            with self.assertRaisesRegex(StaleBranch, "Actualiser la branche"):
                evaluate(API(), root, pr, "owner")
            self.assertEqual("success", evaluate(API(), root, pr, "owner", for_merge=False)[0])
            routes[f"compare/{base}...{head}?per_page=1"]["merge_base_commit"]["sha"] = base
            self.assertEqual("success", evaluate(API(), root, pr, "owner")[0])
            routes[f"compare/{base}...{head}?per_page=1"]["merge_base_commit"]["sha"] = "d" * 40
            comments.pop()
            comments.append({"user": {"login": "owner"},
                             "body": f"/orchestrateur corriger {head} {base}\nCorriger le fait qui conditionne le délai applicable dans ce cas."})
            self.assertEqual("failure", evaluate(API(), root, pr, "owner")[0])
            comments.pop()
            routes["git/trees/t2"]["tree"][0]["mode"] = "120000"
            with self.assertRaises(Invalid):
                evaluate(API(), root, pr, "owner")

    def test_signal_resolves_forks_without_artifacts_and_rejects_stale_revisions(self):
        run = {"name": "Signal de contribution", "event": "pull_request", "head_sha": "a" * 40,
               "head_branch": "lot/sensible", "head_repository": {"id": 2, "owner": {"login": "auteur"}},
               "pull_requests": []}
        event = {"workflow_run": run, "repository": {"id": 1, "default_branch": "main"}}
        pr = {"number": 23, "state": "open", "head": {"sha": "a" * 40, "ref": "lot/sensible", "repo": {"id": 2}},
              "base": {"sha": "b" * 40, "ref": "main", "repo": {"id": 1}}, "body": "Closes #1"}
        requests = []
        class API:
            def request(_, path):
                requests.append(path)
                return pr if path == "pulls/23" else [pr]
        self.assertEqual(signal_pr(API(), event), 23)
        self.assertIn('head=auteur%3Alot%2Fsensible', requests[-1])
        run["pull_requests"] = [{"number": 23}]
        self.assertEqual(signal_pr(API(), event), 23)
        self.assertEqual(requests[-1], "pulls/23")
        run["head_sha"] = "c" * 40
        self.assertIsNone(signal_pr(API(), event))
        pr["merge_commit_sha"] = "c" * 40
        self.assertEqual(signal_pr(API(), event), 23)
        pr["head"]["repo"]["id"] = 3
        self.assertIsNone(signal_pr(API(), event))
        pr["head"]["repo"]["id"] = 2
        pr["state"] = "closed"
        self.assertIsNone(signal_pr(API(), event))

    def test_comment_creation_only_runs_a_gate_for_commands_but_edits_and_deletions_invalidate(self):
        pair = "a" * 40 + " " + "b" * 40
        event = {"issue": {"number": 23, "pull_request": {"url": "pr"}}, "action": "created",
                 "comment": {"user": {"login": "owner"}, "body": "@codex review"}}
        self.assertIsNone(resolve_pr(None, "issue_comment", event, "owner"))
        for action in ("edited", "deleted"):
            self.assertEqual(23, resolve_pr(None, "issue_comment", dict(event, action=action), "owner"))
        for first in ("/orchestrateur accepter", "/orchestrateur corriger", "/maintenance retirer"):
            event["comment"]["body"] = f"{first} {pair}\nMotifs de la décision."
            self.assertEqual(23, resolve_pr(None, "issue_comment", event, "owner"))

    def test_owner_comment_and_manual_event_resolve_independently_of_signal(self):
        event = {"issue": {"number": 23, "pull_request": {"url": "PR"}}, "comment": {"user": {"login": "Owner"}}}
        self.assertEqual(23, resolve_pr(None, "issue_comment", event, "owner"))
        self.assertIsNone(resolve_pr(None, "issue_comment", event, "other"))
        self.assertEqual(23, resolve_pr(None, "workflow_dispatch", {"inputs": {"pr": "23"}}, "owner"))
        with self.assertRaises(Invalid):
            resolve_pr(None, "workflow_dispatch", {"inputs": {"pr": "23\nnumber=24"}}, "owner")

    def test_body_and_base_changes_invalidate_a_gate_snapshot(self):
        pr = {"number": 1, "head": {"sha": "a" * 40}, "base": {"ref": "main", "sha": "b" * 40},
              "state": "open", "body": "Closes #8"}
        for changes in ({"body": "Closes #9"}, {"base": {"ref": "main", "sha": "c" * 40}},
                        {"state": "closed"}, {"base": {"ref": "other", "sha": "b" * 40}}):
            self.assertNotEqual(revision(pr), revision(dict(pr, **changes)))

    def test_lease_checks_owner_pr_scope_and_expiry(self):
        pr = {"number": 50, "body": "Closes #12", "user": {"login": "Alice"},
              "created_at": "2026-12-03T15:00:00Z"}
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        lease = {"owner": "alice", "mission": "simplify", "unit": "lot",
                 "status": "active", "pr": None, "assigned_at": "2026-12-03T00:00:00Z",
                 "expires_at": "2026-12-05T00:00:00Z"}
        def check(item):
            return check_assignment({"assignments": {"12": item}}, pr, self.draft, now)
        self.assertEqual("12", check(lease))
        for bad in (dict(owner="bob"), dict(unit="other"), dict(mission="red-team"), dict(status="released"),
                    dict(status="review", pr=51), dict(expires_at="2026-12-02T00:00:00Z")):
            with self.subTest(change=bad), self.assertRaises(Invalid):
                check(dict(lease, **bad))
        self.assertEqual("12", check(dict(lease, status="review", pr=50)))


if __name__ == "__main__":
    unittest.main()


class DelegatedReviewerTests(unittest.TestCase):
    def test_delegated_reviewer_counts_with_same_rules(self):
        sys.path.insert(0, "scripts")
        from orchestrator_gate import is_reviewer, verdict
        head, base = "a" * 40, "b" * 40
        self.assertTrue(is_reviewer("nanocorp-app[bot]", "AlexMasmej"))
        self.assertTrue(is_reviewer("nanocorp-app", "AlexMasmej"))
        self.assertTrue(is_reviewer("alexmasmej", "AlexMasmej"))
        self.assertFalse(is_reviewer("nanocorp-app[bot]-x", "AlexMasmej"))
        self.assertFalse(is_reviewer("someone", "AlexMasmej"))
        self.assertFalse(is_reviewer("", "AlexMasmej"))
        reasons = "Motifs détaillés de la revue, cas indépendant rejoué et issues concordantes."
        ok = {"user": {"login": "nanocorp-app[bot]"}, "body": f"/orchestrateur accepter {head} {base}\n{reasons}"}
        short = {"user": {"login": "nanocorp-app[bot]"}, "body": f"/orchestrateur accepter {head} {base}\ntrop court"}
        other = {"user": {"login": "intrus"}, "body": f"/orchestrateur accepter {head} {base}\n{reasons}"}
        self.assertEqual(verdict([ok], "AlexMasmej", head, base), "accepter")
        # Same minimum-reason rule as the owner: a thin verdict is downgraded.
        self.assertEqual(verdict([short], "AlexMasmej", head, base), "corriger")
        self.assertIsNone(verdict([other], "AlexMasmej", head, base))
