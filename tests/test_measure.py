import copy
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
        return audit.inventory(self.src, self.records, set())

    def test_reading_queue_detects_context_changes_and_separates_shared_lots(self):
        def queue(previous=None):
            return audit.reading_queue(self.src, self.records, self.leads(), previous)

        first = queue()
        self.assertGreaterEqual(len(first["reading_queue"]), 2)
        self.assertTrue(all(len(w) == 1 for w in first["reading_waves"]))
        self.assertTrue(all(t["same_recorded_inputs"] and not t["can_publish"]
                            for t in queue(first)["reading_queue"]))
        self.records["a"]["cases"] = [{"facts": "Nouvelle hypothèse"}]
        self.assertFalse(any(t["same_recorded_inputs"] for t in queue(first)["reading_queue"]))
        with self.assertRaises(ValueError):
            queue({"reading_schema": 0})

    def test_reading_queue_caps_parallelism_and_tracks_external_lots(self):
        for i in range(8):
            ref = str(i)
            self.src[ref] = [dict(self.src["a"][0], id=ref, number=f"L2222-{i}")]
            self.records[ref] = dict(unit=ref, sections=[dict(article_ids=[ref], text=RULE)])
        families = [dict(kind="note", rank="L", exact=NOTE, net_words=10,
                         members=[dict(article_id=str(i), number=f"L2222-{i}",
                                       incoming_article_ids=[], outgoing=["L3333-1"])])
                    for i in range(8)]
        def queue(previous=None):
            return audit.reading_queue(self.src, self.records, families, previous)

        first = queue()
        self.assertEqual(first["reading_waves"], [[0, 1, 2], [3, 4, 5], [6, 7]])
        self.assertEqual(first["reading_queue"][0]["unresolved_numbers"], ["L3333-1"])
        families[0]["members"][0]["incoming_article_ids"] = ["1"]
        second = queue(first)
        self.assertEqual(second["reading_waves"][0], [0, 2, 3])
        self.assertFalse(second["reading_queue"][0]["same_recorded_inputs"])
        self.assertTrue(second["reading_queue"][1]["same_recorded_inputs"])
        self.records["1"]["cases"] = [{"facts": "Autre cas"}]
        self.assertFalse(queue(second)["reading_queue"][0]["same_recorded_inputs"])

    def variant_report(self, unit=None):
        with patch.object(audit, "revision", return_value="base"), \
                patch.object(audit, "load_corpus", return_value=({"as_of": "2026-12-03"}, self.src)), \
                patch.object(audit, "get_contributions", return_value=self.records), \
                patch.object(audit, "read_alerts", return_value=[]), \
                patch.object(audit, "renvois", return_value={"signalements": []}):
            return audit.variantes(Path("."), unit)

    def test_variant_filter_preserves_both_sides_and_global_selection(self):
        for ref, delay in (("a", "dix"), ("b", "onze"), ("c", "douze")):
            self.src[ref] = [dict(self.src["a"][0], id=ref, number="L1111-" + str(ord(ref)),
                                  path=["Livre I", "Chapitre " + ref])]
            self.records[ref] = dict(unit=ref, sections=[dict(article_ids=[ref], text=RULE.replace("dix", delay))])
        report = self.variant_report()
        self.assertNotIn("lot", report)
        self.assertNotIn("exact_groups", report)
        self.assertEqual(len(report["pairs"]), 1)
        pair = report["pairs"][0]
        for lot in self.src:
            local = self.variant_report(lot)
            expected = [pair] if lot in (pair["left"]["lot"], pair["right"]["lot"]) else []
            self.assertEqual(local["lot"], lot)
            self.assertEqual(local["pairs"], expected)
            self.assertEqual(local["common_words"], pair["common_words"] if expected else 0)
            group, = local["exact_groups"]
            self.assertEqual(set(group), {"kind", "members"})
            self.assertEqual(group["kind"], "note")
            self.assertEqual({m["lot"] for m in group["members"]}, set(self.src))

    def test_variant_filter_rejects_unknown_lot_and_omits_unrelated_groups(self):
        with self.assertRaisesRegex(ValueError, "Lot inconnu"):
            self.variant_report("absent")
        self.src["c"] = [dict(self.src["a"][0], id="c", number="D1111-1", path=["Chapitre C"])]
        self.records["c"] = dict(unit="c", sections=[dict(article_ids=["c"], text=RULE)])
        self.assertEqual(self.variant_report("c")["exact_groups"], [])
        self.assertEqual({g["kind"] for g in self.variant_report("a")["exact_groups"]}, {"block", "note"})

    def test_variant_signals_and_offsets(self):
        left = "Sauf urgence, le salarié peut agir dans les dix jours avant le 1er mai 2026 à partir de 50 euros selon L. 2111-3."
        right = "Hors dérogation, le salarié ne peut agir dans les huit jours avant le 2 mai 2025 à partir de 60 euros selon L. 2111-4."
        _, changes = audit.compare_passages(left, right)
        signals = {signal for change in changes for signal in change["signals"]}
        self.assertTrue({"champ", "seuil", "date_delai", "polarite", "renvoi"} <= signals)
        for change in changes:
            for label, text in (("left", left), ("right", right)):
                part = change[label]
                self.assertEqual(part["exact"], text[part["start"]:part["stop"]])
        _, refs = audit.compare_passages("Selon L. 2020-1.", "Selon L. 2020-2.")
        self.assertEqual(["renvoi"], refs[0]["signals"])

    def test_variants_keep_whole_source_and_reserve_exact_coverage(self):
        for ref, delay in (("a", "dix"), ("b", "onze")):
            self.src[ref][0]["text"] = "Source.\n" + RULE
            self.records[ref]["sections"][0]["text"] = RULE + "\n" + RULE.replace("dix", delay)
        # Exact block on line 1 is already used by the separate, reversible pilot.
        exact = self.leads()
        initial = copy.deepcopy((self.src, self.records))
        pairs = audit.variants(self.src, self.records, set(), exact)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs, audit.variants(self.src, self.records, set(), exact))
        self.assertEqual(initial, (self.src, self.records))
        pair = pairs[0]
        self.assertEqual((2, 2), (pair["left"]["first_line"], pair["right"]["last_line"]))
        self.assertEqual(pair["left"]["source"]["exact"], "Source.\n" + RULE)
        self.assertEqual(pair["right"]["source"]["note"], NOTE)
        self.assertNotIn("net_words", pair)
        self.assertNotIn("pointer", pair)
        self.assertIn("date_delai", pair["differences"][0]["signals"])

    def test_variants_exclude_exact_ranks_chapters_flags_and_incorporation(self):
        def scan(flagged=()):
            return audit.variants(self.src, self.records, flagged, [])

        self.assertEqual([], scan())
        section = self.records["b"]["sections"][0]
        section["text"] = RULE.replace("dix", "onze")
        self.assertTrue(scan())
        self.assertEqual([], scan({"b"}))
        for field, value in (("path", ["Livre I", "Chapitre a"]), ("number", "R1112-1"),
                             ("requires_facsimile", True), ("text_html", "<table></table>")):
            with patch.dict(self.src["b"][0], {field: value}):
                self.assertEqual([], scan())
        section["incorporated_note_ids"] = ["b"]
        self.assertEqual([], scan())

    def test_variants_never_reuse_paragraphs_across_pairs(self):
        for ref, delay in (("a", "dix"), ("b", "onze"), ("c", "douze")):
            self.src[ref] = [dict(self.src["a"][0], id=ref, number="L1111-" + str(ord(ref)),
                                  path=["Livre I", "Chapitre " + ref])]
            changed = RULE.replace("dix", delay)
            self.records[ref] = dict(unit=ref, sections=[dict(article_ids=[ref], text=changed + "\n" + changed)])
        pairs = audit.variants(self.src, self.records, (), [])
        self.assertEqual(1, len(pairs))
        self.assertEqual(2, pairs[0]["left"]["last_line"])
        self.assertEqual(pairs, audit.variants(dict(reversed(self.src.items())), self.records, (), []))

    def test_roundtrip_and_isolation(self):
        initial = copy.deepcopy((self.src, self.records))
        families = self.leads()
        self.assertEqual(["block", "note"], sorted(f["kind"] for f in families))
        source, drafts = audit.simulate(self.src, self.records, families)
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
        self.assertFalse(audit.inventory(self.src, self.records, {"b"}))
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
        _, trial = audit.simulate(self.src, self.records, families)
        self.assertTrue(trial["a"]["sections"][0]["text"].endswith("Sauf urgence."))
        self.assertTrue(trial["b"]["sections"][0]["text"].endswith("Sauf accord."))

    def test_refuse_mutation_and_wrong_pointer(self):
        families = self.leads()
        families[0]["pointer"] += "X"
        with self.assertRaises(ValueError):
            audit.simulate(self.src, self.records, families)
        families = self.leads()
        self.src["a"][0]["note"] += "X"
        with self.assertRaises(ValueError):
            audit.simulate(self.src, self.records, families)

    def test_refuse_new_alert_or_edited_anchor_and_table(self):
        families = self.leads()
        with self.assertRaises(ValueError):
            audit.simulate(self.src, self.records, families, flagged={"b"})
        with self.assertRaises(ValueError):
            audit.simulate(self.src, self.records, families + families)
        families[0]["anchor_text"] += "X"
        with self.assertRaises(ValueError):
            audit.simulate(self.src, self.records, families)
        self.src["a"][0]["note_html"] = "<table></table>"
        self.assertFalse(self.leads())

    def test_clickable_note_rendering_and_scope(self):
        from io import BytesIO

        families = self.leads()
        notes = [f for f in families if f["kind"] == "note"]
        source, drafts = audit.simulate(self.src, self.records, notes)
        out = BytesIO()
        pages, _, count, links = audit.reading_copy(
            out, source, drafts, notes, "a" * 40, "2026-12-03", True)
        self.assertEqual((1, 1, 1), (pages, count, links))
        self.assertIn(b"/Subtype /Link", out.getvalue())
        self.assertEqual(drafts, self.records)
        with self.assertRaises(ValueError):
            audit.reading_copy(BytesIO(), source, drafts, families,
                                       "a" * 40, "2026-12-03", True)

    def test_no_broken_pointer_is_printed(self):
        from io import BytesIO

        notes = [f for f in self.leads() if f["kind"] == "note"]
        source, drafts = audit.simulate(self.src, self.records, notes)
        source["b"][0]["note"] = "Autre destination."
        with self.assertRaises(ValueError):
            audit.reading_copy(BytesIO(), source, drafts, notes,
                                       "a" * 40, "2026-12-03", True)


if __name__ == "__main__":
    unittest.main()
