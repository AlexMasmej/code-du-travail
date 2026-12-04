"""Regression tests for periodic, revision-bound reviewer recovery."""
import io
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from review_sweep import (BOT, MARKER, NATIVE_REQUEST, DOSSIER_MARKER, dossier_digest,
                          pull_requests, review_state, notification_due, same_review_inputs,
                          stale_gate, start_missing_admin_tests, sweep)
from orchestrator_gate import (ADMIN_APPROVED, ADMIN_CLASSIFICATION, ADMIN_FAILED, ADMIN_WAITING_APPROVAL, ADMIN_WAITING_REBASE,
                               ADMIN_WAITING_TESTS, WEBSITE_STATUS)


HEAD, BASE = "1" * 40, "2" * 40
NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


def item(number=1, state="PENDING", age=15):
    return {"number": number, "isDraft": False, "headRefOid": HEAD, "baseRefOid": BASE,
            "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
            "commits": {"nodes": [{"commit": {"oid": HEAD, "status": {"context": {
                "targetUrl": f"https://github.com/o/r/actions/runs/1#base-{BASE}",
                "state": state, "updatedAt": (NOW - timedelta(minutes=age)).isoformat(),
                "description": "Dossier conforme. Revue attendue.",
                "creator": {"login": "github-actions", "__typename": "Bot"}}}}}]}}


def comment(login, body, minutes=0):
    stamp = (NOW - timedelta(minutes=minutes)).isoformat()
    return {"user": {"login": login}, "body": body, "created_at": stamp, "updated_at": stamp}


