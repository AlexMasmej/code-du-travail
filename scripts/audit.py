#!/usr/bin/env python3
"""Audit reference signals or prepare and score blinded, paired review packets."""
import argparse
import hashlib
import hmac
import json
import random
import re
import secrets
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from lxml import html

from validate_contribution import unique_object, words
from measure import ROOT, get_contributions, groups, load_corpus


# DakotaTexas/code-du-travail-renvois, resultats/ at e05e1c8ee3666ea9b48c4e132fd576e503de5455.
# Read local data only. Neither campaign changes the corpus, dispatch or review gates.
RENVOIS_SHA256 = {
    "renvois.json": "2d7483802708f8337b8ab218a70c6b63a027c2fed35b55b4f7513c7b762068da",
    "renvois-v2.json": "5a79f0eec2e9f7ccc6c8bfd056773f89da127cec5a68c6129656c0436e27d749",
}


def read_alerts(directory):
    data = {}
    for name, expected in RENVOIS_SHA256.items():
        raw = (directory / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"Empreinte inattendue pour {name}")
        data[name] = json.loads(raw)
    return data["renvois.json"]["renvois"] + data["renvois-v2.json"]


def number_count(text, target):
    """Count explicit numbers only. Never infer the code, subdivision or scope from a hit."""
    if not re.fullmatch(r"[LRD]\d+(?:-\d+)*", target):
        return None  # Bare numbers can be dates, list items, amounts, etc.
    digits = r"\s*-\s*".join(target[1:].split("-"))
    pattern = rf"\b{target[0]}\s*\.?\s*{digits}\b(?!\s*-\s*\d)"
    return len(re.findall(pattern, text.replace("‑", "-").replace("‐", "-")))


def section_index(articles, record):
    index = {}
    for items, text, incorporated in groups(articles, record):
        for item in items:
            index[item["id"]] = dict(ids=[a["id"] for a in items], text=text,
                                     note_incorporee=item["id"] in incorporated)
    return index


def repeated_passages(current, owners, flagged):
    """Prioritize identical sentences in separate sections. A lead never authorizes a deletion."""
    targets = defaultdict(list)
    for ref, (_, article) in owners.items():
        targets[article["number"]].append(ref)
    leads = []
    for lot, sections in current.items():
        copies = defaultdict(list)
        for ref, section in sections.items():
            if ref in flagged or len(section["ids"]) != 1:
                continue
            parts = re.split(r"(?<=[.!?])\s+(?=[A-ZÀ-ÖØ-Þ])|\n+", section["text"])
            for sentence in dict.fromkeys(" ".join(part.split()) for part in parts):
                if re.search(r"\b[LRD]\.?\s*\d+-\d+", sentence):
                    copies[sentence].append(ref)
        for sentence, refs in copies.items():
            if len(refs) < 2:
                continue
            numbers = re.findall(r"\b([LRD])\.?\s*(\d+(?:-\d+)+)\b", sentence)
            shared = []
            for prefix, digits in sorted(set(numbers)):
                number = prefix + digits
                ids = targets[number]
                if len(ids) == 1 and ids[0] not in flagged and number_count(sentence, number) == 1:
                    target = owners[ids[0]][1]
                    if all(number_count(sections[r]["text"], number) == 1 and linked(owners[r][1], target)
                           for r in refs):
                        shared.append(number)
            if shared:
                leads.append(dict(lot=lot, articles=refs, cibles=shared,
                                  passage=sentence, mots_repetes=words(sentence) * (len(refs) - 1)))
    return sorted(leads, key=lambda x: (-x["mots_repetes"], x["lot"], x["passage"]))


def linked(article, target):
    """Check that the frozen source has one matching anchor to this Code and version/lineage."""
    fragment = article.get("text_html")
    if not fragment:
        return False
    links = html.fragment_fromstring(fragment, create_parent="div").xpath(".//a")
    matches = [a for a in links if re.sub(r"[\s.]", "", a.text_content()) == target["number"]]
    if len(matches) != 1:
        return False
    query = parse_qs(urlsplit(matches[0].get("href", "")).query)
    return (query.get("cidTexte") == ["LEGITEXT000006072050"]
            and query.get("idArticle") in ([target["id"]], [target.get("cid")]))


