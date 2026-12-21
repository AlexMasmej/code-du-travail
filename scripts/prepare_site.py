"""Expose the pinned corpus to the public reader and build its article number index."""

import json
import re
import shutil
from pathlib import Path

if __package__:
    from .dispatch import packets, unit_tasks, web_task
else:
    from dispatch import packets, unit_tasks, web_task

ROOT = Path(__file__).resolve().parents[1]


def prepare(root=ROOT, *, source_commit=None):
    if source_commit is not None and not re.fullmatch(r"[a-f0-9]{40}", source_commit):
        raise ValueError("Révision de publication invalide")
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
    candidates = [dict(mission=m, unit=u, basis=b) for m,u,b in unit_tasks(units, root, dossiers) if web_task((m,u,b))]
    (output / "web-missions.json").write_text(json.dumps(candidates, separators=(",", ":")))
    inventory = {"schema": 1, "source_commit": source_commit,
                 "units": [unit["id"] for unit in units],
                 "integrated_simplify": [unit["id"] for unit in units
                     if (root / "contributions/simplify" / (unit["id"] + ".json")).is_file()]}
    (output / "assignment-inventory.json").write_text(json.dumps(inventory, separators=(",", ":")))
    print(f"{len(index)} articles de référence dans {len(units)} lots.")


if __name__ == "__main__":
    import subprocess
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    prepare(source_commit=commit)