class ReviewSweepTests(unittest.TestCase):
    def test_no_repeated_comments_for_same_revision_or_completed_decision(self):
        old_mark = MARKER.format(head=HEAD, base=BASE)
        mark = NATIVE_REQUEST + "\n\nConsigne.\n\n" + old_mark
        evaluate = lambda history, base=BASE: review_state(history, "owner", HEAD, base, NOW)
        self.assertTrue(evaluate([comment(BOT, old_mark)])[2])
        self.assertTrue(evaluate([comment("other", mark)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 29)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 30)])[2])
        self.assertTrue(evaluate([comment(BOT, mark, 1440)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 500), comment(BOT, mark, 400)])[2])
        self.assertTrue(evaluate([comment(BOT, mark, 2000), comment(BOT, mark, 1440)])[2])
        self.assertTrue(evaluate([comment(BOT, mark)], base="3"*40)[2])
        decision = f"/orchestrateur corriger {HEAD} {BASE}\nLe texte omet la condition applicable aux demandes encore pendantes."
        self.assertTrue(evaluate([comment("untrusted", decision)])[2])
        self.assertFalse(evaluate([comment("OWNER", decision)])[2])
        self.assertEqual(evaluate([comment("OWNER", decision)])[0], "corriger")


    def test_unrelated_base_advance_does_not_renotify_but_never_reuses_a_pass(self):
        old = "3" * 40
        pr = {"number": 107, "body": "Closes #100"}
        digest = DOSSIER_MARKER.format(digest=dossier_digest(pr))
        mark = NATIVE_REQUEST + "\n\n" + digest + "\n" + MARKER.format(head=HEAD, base=old)
        history = [comment(BOT, mark, 1500), comment("owner",
            f"/orchestrateur corriger {HEAD} {old}\nLa condition de reprise est omise et doit être rétablie.", 1400)]
        api = Mock()
        api.request.return_value = {"status": "ahead", "behind_by": 0,
            "merge_base_commit": {"sha": old},
            "files": [{"filename": "dist/index.html", "status": "modified"}]}
        self.assertFalse(notification_due(api, pr, history, "owner", HEAD, BASE, NOW))
        state = review_state(history, "owner", HEAD, BASE, NOW,
                             dossier=dossier_digest(pr), same_base=lambda _: True)
        self.assertIsNone(state[0])  # No stale decision is passed to the gate.
        self.assertTrue(stale_gate(item(state="SUCCESS"), BASE, state[0], state[1], NOW))
        history[-1] = comment("owner", f"/orchestrateur accepter {HEAD} {old}\n"
                              "Le texte conserve les conditions et les effets du cas vérifié.", 1400)
        self.assertTrue(notification_due(api, pr, history, "owner", HEAD, BASE, NOW))
        self.assertIsNone(review_state(history, "owner", HEAD, BASE, NOW,
                            dossier=dossier_digest(pr), same_base=lambda _: True)[0])
        self.assertTrue(notification_due(api, dict(pr, body="Closes #101"), history,
                                        "owner", HEAD, BASE, NOW))

    def test_material_change_or_untrusted_marker_requests_new_review(self):
        old = "4" * 40
        pr = {"number": 108, "body": "Closes #102"}
        mark = NATIVE_REQUEST + "\n\n" + DOSSIER_MARKER.format(digest=dossier_digest(pr)) + "\n" + MARKER.format(head=HEAD, base=old)
        def make_api(path):
            api = Mock()
            api.request.return_value = {"status": "ahead", "behind_by": 0,
                "merge_base_commit": {"sha": old},
                "files": [{"filename": path, "status": "modified"}]}
            return api
        self.assertFalse(notification_due(make_api("dist/style.css"), pr, [comment(BOT, mark)],
                                          "owner", HEAD, BASE, NOW))
        for path in ("corpus/units.json", "docs/review.md", "scripts/validate_contribution.py"):
            self.assertTrue(notification_due(make_api(path), pr, [comment(BOT, mark)],
                                             "owner", HEAD, BASE, NOW))
        self.assertTrue(notification_due(make_api("dist/style.css"), pr, [comment("other", mark)],
                                         "owner", HEAD, BASE, NOW))
        self.assertTrue(notification_due(make_api("dist/style.css"), pr, [comment(BOT, mark)],
                                         "owner", "5"*40, BASE, NOW))
        self.assertTrue(notification_due(make_api("dist/style.css"), dict(pr, body="new"),
                                         [comment(BOT, mark)], "owner", HEAD, BASE, NOW))

    @patch("review_sweep.candidate_file")
    def test_contribution_dependencies_are_conservative(self, candidate):
        old = "6" * 40
        def api_for(path, status="modified", previous=None):
            api = Mock()
            entry = {"filename": path, "status": status}
            if previous:
                entry["previous_filename"] = previous
            api.request.return_value = {"status": "ahead", "behind_by": 0,
                "merge_base_commit": {"sha": old}, "files": [entry]}
            return api
        candidate.return_value = ("contributions/simplify/lot-001.json", {"mission": "simplify"})
        self.assertTrue(same_review_inputs(api_for("contributions/simplify/lot-002.json"), {}, old, BASE))
        self.assertFalse(same_review_inputs(api_for("contributions/red-team/lot-001.json"), {}, old, BASE))
        self.assertFalse(same_review_inputs(api_for("contributions/simplify/lot-002.json", "renamed",
                              "contributions/simplify/lot-001.json"), {}, old, BASE))
        candidate.return_value[1]["cross_lot"] = [{"question": "test"}]
        self.assertFalse(same_review_inputs(api_for("contributions/simplify/lot-002.json"), {}, old, BASE))
        candidate.return_value = ("contributions/red-team/lot-001.json", {"findings": [{"target": "draft"}]})
        self.assertFalse(same_review_inputs(api_for("contributions/simplify/lot-002.json"), {}, old, BASE))
        candidate.return_value[1]["findings"][0]["target"] = "source"
        self.assertTrue(same_review_inputs(api_for("contributions/red-team/lot-002.json"), {}, old, BASE))
        incomplete = api_for("dist/style.css")
        incomplete.request.return_value["files"] *= 300
        self.assertFalse(same_review_inputs(incomplete, {}, old, BASE))

    def test_legacy_requests_throttle_but_do_not_prove_an_unchanged_body(self):
        old = "7" * 40
        mark = NATIVE_REQUEST + "\n\n" + MARKER.format(head=HEAD, base=old)
        history = [comment(BOT, mark, 60), comment("owner", f"/orchestrateur corriger {HEAD} {old}\n"
                   "Une condition déterminante a disparu de la proposition.", 50)]
        self.assertFalse(review_state(history, "owner", HEAD, BASE, NOW, dossier="8"*64,
                                      same_base=lambda _: True)[2])
        self.assertTrue(review_state(history, "owner", HEAD, BASE, NOW+timedelta(days=1),
                                     dossier="8"*64, same_base=lambda _: True)[2])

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