def renvois(root, alerts, unit=None, proposal=None):
    """Locate external reports by article version, even when a section was regrouped."""
    manifest, source = load_corpus(root)
    if manifest["as_of"] != "2026-12-03":
        raise ValueError("Édition du corpus incompatible avec ces signalements")
    if unit is not None and unit not in source:
        raise ValueError(f"Lot inconnu : {unit}")
    if proposal is not None and (not unit or proposal.get("unit") != unit
                                 or proposal.get("mission") != "simplify"):
        raise ValueError("La proposition doit être une fiche simplify du lot demandé")
    owners = {a["id"]: (lot, a) for lot, articles in source.items() for a in articles}
    records = get_contributions(root, "simplify", source)
    lots = [unit] if unit else list(source)
    if any(lot not in records for lot in lots):
        raise ValueError("Fiche intégrée manquante")
    current = {lot: section_index(source[lot], records[lot]) for lot in lots}
    if proposal is not None:
        candidate = section_index(source[unit], proposal)
    rows, flagged = [], set()
    for alert in alerts:
        ref = alert["lien_article"].rsplit("/", 1)[-1]
        if (ref not in owners or alert.get("source_id", ref) != ref
                or owners[ref][1]["number"] != alert["article_qui_cite"]):
            raise ValueError(f"Version citante incohérente pour le signalement {alert['id']}")
        flagged.add(ref)
        lot, article = owners[ref]
        if lot not in current:
            continue
        target = alert["article_cite"]
        row = dict(id=alert["id"], campagne=alert.get("lot", "initiale"), lot=lot, article_id=ref,
                   article=article["number"], texte_cite=alert["texte_cite"], cible=target,
                   subdivision=alert.get("subdivision") or None, signalement=alert["statut"],
                   occurrences_source=number_count(article["text"], target),
                   occurrences_note=number_count(article.get("note") or "", target))
        sections = {"integree": current[lot][ref]}
        if proposal is not None:
            sections["proposition"] = candidate[ref]
            row["section_modifiee"] = sections["integree"] != sections["proposition"]
        for key, section in sections.items():
            row[key] = dict(ids=section["ids"], note_incorporee=section["note_incorporee"],
                            occurrences=number_count(section["text"], target))
        if proposal is not None:
            row["variation_occurrences"] = (None if row["integree"]["occurrences"] is None else
                                           row["proposition"]["occurrences"] - row["integree"]["occurrences"])
        rows.append(row)
    return dict(date_corpus=manifest["as_of"], lots_concernes=len({r["lot"] for r in rows}),
                articles_concernes=len({r["article_id"] for r in rows}), signalements=rows,
                pistes_integrees=repeated_passages(current, owners, flagged))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def draw(root, directory, seed, size):
    manifest, source = load_corpus(root)
    rewrites = get_contributions(root, "simplify", source)
    population = [(a["id"], unit, a) for unit, articles in source.items() for a in articles]
    if not 0 < size <= len(population):
        raise ValueError("La taille de l'échantillon doit être comprise entre 1 et la population.")
    selected = sorted(population, key=lambda item: hashlib.sha256(f"{seed}/{item[0]}".encode()).digest())[:size]
    # The sample is public and reproducible; only the assignment of versions is concealed.
    key = secrets.token_bytes(32)
    key_rows, packets = [], []
    for article_id, unit, article in selected:
        sections = rewrites.get(unit, {}).get("sections", [])
        candidate = next((s for s in sections if article_id in s["article_ids"]), None)
        relevant = set(candidate["article_ids"]) if candidate else {article_id}
        group = [a for a in source[unit] if a["id"] in relevant]
        def note_text(a):
            return f"\n\nNote · {a['number']}\n{a['note']}" if a.get("note") else ""

        old = "\n\n".join(a["text"] + note_text(a) for a in group)
        new = old
        if candidate:
            incorporated = set(candidate.get("incorporated_note_ids", []))
            new = candidate["text"] + "".join(note_text(a) for a in group if a["id"] not in incorporated)
        source_side = "A" if hmac.digest(key, article_id.encode(), "sha256")[0] & 1 else "B"
        case_id = hashlib.sha256(f"{seed}/cas/{article_id}".encode()).hexdigest()[:20]
        packets.append({
            "case": case_id, "article_evalue": article["number"], "lot": unit,
            "references": [a["id"] for a in group], "subdivisions": [a["path"] for a in group],
            "pieces_externes_requises": [a["id"] for a in group if a.get("requires_facsimile")],
            "A": old if source_side == "A" else new, "B": new if source_side == "A" else old,
        })
        key_rows.append({"case": case_id, "article": article_id, "source": source_side})
    # An existing directory may contain a live blind key. Never overwrite an audit.
    directory.mkdir(parents=True, exist_ok=False)
    write(directory / "dossiers.json", {"source_sha256": manifest["source_sha256"], "seed": seed,
                                        "population": len(population), "cases": packets})
    write(directory / "cle-privee.json", key_rows)
    write(directory / "jugements.json", [
        {"case": p["case"], "A": None, "B": None, "motif_A": "", "motif_B": ""} for p in packets
    ])


