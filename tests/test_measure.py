import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit
import measure
from lxml import html
from reportlab.platypus import LongTable


class MeasuringTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.articles = [{"id": str(i), "number": f"L{i}", "path": ["Titre I"],
                          "text": "Une règle précise.", "note": "Disposition transitoire."}
                         for i in (1, 2)]
        self.write("corpus/manifest.json", {"article_count": 2, "unit_count": 1, "as_of": "2026-12-03",
                                            "full_scope_verified": True, "source_sha256": "fixture"})
        self.write("corpus/units.json", [{"id": "lot", "article_ids": ["1", "2"]}])
        self.write("corpus/articles/lot.json", self.articles)

    def write(self, relative, data):
        dest = self.root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(data))

    def test_unwritten_articles_and_determinism(self):
        destination = self.root / "out"
        first = measure.build(self.root, destination)
        first_pdf = (destination / "manuscrit.pdf").read_bytes()
        repeat = measure.build(self.root, destination)
        self.assertEqual(first_pdf, (destination / "manuscrit.pdf").read_bytes())
        self.assertEqual(first, repeat)
        self.assertEqual((first["covered_articles"], first["manuscript_pages"]), (0, 1))
        self.assertFalse(first["goal_met"])
        self.assertEqual(first["baseline_pages"], first["manuscript_pages"])
        self.assertIsNone(first["rejected_findings"])

    def test_required_coverage_and_unverified_scope(self):
        record = {"mission": "simplify", "unit": "lot", "sections": [
            {"article_ids": ["1"], "text": "Règle."}]}
        self.write("contributions/simplify/lot.json", record)
        with self.assertRaises(ValueError):
            measure.build(self.root, self.root / "out")
        record["sections"][0]["article_ids"].append("2")
        self.write("contributions/simplify/lot.json", record)
        self.assertTrue(measure.build(self.root, self.root / "out")["goal_met"])
        manifest = measure.read_json(self.root / "corpus/manifest.json")
        self.write("corpus/manifest.json", dict(manifest, full_scope_verified=False))
        self.assertFalse(measure.build(self.root, self.root / "out")["goal_met"])

    def test_publication_provenance_does_not_change_manuscript(self):
        destination = self.root / "out"
        plain = measure.build(self.root, destination)
        pdf = (destination / "manuscrit.pdf").read_bytes()
        stamped = measure.build(self.root, destination, source_commit="a" * 40,
                                generated_at="2026-12-05T20:11:10Z")
        self.assertEqual(pdf, (destination / "manuscrit.pdf").read_bytes())
        self.assertEqual(stamped.pop("source_commit"), "a" * 40)
        self.assertEqual(stamped.pop("generated_at"), "2026-12-05T20:11:10Z")
        self.assertEqual(stamped, plain)
        with self.assertRaisesRegex(ValueError, "Révision"):
            measure.build(self.root, destination, source_commit="main")

    def test_page_goal_includes_one_thousand_pages(self):
        self.write("contributions/simplify/lot.json", {
            "mission": "simplify", "unit": "lot",
            "sections": [{"article_ids": ["1", "2"], "text": "Règle."}],
        })
        for pages, expected in [(0, False), (1_000, True), (1_001, False)]:
            with self.subTest(pages=pages):
                def render(path, *args):
                    path.touch()
                    return pages, 100

                with patch.object(measure, "render_pdf", side_effect=render):
                    metrics = measure.build(self.root, self.root / "out")
                self.assertEqual(metrics["page_goal"], 1_000)
                self.assertEqual(metrics["goal_met"], expected)

    def test_lines_and_verified_corrections(self):
        self.articles[0]["text"] = "Une phrase longue. " * 100
        self.write("corpus/articles/lot.json", self.articles)
        initial = measure.build(self.root, self.root / "out")
        self.assertEqual(initial["lines_saved"], 0)
        finding = {"target": "draft", "disposition": "constat"}
        self.write("contributions/red-team/lot.json", {"unit": "lot", "mission": "red-team", "findings": [finding, finding]})
        self.write("contributions/simplify/lot.json", {"unit": "lot", "mission": "simplify", "addresses": [2],
                   "sections": [{"article_ids": ["1", "2"], "text": "Une phrase courte."}]})
        edited = measure.build(self.root, self.root / "out")
        self.assertEqual(edited["fixed_findings"], 1)
        self.assertGreater(edited["lines_saved"], 0)
        self.assertEqual(edited["lines_saved"], initial["source_lines"] - edited["manuscript_lines"])

    def test_embedded_tables_and_merged_cells(self):
        dom = html.fromstring("<div><center><table><tr><td>A</td><td>B</td></tr></table></center></div>")
        self.assertIsInstance(list(measure.html_flow(dom))[0], LongTable)
        dom = html.fromstring("<table><tr><td rowspan='2'>Montant</td><td>10</td></tr>"
                              "<tr><td>20</td></tr></table>")
        rows = [p.getPlainText() for p in measure.table_flow(dom)]
        self.assertIn("C1, L1–2 · Montant", rows[0])
        self.assertIn("C2 · 20", rows[1])

    def test_jo_links_are_scoped_to_the_checked_article_versions(self):
        manifest = measure.read_json(measure.ROOT / "corpus/manifest.json")
        self.assertEqual(set(manifest["external_facsimile_articles"]), set(measure.JO_REFERENCES))
        self.assertEqual(len(measure.JO_REFERENCES), 4)
        for key, anchor in measure.JO_REFERENCES.items():
            article = {"id": key, "requires_facsimile": True}
            link, = measure.notes_flow(article, False)
            self.assertIn("https://www.codedutravail.tech/v1/#" + anchor, link.text)
            self.assertEqual(list(measure.notes_flow({"id": key}, False)), [])
        note, = measure.notes_flow({"id": "unknown", "requires_facsimile": True}, False)
        self.assertIn("Vérifier le fac-similé", note.getPlainText())

    def test_empty_note_markup_and_reviewed_incorporation(self):
        self.assertEqual(list(measure.notes_flow(
            {"number": "L1", "note": "", "note_html": "<p><br/></p>"}, False)), [])
        self.assertEqual(list(measure.html_flow(html.fromstring("<p><br/></p>"))), [])
        self.articles[0]["requires_facsimile"] = True
        self.articles[0]["note"] = "Note de A."
        self.articles[1]["note"] = "Note de B."
        self.write("corpus/articles/lot.json", self.articles)
        record = {"mission": "simplify", "unit": "lot", "sections": [{
            "article_ids": ["1", "2"], "text": "Effets A incorporés.", "incorporated_note_ids": ["1"]}]}
        self.write("contributions/simplify/lot.json", record)
        flow = [p.getPlainText() for p in measure.manuscript_flow({"lot": self.articles}, {"lot": record})]
        self.assertIn("Note de B.", flow)
        self.assertNotIn("Note de A.", flow)
        self.assertTrue(any("fac-similé" in line for line in flow))
        dest = self.root / "aveugle-notes"
        audit.draw(self.root, dest, "graine", 2)
        for packet in measure.read_json(dest / "dossiers.json")["cases"]:
            versions = [packet[s] for s in ("A", "B")]
            self.assertTrue(all("Note de B." in version for version in versions))
            self.assertEqual(sum("Note de A." in version for version in versions), 1)
        record["sections"][0]["incorporated_note_ids"] = ["3"]
        with self.assertRaises(ValueError):
            measure.groups(self.articles, record)

    def test_renvois_require_both_pinned_inputs(self):
        for name in audit.RENVOIS_SHA256:
            self.write(name, [])
            with self.assertRaisesRegex(ValueError, "Empreinte"):
                audit.read_alerts(self.root)
        with patch.dict(audit.RENVOIS_SHA256, {"renvois.json": audit.hashlib.sha256(b"[]").hexdigest()}):
            with self.assertRaisesRegex(ValueError, "renvois-v2.json"):
                audit.read_alerts(self.root)

    def test_renvois_keep_note_and_regrouping_distinct_from_number_hits(self):
        self.articles[0].update(text="L. 12-3-1 et L. 12-30", note="L. 12‑3")
        self.write("corpus/articles/lot.json", self.articles)
        current = dict(mission="simplify", unit="lot", sections=[
            dict(article_ids=["1", "2"], text="L.\u00a012-3, L12-3 et L. 12 - 3 - 1.", incorporated_note_ids=["1"])])
        self.write("contributions/simplify/lot.json", current)
        alert = dict(id=1, lien_article="/1", article_qui_cite="L1", texte_cite="Code du travail",
                     article_cite="L12-3", subdivision="2°", statut="subdivision absente")
        proposal = dict(current, sections=[dict(article_ids=["1"], text="Texte."),
                                           dict(article_ids=["2"], text="L12-3")])
        alerts = [alert, dict(alert, id=2, article_cite="25 bis", texte_cite="Loi")]
        row, bare = audit.renvois(self.root, alerts, "lot", proposal)["signalements"]
        self.assertEqual((row["occurrences_source"], row["occurrences_note"]), (0, 1))
        self.assertEqual(row["integree"], dict(ids=["1", "2"], note_incorporee=True, occurrences=2))
        self.assertEqual(row["proposition"], dict(ids=["1"], note_incorporee=False, occurrences=0))
        self.assertEqual(row["subdivision"], "2°")
        self.assertTrue(row["section_modifiee"])
        self.assertEqual(row["variation_occurrences"], -2)
        self.assertIsNone(bare["variation_occurrences"])
        self.assertIsNone(bare["proposition"]["occurrences"])
        for bad in (dict(alert, source_id="2"), dict(alert, article_qui_cite="L2"), dict(alert, lien_article="/3")):
            with self.assertRaisesRegex(ValueError, "citante"):
                audit.renvois(self.root, [bad])
        with self.assertRaisesRegex(ValueError, "inconnu"):
            audit.renvois(self.root, alerts, "autre")
        with self.assertRaisesRegex(ValueError, "proposition"):
            audit.renvois(self.root, alerts, "lot", dict(proposal, unit="autre"))
        with self.assertRaisesRegex(ValueError, "Couverture"):
            audit.renvois(self.root, alerts, "lot", dict(proposal, sections=proposal["sections"][:1]))

    def test_renvois_rank_repetitions_only_with_unambiguous_internal_anchors(self):
        anchor = '<a href="?cidTexte=LEGITEXT000006072050&amp;idArticle=3">L. 12-3</a>'
        owners = {r: ("lot", dict(id=r, text_html=anchor, number="L" + r)) for r in ("1", "2", "3")}
        owners["3"][1]["number"] = "L12-3"
        sentence = "Le délai court dès la notification prévue à l’article L. 12-3."
        current = {"lot": {r: dict(ids=[r], text=sentence) for r in ("1", "2")}}
        lead, = audit.repeated_passages(current, owners, set())
        self.assertEqual(lead["passage"], sentence)
        self.assertEqual(lead["cibles"], ["L12-3"])
        self.assertEqual(lead["mots_repetes"], audit.words(sentence))
        for ref in owners:
            self.assertFalse(audit.repeated_passages(current, owners, {ref}))
        for invalid in (anchor * 2, anchor.replace("000006072050", "000006072051"),
                        anchor.replace("idArticle=3", "idArticle=4")):
            owners["1"][1]["text_html"] = invalid
            self.assertFalse(audit.repeated_passages(current, owners, set()))
        owners["1"][1]["text_html"] = anchor
        current["lot"]["2"]["text"] = sentence.replace("dès", "avant")
        self.assertFalse(audit.repeated_passages(current, owners, set()))

    def test_paired_scores_and_blinding(self):
        dest = self.root / "audit"
        audit.draw(self.root, dest, "graine", 2)
        docs = measure.read_json(dest / "dossiers.json")
        self.assertTrue(all(p["A"] == p["B"] for p in docs["cases"]))
        keys = measure.read_json(dest / "cle-privee.json")
        ratings = measure.read_json(dest / "jugements.json")
        with self.assertRaises(ValueError):
            audit.score(keys, ratings)
        for key, r in zip(keys, ratings):
            r.update(A=False, B=False, motif_A="Décision A", motif_B="Décision B")
            r[key["source"]] = True
        ratings[0]["A"] = "inevaluable"
        result = audit.score(keys, ratings)
        self.assertEqual(result["evaluated"], 1)
        self.assertEqual(result["paired"]["source_only"], 1)
        self.assertEqual(result["relative_reduction"], 1)
        self.assertIsNone(result["paired_bootstrap_95_percentage_points"])
        with self.assertRaises(ValueError):
            audit.score(keys, ratings[:1])
        ratings[1]["B"] = "inevaluable"
        result = audit.score(keys, ratings)
        self.assertEqual(result["evaluated"], 0)
        self.assertEqual(len(result["excluded"]), 2)
        self.assertIsNone(result["reduction_percentage_points"])


if __name__ == "__main__":
    unittest.main()
