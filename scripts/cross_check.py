"""Build reproducible cross-lot assignments from approved leads and pinned sources."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path


def packets(units, root):
    seed = root / "corpus/cross-check.json"
    leads = json.loads(seed.read_text()) if seed.exists() else []
    for mission in ("simplify", "red-team"):
        for path in sorted((root / "contributions" / mission).glob("*.json")):
            leads.extend(json.loads(path.read_text()).get("cross_lot", []))
    if not leads:
        return {}
    owners = {ref: unit["id"] for unit in units for ref in unit["article_ids"]}
    groups = defaultdict(set)
    for lead in leads:
        refs = tuple(sorted(lead["article_ids"]))
        groups[refs].add(" ".join(lead["question"].split()))
    sources = {}
    result = {}
    for refs, questions in sorted(groups.items()):
        articles = []
        for ref in refs:
            lot = owners[ref]
            if lot not in sources:
                rows = json.loads((root / "corpus/articles" / f"{lot}.json").read_text())
                sources[lot] = {a["id"]: a for a in rows}
            articles.append(dict(lot=lot, article=sources[lot][ref]))
        if len({row["lot"] for row in articles}) < 2:
            raise ValueError("Une mission inter-lots exige au moins deux lots.")
        packet = dict(questions=sorted(questions), sources=articles)
        encoded = json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        key = "inter-" + hashlib.sha256(encoded).hexdigest()
        result[key] = packet
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    inventory = json.loads((root / "corpus/units.json").read_text())
    packet = packets(inventory, root).get(args.unit)
    if not packet:
        parser.exit(1, "Dossier absent de cette version.\n")
    print(json.dumps(packet, indent=2, ensure_ascii=False))
