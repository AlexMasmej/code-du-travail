"""Expose the pinned corpus to the public reader and build its article number index."""

import json
import shutil
from pathlib import Path

if __package__:
    from .dispatch import packets, unit_tasks, web_task
    from .code_map import build_map
else:
    from dispatch import packets, unit_tasks, web_task
    from code_map import build_map

ROOT = Path(__file__).resolve().parents[1]


def prepare(root=ROOT):
    corpus = root / "corpus"
    output = root / "dist/data"
    output.mkdir(parents=True, exist_ok=True)
    units = json.loads((corpus / "units.json").read_text())
    manifest = json.loads((corpus / "manifest.json").read_text())
    index = []
    seen = set()
    for unit in units:
        source = corpus / "articles" / (unit["id"] + ".json")
        rows = json.loads(source.read_text())
        if [a["id"] for a in rows] != unit["article_ids"]:
            raise ValueError(f"Index désynchronisé pour {unit['id']}")
        for article in rows:
            if article["id"] in seen:
                raise ValueError(f"Article en double : {article['id']}")
            seen.add(article["id"])
            index.append([article["number"], unit["id"], article["id"]])
        target = output / "articles" / source.name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(source, target)
    if len(units) != manifest["unit_count"] or len(index) != manifest["article_count"]:
        raise ValueError("Le manifeste et l’index doivent couvrir le même corpus.")
    for file in ("units.json", "manifest.json"):
        shutil.copyfile(corpus / file, output / file)
    (output / "search.json").write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")))
    shutil.copyfile(root / "AGENT.md", output.parent / "agent.md")
    shutil.copyfile(root / "docs/review.md", output.parent / "review.md")
    dossiers = packets(units, root)
    directory = output / "cross-check"
    directory.mkdir(exist_ok=True)
    for key, packet in dossiers.items():
        (directory / f"{key}.json").write_text(json.dumps(packet, ensure_ascii=False))
    map_data = build_map(root, units, dossiers)
    map_data["source_date"] = manifest["as_of"]
    (output / "code-map.json").write_text(json.dumps(map_data, ensure_ascii=False, separators=(",", ":")))
    candidates = [dict(mission=m, unit=u, basis=b) for m,u,b in unit_tasks(units, root, dossiers) if web_task((m,u,b))]
    (output / "web-missions.json").write_text(json.dumps(candidates, separators=(",", ":")))
    print(f"{len(index)} articles de référence dans {len(units)} lots.")


if __name__ == "__main__":
    prepare()
