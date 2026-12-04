"""Regression tests for legal-evidence intake and exact-revision review."""
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from orchestrator_gate import check_assignment, verdict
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
