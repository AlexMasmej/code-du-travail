#!/usr/bin/env python3
"""Rebuild the frozen Code du travail from a content-addressed LEGI export."""
import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
CODE_ID = "LEGITEXT000006072050"
AS_OF = "2026-12-03"
COMMIT = "b93d2d4a31a10e0fd0c645fa8a754e4491151471"
BLOB_SHA = "ceada83f8ea81545144fc9d3b2a5ba5a31a32969"
SHA256 = "b70ce651f41883a67602070a67c79ec10bb82e2b3b36ecbb380be1f75513e710"
URL = f"https://raw.githubusercontent.com/SocialGouv/legi-data/{COMMIT}/data/{CODE_ID}.json"
DATASET = "https://www.data.gouv.fr/datasets/legi-codes-lois-et-reglements-consolides"
OFFICIAL_URL = f"https://www.legifrance.gouv.fr/codes/texte_lc/{CODE_ID}/{AS_OF}"
# The export explicitly refers readers of these four entries to the JORF facsimile.
FACSIMILES = {
    "LEGIARTI000040477365", "LEGIARTI000023018851",
    "LEGIARTI000032980606", "LEGIARTI000043948605",
}


def iso_date(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc).date().isoformat()


def walk(node, path=()):
    data = node["data"]
    if node["type"] == "article":
        start, end = iso_date(data["dateDebut"]), iso_date(data["dateFin"])
        if not (start <= AS_OF < end) or not data["texte"].strip():
            raise ValueError(f"Article hors période ou vide : {data['id']}")
        article = {
            "id": data["id"], "cid": data["cid"], "number": data["num"],
            "url": f"https://www.legifrance.gouv.fr/codes/article_lc/{data['id']}",
            "path": list(path), "status": data["etat"], "valid_from": start,
            "valid_to_exclusive": end, "text": data["texte"], "text_html": data["texteHtml"],
        }
        if data["nota"] or data["notaHtml"]:
            article.update(note=data["nota"], note_html=data["notaHtml"])
        if data["id"] in FACSIMILES:
            article["requires_facsimile"] = True
        yield article
        return
    if node["type"] not in ("code", "section"):
        raise ValueError(f"Type inconnu : {node['type']}")
    section_path = path
    if node["type"] == "section":
        section_path = (*path, " ".join(data["title"].split()))
    for child in node["children"]:
        yield from walk(child, section_path)


def book_path(path):
    for i, title in enumerate(path):
        if title.casefold().startswith("livre "):
            return path[:i + 1]
    return path[:2]


def batches(articles):
    """Contiguous, book-bounded lots; a long annex always remains intact."""
    lot = []
    scope = None
    words = 0
    for article in articles:
        book = book_path(article["path"])
        length = len(article["text"].split())
        if lot and (book != scope or len(lot) >= 30 or words + length > 2200):
            yield lot
            lot = []
            words = 0
        lot.append(article)
        scope = book
        words += length
    if lot:
        yield lot


def title_for(lot):
    scope = []
    for column in zip(*(a["path"] for a in lot)):
        if len(set(column)) != 1:
            break
        scope.append(column[0])
    scope_title = scope[-1].split(" : ", 1)[-1].strip(". ")
    first, last = lot[0]["number"], lot[-1]["number"]
    span = first if len(lot) == 1 else f"{first} – {last}"
    return f"{span} · {scope_title}"


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(source, destination):
    if hashlib.sha256(source).hexdigest() != SHA256:
        raise ValueError("L’empreinte SHA-256 diffère de celle du jeu de données gelé.")
    tree = json.loads(source)
    if tree["data"]["id"] != CODE_ID or tree["data"]["dateDebutVersion"] != AS_OF:
        raise ValueError("Code ou date de consolidation inattendu.")
    articles = list(walk(tree))
    ids = {a["id"] for a in articles}
    if len(ids) != 11601 or len(ids) != len(articles) or not FACSIMILES <= ids:
        raise ValueError("Inventaire incomplet ou doublons dans les versions d’articles.")
    (destination / "articles").mkdir(parents=True)
    units = []
    for lot in batches(articles):
        unit_id = "lot-" + lot[0]["id"].removeprefix("LEGIARTI")
        units.append({"id": unit_id, "title": title_for(lot), "article_ids": [a["id"] for a in lot]})
        write_json(destination / "articles" / f"{unit_id}.json", lot)
    write_json(destination / "units.json", units)
    manifest = {
        "code": "Code du travail", "code_id": CODE_ID, "as_of": AS_OF,
        "source": "DILA / Légifrance, base LEGI ; extraction SocialGouv/legi-data v2.583.0.",
        "official_url": OFFICIAL_URL, "dataset_url": DATASET, "source_url": URL,
        "source_commit": COMMIT, "source_git_blob": BLOB_SHA, "source_sha256": SHA256,
        "license": "Licence Ouverte / Open Licence", "article_count": len(articles),
        "unit_count": len(units), "source_words": sum(len(a["text"].split()) for a in articles),
        "scope": "Toutes les entrées de l’arbre consolidé du Code du travail à la date de référence, y compris parties anciennes encore applicables et annexes.",
        "parts": dict(Counter(a["path"][0] for a in articles)),
        "status_counts": dict(Counter(a["status"] for a in articles)),
        "annex_entry_count": sum(a["number"].casefold().startswith("annexe") for a in articles),
        "entries_with_html_tables": sum("<table" in a["text_html"].lower() for a in articles),
        "complete_frozen_tree": True, "full_scope_verified": False,
        "external_facsimile_articles": sorted(FACSIMILES),
        "exclusions": [
            "Les tableaux, figures et formules renvoyant à un fac-similé du Journal officiel restent à vérifier dans le document lié.",
            "La jurisprudence, les conventions collectives, les textes autonomes et les autres codes cités ne sont pas reproduits.",
        ],
    }
    write_json(destination / "manifest.json", manifest)
    return manifest


def synchronize(generated, output, check):
    relative_paths = sorted(path.relative_to(generated) for path in generated.rglob("*.json"))
    existing = {path.relative_to(output) for path in (output / "articles").glob("*.json")}
    obsolete = existing - set(relative_paths)
    if obsolete:
        raise ValueError("Fichiers de lot non reconnus : " + ", ".join(str(p) for p in sorted(obsolete)))
    for relative in relative_paths:
        path = output / relative
        content = (generated / relative).read_bytes()
        if path.exists() and path.read_bytes() == content:
            continue
        if check:
            raise ValueError(f"Fichier absent ou différent : {relative}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Copie locale du JSON source exact")
    parser.add_argument("--output", type=Path, default=ROOT / "corpus")
    parser.add_argument("--check", action="store_true", help="Contrôler sans écrire")
    args = parser.parse_args()
    if args.source:
        source = args.source.read_bytes()
    else:
        request = Request(URL, headers={"User-Agent": "code-du-travail-2.0/reference-import"})
        with urlopen(request, timeout=120) as response:
            source = response.read()
    with TemporaryDirectory() as stage:
        manifest = build(source, Path(stage))
        synchronize(Path(stage), args.output, args.check)
    print(f"{manifest['article_count']} entrées · {manifest['unit_count']} lots · {AS_OF}")


if __name__ == "__main__":
    main()