def score(keys, ratings):
    mapping = {record["case"]: record["source"] for record in keys}
    if len(mapping) != len(keys) or len(ratings) != len(keys) or {r["case"] for r in ratings} != set(mapping):
        raise ValueError("Identifiants incomplets ou répétés.")
    table = {"both": 0, "source_only": 0, "draft_only": 0, "neither": 0}
    excluded = []
    for r in ratings:
        side = mapping[r["case"]]
        if side not in {"A", "B"}:
            raise ValueError("Clé d'aveugle invalide.")
        if not all(isinstance(r.get(f"motif_{s}"), str) and r[f"motif_{s}"].strip() for s in ("A", "B")):
            raise ValueError("Les deux décisions doivent être justifiées.")
        pair = [r[side], r["A" if side == "B" else "B"]]
        if any(type(v) is not bool and v != "inevaluable" for v in pair):
            raise ValueError("Attendu : true, false ou inevaluable avec motif.")
        if "inevaluable" in pair:
            excluded.append(r["case"])
            continue
        orig, new = pair
        label = ("both" if new else "source_only") if orig else ("draft_only" if new else "neither")
        table[label] += 1
    n = sum(table.values())
    orig = (table["both"] + table["source_only"]) / n if n else None
    new = (table["both"] + table["draft_only"]) / n if n else None
    # Fixed-seed paired bootstrap for the difference of paired binary outcomes.
    ci = None
    if n >= 30 and table["source_only"] + table["draft_only"] >= 10:
        rng = random.Random(20261203)
        weights = [table["both"] + table["neither"], table["source_only"], table["draft_only"]]
        replicates = sorted(100 * sum(rng.choices([0, 1, -1], weights=weights, k=n)) / n for _ in range(2000))
        ci = [replicates[49], replicates[1949]]
    return {"sampled": len(keys), "evaluated": n, "excluded": excluded, "paired": table,
            "source_rate": orig, "draft_rate": new, "reduction_percentage_points": 100 * (orig - new) if n else None,
            "relative_reduction": (orig - new) / orig if orig else None,
            "paired_bootstrap_95_percentage_points": ci}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    create = sub.add_parser("draw")
    create.add_argument("--seed", required=True)
    create.add_argument("--size", type=int, required=True)
    create.add_argument("--output", type=Path, required=True)
    create.add_argument("--root", type=Path, default=ROOT)
    count = sub.add_parser("score")
    count.add_argument("--key", type=Path, required=True)
    count.add_argument("--ratings", type=Path, required=True)
    check = sub.add_parser("renvois", help="Repérer les renvois signalés par DakotaTexas, sans modifier le texte")
    check.add_argument("directory", type=Path, help="Dossier contenant renvois.json et renvois-v2.json")
    check.add_argument("--lot", help="Limiter le rapport à ce lot")
    check.add_argument("--proposition", type=Path, help="Fiche simplify à comparer au lot intégré")
    check.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    if args.mode == "draw":
        draw(args.root, args.output, args.seed, args.size)
    elif args.mode == "renvois":
        try:
            proposal = None
            if args.proposition:
                proposal = json.loads(args.proposition.read_bytes(), object_pairs_hook=unique_object)
                if not isinstance(proposal, dict):
                    raise ValueError("Objet JSON attendu pour la proposition")
            result = renvois(args.root, read_alerts(args.directory), args.lot, proposal)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        result = score(json.loads(args.key.read_text()), json.loads(args.ratings.read_text()))
        print(json.dumps(result, ensure_ascii=False, indent=2))
