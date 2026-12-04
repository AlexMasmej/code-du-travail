"""Structural checks on one contribution. Read all reference data from the trusted base."""
import argparse
import json
import re
from pathlib import Path


if __package__:
    from .cross_check import packets
else:
    from cross_check import packets


class Invalid(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Invalid(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Clé JSON dupliquée : {key}")
        result[key] = value
    return result


def load_json(data):
    return json.loads(data, object_pairs_hook=unique_object)


def read(path):
    return load_json(path.read_text(encoding="utf-8"))


def fields(value, required, optional=()):
    require(isinstance(value, dict), "Objet JSON attendu.")
    require(set(required) <= value.keys() <= set(required) | set(optional),
            f"Champs attendus : {', '.join(required)}. Facultatifs : {', '.join(optional) or 'aucun'}.")


def paragraph(value, field):
    require(isinstance(value, str) and value.strip(), f"Texte vide ou invalide : {field}")
    require(not any(ord(c) < 32 and c not in "\t\n\r" for c in value),
            f"Caractère de contrôle dans {field}.")


def records(value, field, minimum=1):
    require(isinstance(value, list) and len(value) >= minimum, f"Liste {field} incomplète.")
    return value


def distinct(values, field):
    serialized = [json.dumps(value, sort_keys=True, ensure_ascii=False) for value in values]
    require(len(serialized) == len(set(serialized)), f"Doublon dans {field}.")


def article_refs(value, known, unit):
    refs = records(value, "article_ids")
    require(all(isinstance(ref, str) and ref in known for ref in refs), "Référence hors corpus.")
    require(len(refs) == len(set(refs)), "Identifiant d'article dupliqué.")
    require(any(ref in unit for ref in refs), "Au moins un article doit appartenir au lot attribué.")
    return refs


def words(text):
    return len(re.findall(r"[^\W_]+(?:[’'-][^\W_]+)*", text, re.UNICODE))


def note_refs(value, allowed, field):
    refs = records(value, field, 0)
    require(all(isinstance(ref, str) and ref in allowed for ref in refs),
            f"Chaque référence de {field} doit identifier une note motivée dans le périmètre indiqué.")
    distinct(refs, field)
    return set(refs)


def complete_words(document, notes):
    incorporated = {ref for section in document["sections"] for ref in section.get("incorporated_note_ids", [])}
    return (sum(words(section["text"]) for section in document["sections"])
            + sum(words(note) for ref, note in notes.items() if ref not in incorporated))


def simplify(data, source, previous, red):
    fields(data, ("mission", "unit", "sections", "cases"), ("addresses", "cross_lot"))
    ids = [article["id"] for article in source]
    known = set(ids)
    notes = {article["id"]: article["note"] for article in source if article.get("note", "").strip()}
    incorporated = set()
    tested_notes = set()
    mapped = []
    for section in records(data["sections"], "sections"):
        fields(section, ("article_ids", "text"), ("incorporated_note_ids",))
        paragraph(section["text"], "text")
        refs = article_refs(section["article_ids"], known, known)
        mapped.extend(refs)
        incorporated.update(note_refs(section.get("incorporated_note_ids", []), notes.keys() & set(refs),
                                      "incorporated_note_ids"))
    require(mapped == ids, "Chaque article doit figurer une fois, dans l'ordre du corpus.")
    cases = records(data["cases"], "cases", 2)
    kinds = set()
    facts = []
    for case in cases:
        fields(case, ("kind", "article_ids", "facts", "source_outcome", "draft_outcome"), ("note_ids",))
        require(case["kind"] in ("nominal", "limite", "exception"), "Type de cas invalide.")
        kinds.add(case["kind"])
        refs = article_refs(case["article_ids"], known, known)
        evidence = note_refs(case.get("note_ids", []), incorporated & set(refs), "note_ids")
        require(not evidence or case["kind"] in ("limite", "exception"),
                "Tester chaque note incorporée au moyen d’un cas limite ou d’exception.")
        tested_notes.update(evidence)
        for field in ("facts", "source_outcome", "draft_outcome"):
            paragraph(case[field], field)
        facts.append(case["facts"].strip().casefold())
    require(tested_notes == incorporated, "Chaque note incorporée doit être citée dans un cas limite ou d’exception.")
    distinct(facts, "les faits des cas")
    require("nominal" in kinds and kinds & {"limite", "exception"},
            "Fournir un cas nominal et un cas limite ou une exception.")
    addresses = records(data.get("addresses", []), "addresses", 0)
    distinct(addresses, "addresses")
    for index in addresses:
        findings = (red or {}).get("findings", [])
        require(type(index) is int and 1 <= index <= len(findings),
                "Chaque rectification doit viser un constat accepté et numéroté depuis 1.")
        finding = findings[index - 1]
        require(finding["target"] == "draft" and finding["disposition"] == "constat",
                "Seul un défaut établi dans la réécriture peut justifier cette rectification.")
    prior_addresses = set(previous.get("addresses", [])) if previous else set()
    require(prior_addresses <= set(addresses), "Conserver les numéros des constats déjà corrigés.")
    new_count = complete_words(data, notes)
    baseline = sum(words(article["text"]) for article in source) + sum(words(note) for note in notes.values())
    require(0 < new_count < baseline, "Le texte complet avec ses notes doit être plus court que la source.")
    if previous and set(addresses) == prior_addresses:
        require(new_count < complete_words(previous, notes),
                "La nouvelle version doit raccourcir la précédente, notes conservées comprises.")
    return f"{len(ids)} articles couverts, {new_count} mots avec notes, {len(cases)} cas."


def red_team(data, unit, known, previous, draft_article_ids):
    fields(data, ("mission", "unit", "findings"), ("checks", "cross_lot"))
    findings = records(data["findings"], "findings", 0)
    checks = records(data.get("checks", []), "checks", 0 if findings else 2)
    for finding in findings:
        fields(finding, ("target", "kind", "article_ids", "facts", "reading_a", "reading_b",
                         "consequence", "disposition"))
        refs = article_refs(finding["article_ids"], known, unit)
        require(finding["target"] in ("source", "draft"), "Cible inconnue.")
        require(finding["target"] == "source" or any(ref in draft_article_ids for ref in refs),
                "Ce constat doit citer un article dont une réécriture est déjà acceptée.")
        require(finding["kind"] in ("contradiction", "ambiguite", "renvoi", "lacune", "contournement"),
                "Catégorie de constat inconnue.")
        require(finding["disposition"] in ("constat", "arbitrage-requis"), "Disposition inconnue.")
        for field in ("facts", "reading_a", "reading_b", "consequence"):
            paragraph(finding[field], field)
        require(finding["reading_a"].strip().casefold() != finding["reading_b"].strip().casefold(),
                "Décrire deux lectures ou issues distinctes.")
    for check in checks:
        fields(check, ("article_ids", "facts", "expected", "reasoning"))
        article_refs(check["article_ids"], known, unit)
        for field in ("facts", "expected", "reasoning"):
            paragraph(check[field], field)
    distinct([check["facts"].strip().casefold() for check in checks], "les faits des contrôles")
    distinct(findings, "findings")
    if previous:
        for field, current in (("findings", findings), ("checks", checks)):
            old = previous.get(field, [])
            require(current[:len(old)] == old, "Préserver le registre précédent, dans son ordre.")
        require(len(findings) > len(previous["findings"]) or len(checks) > len(previous.get("checks", []))
                or len(data.get("cross_lot", [])) > len(previous.get("cross_lot", [])),
                "Ajouter au moins un constat ou un cas inédit.")
    return f"{len(findings)} constats, {len(checks)} cas de contrôle."


def cross_check(data, packet):
    fields(data, ("mission", "unit", "conclusion", "text", "sources", "cases"))
    require(data["conclusion"] in ("regrouper", "garder-distinct", "arbitrage-requis"),
            "Conclusion inter-lots inconnue.")
    paragraph(data["text"], "text")
    expected = {row["article"]["id"] for row in packet["sources"]}
    reviewed = []
    for row in records(data["sources"], "sources"):
        fields(row, ("article_id", "analysis"))
        require(isinstance(row["article_id"], str), "Identifiant de source invalide.")
        reviewed.append(row["article_id"])
        paragraph(row["analysis"], "analysis")
    require(len(reviewed) == len(expected) and set(reviewed) == expected,
            "Analyser chaque article du dossier une fois.")
    owners = {row["article"]["id"]: row["lot"] for row in packet["sources"]}
    kinds, covered, facts = set(), set(), []
    shared_case = False
    for case in records(data["cases"], "cases", 2):
        fields(case, ("kind", "article_ids", "facts", "source_outcome", "draft_outcome"))
        require(case["kind"] in ("nominal", "limite", "exception"), "Type de cas invalide.")
        kinds.add(case["kind"])
        refs = article_refs(case["article_ids"], expected, expected)
        covered.update(refs)
        if len({owners[ref] for ref in refs}) >= 2:
            shared_case = True
        for key in ("facts", "source_outcome", "draft_outcome"):
            paragraph(case[key], key)
        facts.append(case["facts"].strip().casefold())
    distinct(facts, "les faits des cas")
    require(shared_case, "Au moins un cas doit confronter les règles de deux lots.")
    require(covered == expected and "nominal" in kinds and kinds & {"limite", "exception"},
            "Tester tous les articles sur un cas nominal et un cas limite ou d’exception.")
    return f"{len(expected)} articles confrontés, {len(facts)} cas."


PATH = re.compile(r"contributions/(simplify|red-team|cross-check)/([A-Za-z0-9][A-Za-z0-9_-]{0,149})\.json")


def validate(root, path, data):
    match = PATH.fullmatch(path)
    require(match, "Modifier exactement une fiche contributions/<mission>/<lot>.json.")
    mission, unit = match.groups()
    require(isinstance(data, dict) and data.get("mission") == mission and data.get("unit") == unit,
            "Le lot et la mission doivent correspondre au chemin.")
    units = read(root / "corpus/units.json")
    index = {entry["id"]: entry["article_ids"] for entry in units}
    if mission == "cross-check":
        packet = packets(units, root).get(unit)
        require(packet is not None, "Dossier inter-lots absent ou périmé.")
        require(not (root / path).exists(), "Ce dossier a déjà reçu une réponse.")
        return cross_check(data, packet)
    require(unit in index, "Lot absent du manifeste figé.")
    current_path = root / path
    previous = read(current_path) if current_path.exists() else None
    if "cross_lot" in data or (previous or {}).get("cross_lot"):
        leads = records(data.get("cross_lot", []), "cross_lot", 0)
        old = (previous or {}).get("cross_lot", [])
        require(leads[:len(old)] == old, "Conserver les pistes inter-lots acquises.")
        known = {ref for ids in index.values() for ref in ids}
        local = set(index[unit])
        for lead in leads:
            fields(lead, ("question", "article_ids"))
            paragraph(lead["question"], "question")
            refs = article_refs(lead["article_ids"], known, local)
            require(set(refs) - local, "Citer au moins un article d’un autre lot.")
        distinct(leads, "cross_lot")
    if mission == "simplify":
        source = read(root / "corpus/articles" / f"{unit}.json")
        require([article["id"] for article in source] == index[unit], "Manifeste et articles incompatibles.")
        red_path = root / "contributions/red-team" / f"{unit}.json"
        return simplify(data, source, previous, read(red_path) if red_path.exists() else None)
    known = {ref for refs in index.values() for ref in refs}
    draft_ids = {ref for key, refs in index.items()
                 if (root / "contributions/simplify" / f"{key}.json").is_file() for ref in refs}
    return red_team(data, set(index[unit]), known, previous, draft_ids)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="Chemin relatif prévu dans la PR")
    parser.add_argument("candidate", type=Path, help="JSON proposé, hors du répertoire de référence")
    parser.add_argument("--base", type=Path, default=Path("."), help="Copie propre du main examiné")
    args = parser.parse_args()
    try:
        print(validate(args.base, args.path, read(args.candidate)))
    except (ValueError, OSError, TypeError, KeyError) as exc:
        parser.exit(1, f"Refus : {exc}\n")
