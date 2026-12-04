#!/usr/bin/env python3
"""Freeze blinded, paired review packets; unblind after reviewers commit their decisions."""
import argparse
import hashlib
import hmac
import json
import random
import secrets
from pathlib import Path

from measure import ROOT, get_contributions, load_corpus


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
    if not n:
        raise ValueError("Aucune paire évaluable.")
    orig = (table["both"] + table["source_only"]) / n
    new = (table["both"] + table["draft_only"]) / n
    # Fixed-seed paired bootstrap for the difference of paired binary outcomes.
    ci = None
    if n >= 30 and table["source_only"] + table["draft_only"] >= 10:
        rng = random.Random(20261203)
        weights = [table["both"] + table["neither"], table["source_only"], table["draft_only"]]
        replicates = sorted(100 * sum(rng.choices([0, 1, -1], weights=weights, k=n)) / n for _ in range(2000))
        ci = [replicates[49], replicates[1949]]
    return {"sampled": len(keys), "evaluated": n, "excluded": excluded, "paired": table,
            "source_rate": orig, "draft_rate": new, "reduction_percentage_points": 100 * (orig - new),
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
    args = parser.parse_args()
    if args.mode == "draw":
        draw(args.root, args.output, args.seed, args.size)
    else:
        result = score(json.loads(args.key.read_text()), json.loads(args.ratings.read_text()))
        print(json.dumps(result, ensure_ascii=False, indent=2))
