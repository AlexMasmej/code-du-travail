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
from review_sweep import BOT, MARKER, NATIVE_REQUEST, pull_requests, review_state, stale_gate, sweep
from orchestrator_gate import WEBSITE_STATUS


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
        self.assertTrue(evaluate([comment(BOT, mark, 30)])[2])
        self.assertFalse(evaluate([comment(BOT, mark, 500), comment(BOT, mark, 400)])[2])
        self.assertTrue(evaluate([comment(BOT, mark, 2000), comment(BOT, mark, 1440)])[2])
        self.assertTrue(evaluate([comment(BOT, mark)], base="3"*40)[2])
        decision = f"/orchestrateur corriger {HEAD} {BASE}\nLe texte omet la condition applicable aux demandes encore pendantes."
        self.assertTrue(evaluate([comment("untrusted", decision)])[2])
        self.assertFalse(evaluate([comment("OWNER", decision)])[2])
        self.assertEqual(evaluate([comment("OWNER", decision)])[0], "corriger")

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
