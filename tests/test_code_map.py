"""The map must not inflate accepted coverage or lose cross-lot provenance."""
import json
from pathlib import Path
import tempfile
import unittest

from scripts.code_map import area_for, build_map


class CodeMapTest(unittest.TestCase):
    def test_legacy_titles_do_not_get_classified_as_current_parts(self):
        self.assertEqual(area_for(["Partie législative ancienne", "Première partie : ancien texte"]), "archives")
        self.assertEqual(area_for(["Partie réglementaire", "Quatrième partie : Santé et sécurité"]), "4")
        self.assertEqual(area_for(["Partie législative", "Chapitre préliminaire : Dialogue social."]), "dialogue")

    def test_coverage_counts_unique_articles_in_the_group_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "corpus/articles/lot-one.json"
            source.parent.mkdir(parents=True)
            source.write_text(json.dumps([{"id": "a", "path": ["Partie législative", "Troisième partie : Temps"]}, {"id": "b"}]))
            contribution = root / "contributions/simplify/lot-one.json"
            contribution.parent.mkdir(parents=True)
            contribution.write_text(json.dumps({"sections": [{"article_ids": ["a", "a", "foreign"]}]}))
            units = [{"id": "lot-one", "title": "A à B", "article_ids": ["a", "b"]}]
            result = build_map(root, units, {})
            row = result["units"][0]
            self.assertEqual((row["articles"], row["covered"], row["area"]), (2, 1, "3"))
            self.assertFalse(row["audited"])

    def test_cross_lot_contributions_link_each_source_group_once(self):
        result = build_map(Path("unused"), [], {"inter-one": {"sources": [{"lot": "lot-b"}, {"lot": "lot-a"}, {"lot": "lot-a"}]}})
        self.assertEqual(result["cross_units"]["inter-one"], ["lot-a", "lot-b"])


if __name__ == "__main__":
    unittest.main()
