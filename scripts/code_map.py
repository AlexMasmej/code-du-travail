"""Build a compact, source-backed index for the public map of the Code."""
import json
from pathlib import Path

PARTS = [
    ("Contrat et droits individuels", "Contrats, licenciement, discriminations"),
    ("Dialogue et représentation", "Syndicats, négociation, représentants"),
    ("Temps de travail et salaire", "Horaires, congés, rémunération"),
    ("Santé et sécurité", "Prévention, conditions de travail"),
    ("Emploi", "Accompagnement et accès à l’emploi"),
    ("Formation professionnelle", "Apprentissage, qualifications, formation"),
    ("Professions particulières", "Règles propres à certaines activités"),
    ("Contrôle et inspection", "Inspection du travail et application des règles"),
]
ORDINALS = ["Première", "Deuxième", "Troisième", "Quatrième", "Cinquième", "Sixième", "Septième", "Huitième"]


def area_for(path):
    if path and "ancienne" in path[0].lower():
        return "archives"
    for name in path:
        for index, ordinal in enumerate(ORDINALS):
            if name.startswith(ordinal + " partie"):
                return str(index + 1)
    return "dialogue"


def build_map(root, units, dossiers):
    root = Path(root)
    rows = []
    for unit in units:
        articles = json.loads((root / "corpus/articles" / (unit["id"] + ".json")).read_text())
        accepted = root / "contributions/simplify" / (unit["id"] + ".json")
        covered = set()
        if accepted.exists():
            contribution = json.loads(accepted.read_text())
            covered = {ref for section in contribution.get("sections", []) for ref in section.get("article_ids", [])}
        ids = set(unit["article_ids"])
        rows.append({
            "id": unit["id"], "title": unit["title"], "area": area_for(articles[0].get("path", [])),
            "kind": articles[0].get("path", ["Textes"])[0], "articles": len(ids),
            "covered": len(ids & covered),
            "audited": (root / "contributions/red-team" / (unit["id"] + ".json")).exists(),
        })
    areas = [{"id": "dialogue", "title": "Dialogue social", "subtitle": "Les principes de la concertation"}]
    areas += [{"id": str(i + 1), "title": title, "subtitle": subtitle} for i, (title, subtitle) in enumerate(PARTS)]
    areas.append({"id": "archives", "title": "Dispositions anciennes", "subtitle": "Textes anciens conservés dans le corpus"})
    cross = {key: sorted({source["lot"] for source in packet.get("sources", []) if "lot" in source}) for key, packet in dossiers.items()}
    return {"areas": areas, "units": rows, "cross_units": cross}
