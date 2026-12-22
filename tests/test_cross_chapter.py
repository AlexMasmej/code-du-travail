import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cross_chapter as cross


RULE = ("L'employeur informe le salarié de sa décision dans les dix jours de la réception "
        "de la demande, par écrit, en précisant les motifs du refus et les voies de recours.")
NOTE = "Les présentes dispositions entrent en vigueur le 1er janvier 2025 et concernent les demandes déposées à compter de cette date."


class CrossChapterTest(unittest.TestCase):
    def setUp(self):
        self.src, self.records = {}, {}
        for ref, number in (("a", "L1111-1"), ("b", "L1112-1")):
            self.src[ref] = [dict(id=ref, number=number, status="VIGUEUR", valid_from="2025-01-01",
                                  valid_to_exclusive="2999-01-01", path=["Livre I", "Chapitre " + ref],
                                  text=RULE, note=NOTE, note_html=f"<p>{NOTE}</p>")]
            self.records[ref] = dict(unit=ref, sections=[dict(article_ids=[ref], text=RULE)])

    def leads(self):
        return cross.inventory(self.src, self.records, set())

    def test_roundtrip_and_isolation(self):
        initial = copy.deepcopy((self.src, self.records))
        families = self.leads()
        self.assertEqual(["block", "note"], sorted(f["kind"] for f in families))
        source, drafts = cross.simulate(self.src, self.records, families)
        self.assertEqual((self.src, self.records), initial)
        self.assertEqual(source["a"][0]["note_html"], f"<p>{NOTE}</p>")
        self.assertNotIn("note_html", source["b"][0])
        self.assertIn("L1111-1", source["b"][0]["note"])
        self.assertIn("L1111-1", drafts["b"]["sections"][0]["text"])
        self.assertEqual(families, self.leads())

    def test_source_disagrees_or_draft_changes_deadline(self):
        self.src["b"][0]["text"] = RULE.replace("dix jours", "onze jours")
        self.assertEqual(["note"], [f["kind"] for f in self.leads()])
        self.src["b"][0]["text"] = RULE
        self.records["b"]["sections"][0]["text"] = RULE.replace("dix jours", "onze jours")
        self.assertEqual(["note"], [f["kind"] for f in self.leads()])

    def test_separate_ranks_chapters_and_exclusions(self):
        self.assertFalse(cross.inventory(self.src, self.records, {"b"}))
        for field, value in (("requires_facsimile", True), ("path", ["Livre I", "Chapitre a"]),
                             ("number", "R1112-1"), ("status", "ABROGE_DIFF"), ("number", "L1111-1")):
            with self.subTest(field=field):
                article = self.src["b"][0].copy()
                self.src["b"][0][field] = value
                self.assertFalse(self.leads())
                self.src["b"][0] = article

    def test_note_is_text_and_html_and_not_already_incorporated(self):
        self.src["b"][0]["note_html"] = f"<strong>{NOTE}</strong>"
        self.assertEqual(["block"], [f["kind"] for f in self.leads()])
        self.src["b"][0]["note_html"] = f"<p>{NOTE}</p>"
        self.records["b"]["sections"][0]["incorporated_note_ids"] = ["b"]
        self.assertEqual(["block"], [f["kind"] for f in self.leads()])

    def test_overlapping_candidates_counted_once_and_exceptions_local(self):
        for ref in self.records:
            text = RULE + "\n" + RULE + "\n" + ("Sauf urgence." if ref == "a" else "Sauf accord.")
            self.records[ref]["sections"][0]["text"] = text
            self.src[ref][0]["text"] = text
        self.src["a"][0]["text"] += " Voir L. 1112-1."
        families = self.leads()
        blocks = [f for f in families if f["kind"] == "block"]
        self.assertEqual(1, len(blocks))
        self.assertEqual(["a"], blocks[0]["members"][1]["incoming_article_ids"])
        self.assertEqual((1, 2), tuple(blocks[0]["members"][0][k] for k in ("first_line", "last_line")))
        _, trial = cross.simulate(self.src, self.records, families)
        self.assertTrue(trial["a"]["sections"][0]["text"].endswith("Sauf urgence."))
        self.assertTrue(trial["b"]["sections"][0]["text"].endswith("Sauf accord."))

    def test_refuse_mutation_and_wrong_pointer(self):
        families = self.leads()
        families[0]["pointer"] += "X"
        with self.assertRaises(ValueError):
            cross.simulate(self.src, self.records, families)
        families = self.leads()
        self.src["a"][0]["note"] += "X"
        with self.assertRaises(ValueError):
            cross.simulate(self.src, self.records, families)

    def test_refuse_new_alert_or_edited_anchor_and_table(self):
        families = self.leads()
        with self.assertRaises(ValueError):
            cross.simulate(self.src, self.records, families, flagged={"b"})
        with self.assertRaises(ValueError):
            cross.simulate(self.src, self.records, families + families)
        families[0]["anchor_text"] += "X"
        with self.assertRaises(ValueError):
            cross.simulate(self.src, self.records, families)
        self.src["a"][0]["note_html"] = "<table></table>"
        self.assertFalse(self.leads())

    def test_clickable_note_rendering_and_scope(self):
        from io import BytesIO
        import preview_notes

        families = self.leads()
        notes = [f for f in families if f["kind"] == "note"]
        source, drafts = cross.simulate(self.src, self.records, notes)
        out = BytesIO()
        pages, _, count, links = preview_notes.reading_copy(
            out, source, drafts, notes, "a" * 40, "2026-12-03", True)
        self.assertEqual((1, 1, 1), (pages, count, links))
        self.assertIn(b"/Subtype /Link", out.getvalue())
        self.assertEqual(drafts, self.records)
        with self.assertRaises(ValueError):
            preview_notes.reading_copy(BytesIO(), source, drafts, families,
                                       "a" * 40, "2026-12-03", True)

    def test_no_broken_pointer_is_printed(self):
        from io import BytesIO
        import preview_notes

        notes = [f for f in self.leads() if f["kind"] == "note"]
        source, drafts = cross.simulate(self.src, self.records, notes)
        source["b"][0]["note"] = "Autre destination."
        with self.assertRaises(ValueError):
            preview_notes.reading_copy(BytesIO(), source, drafts, notes,
                                       "a" * 40, "2026-12-03", True)
