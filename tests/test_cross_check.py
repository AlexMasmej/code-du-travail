"""Exercise the handoff from a reviewed lead through assignment and independent review."""
import json
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dispatch import packets, reconcile, unit_tasks
from orchestrator_gate import check_basis, verdict
from validate_contribution import Invalid, validate


class CrossCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.refs = ["LEGIARTI1", "LEGIARTI2"]
        self.units = [dict(id=lot, article_ids=[ref]) for lot, ref in zip(["one", "two"], self.refs)]
        self.write("corpus/units.json", self.units)
        for unit in self.units:
            self.write("corpus/articles/" + unit["id"] + ".json", [dict(id=unit["article_ids"][0], text="source")])
        self.lead = dict(article_ids=self.refs, question="Peut-on réunir les délais ?")
        self.report = dict(mission="red-team", unit="one", findings=[], cross_lot=[self.lead],
                           checks=[dict(article_ids=[self.refs[0]], facts=f, expected="issue", reasoning="motif")
                                   for f in ("avant", "après")])

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_reviewed_leads_across_lots_only_deduplicate_and_dispatch(self):
        path = "contributions/red-team/one.json"
        bad = deepcopy(self.report)
        bad["cross_lot"][0]["article_ids"] = self.refs[:1]
        with self.assertRaises(Invalid):
            validate(self.root, path, bad)
        validate(self.root, path, self.report)
        self.assertFalse(packets(self.units, self.root))
        self.write(path, self.report)
        self.write("corpus/cross-check.json", [dict(self.lead, article_ids=self.refs[::-1])])
        key, = packets(self.units, self.root)
        task = ("cross-check", key, "cross-" + key)
        tasks = unit_tasks(self.units, self.root)
        ledger = {"assignments": {}}
        # First-pass simplify lots outrank the cross-check (#10511): the first two
        # agents take lots one and two, then exactly one agent takes the packet.
        issues = [dict(number=i, title="[agent] next", user={"login": str(i)}) for i in (1, 2, 3, 4)]
        reconcile(ledger, issues, [], tasks, datetime.now(timezone.utc), "main", None, None, lambda *args: task)
        rows = ledger["assignments"]
        self.assertEqual([(rows[n]["mission"], rows[n]["basis"]) for n in ("1", "2")],
                         [("simplify", "initial")] * 2)
        holders = [n for n, row in rows.items() if row["mission"] == "cross-check"]
        self.assertEqual(len(holders), 1)
        self.write("corpus/articles/two.json", [dict(id=self.refs[1], text="nouvelle source")])
        self.assertNotIn(key, packets(self.units, self.root))
        reconcile(ledger, issues, [], unit_tasks(self.units, self.root), datetime.now(timezone.utc),
                  "main", None, None)
        self.assertEqual(rows[holders[0]]["status"], "released")

    def test_packet_completeness_accepts_refutation_and_current_reviewer_only(self):
        self.write("corpus/cross-check.json", [self.lead])
        key, = packets(self.units, self.root)
        path = f"contributions/cross-check/{key}.json"
        report = dict(mission="cross-check", unit=key, conclusion="garder-distinct", text="Deux délais.",
                      sources=[dict(article_id=r, analysis="motif") for r in self.refs],
                      cases=[dict(kind=k, article_ids=[r], facts=f, source_outcome="source", draft_outcome="projet")
                             for k,r,f in zip(["nominal","exception"], self.refs, ["A","B"])])
        with self.assertRaisesRegex(Invalid, "deux lots"):
            validate(self.root, path, report)
        report["cases"][0]["article_ids"] = self.refs
        validate(self.root, path, report)
        check_basis(dict(mission="cross-check", unit=key, basis="cross-" + key), report, self.root)
        for broken in [dict(report, sources=report["sources"][:1]), dict(report, cases=report["cases"][:1])]:
            with self.assertRaises(Invalid):
                validate(self.root, path, broken)
        head, base = "a"*40, "b"*40
        body = f"/orchestrateur accepter {head} {base}\nCas indépendant : Les deux dates se suivent à un jour près.\nIssue selon les sources : Le premier délai reste applicable à cette demande.\nIssue selon la proposition : La formulation commune efface la seconde échéance."
        def decision(text, actor="owner", tip=base):
            return verdict([dict(user=dict(login=actor), body=text)], "owner", head, tip, self.refs)
        self.assertEqual(decision(body), "corriger")
        self.assertEqual(decision(body + "\n" + ", ".join(self.refs)), "corriger")
        complete = body.replace("Le premier délai", ", ".join(self.refs) + " — Le premier délai")
        self.assertEqual(decision(complete), "accepter")
        self.assertIsNone(decision(complete, "contributor"))
        self.assertIsNone(decision(complete, tip="c"*40))
        self.write(path, report)
        self.assertFalse(any(m == "cross-check" for m, _, _ in unit_tasks(self.units, self.root)))
