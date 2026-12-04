"""Regression tests for legal-evidence intake and exact-revision review."""
import base64
import json
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from orchestrator_gate import check_assignment, evaluate, verdict
from validate_contribution import Invalid, load_json, red_team, simplify


class ReviewTests(unittest.TestCase):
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
            routes["git/trees/t2"]["tree"][0]["mode"] = "120000"
            with self.assertRaises(Invalid):
                evaluate(API(), root, pr, "owner")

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
