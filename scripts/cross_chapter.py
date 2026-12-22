#!/usr/bin/env python3
"""Mesure hors publication des répétitions exactes entre chapitres du Code."""
import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

import measure
from audit import read_alerts, renvois
from validate_contribution import words

REF = re.compile(r"\b([LRD])\s*\.?\s*(\d+(?:\s*[-‑‐]\s*\d+)+)\b")


def fingerprint(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def chapter(article):
    path = article["path"]
    for index, part in enumerate(path):
        if part.startswith("Chapitre "):
            return tuple(path[:index + 1])
    return ()


def numbers(text):
    """Repères de lecture, sans résoudre les codes, plages ou renvois implicites."""
    return sorted({rank + re.sub(r"\s+", "", digits.replace("‑", "-").replace("‐", "-"))
                   for rank, digits in REF.findall(text)})


def normalized(text):
    return " ".join(text.replace("’", "'").split())


def blocks(text):
    """Un ou plusieurs paragraphes entiers. Jamais un fragment de phrase."""
    lines = text.split("\n")
    for start in range(len(lines)):
        ends = set(range(start + 1, min(len(lines), start + 4) + 1))
        if start == 0:
            ends.add(len(lines))
        for end in sorted(ends):
            passage = "\n".join(lines[start:end])
            if lines[start].strip() and lines[end - 1].strip() and words(passage) >= 30:
                yield start, end, passage


def locate(source, records, flagged):
    if set(source) != set(records):
        raise ValueError("Il faut une fiche intégrée par lot.")
    articles, rows = {}, {}
    outgoing, incoming = {}, defaultdict(set)
    counts = Counter(a["number"] for aa in source.values() for a in aa)
    for lot, aa in source.items():
        for group, text, incorporated in measure.groups(aa, records[lot]):
            for article in group:
                ref = article["id"]
                if ref in articles:
                    raise ValueError("Version répétée")
                articles[ref] = article
                outgoing[ref] = numbers("\n".join([article["text"], article.get("note") or "", text]))
                for target in outgoing[ref]:
                    incoming[target].add(ref)
                number = article["number"]
                if (len(group) != 1 or ref in flagged or ref in measure.JO_REFERENCES
                        or article.get("requires_facsimile") or article["status"] != "VIGUEUR"
                        or counts[number] != 1 or not re.fullmatch(r"[LRD]\d+(?:-\d+)+", number)
                        or not chapter(article)
                        or any("<table" in (article.get(field) or "").lower()
                               for field in ("text_html", "note_html"))):
                    continue
                rows[ref] = (lot, text, ref in incorporated)
    sites = {}
    for ref, (lot, text, incorporated) in rows.items():
        article = articles[ref]
        sites[ref] = dict(article_id=ref, number=article["number"], lot=lot, path=article["path"],
                          valid_from=article["valid_from"], valid_to_exclusive=article["valid_to_exclusive"],
                          article_sha256=fingerprint(article), draft_sha256=fingerprint(text),
                          note_incorporated=incorporated, outgoing=outgoing[ref],
                          incoming_article_ids=sorted(incoming[article["number"]]))
    return articles, rows, sites


def inventory(source, records, flagged):
    """Partition sans recouvrement, d'abord les économies nettes les plus élevées."""
    articles, rows, sites = locate(source, records, flagged)
    buckets = defaultdict(dict)
    for ref, (_, draft, incorporated) in rows.items():
        article = articles[ref]
        rank = article["number"][0]
        note = article.get("note") or ""
        if not incorporated and words(note) >= 15:
            buckets["note", rank, note, article.get("note_html")][ref] = (0, len(note.split("\n")))
        # The printed passage is byte-identical. Require a second witness in
        # the frozen text, either this passage or a common full source article.
        original = normalized(article["text"])
        for start, end, passage in blocks(draft):
            fragment = normalized(passage)
            if original.count(fragment) == 1:
                witness = "passage"
            elif start == 0 and passage == draft:
                witness = fingerprint(original)
            else:
                continue
            buckets["block", rank, passage, witness].setdefault(ref, (start, end))

    def eligible(spans):
        return (len({rows[r][0] for r in spans}) > 1
                and len({chapter(articles[r]) for r in spans}) > 1)

    def plan(key, spans):
        kind, rank, passage, witness = key
        anchor = articles[next(iter(spans))]["number"]
        label = "B" + fingerprint([rank, passage, witness])[:10]
        if kind == "note":
            first, pointer = passage, f"Note identique reproduite sous {anchor}."
        else:
            first = f"Début {label}.\n{passage}\nFin {label}."
            pointer = f"Dans le champ de cet article, lire le bloc {label} sous {anchor}."
        gain = len(spans) * words(passage) - words(first) - (len(spans) - 1) * words(pointer)
        return gain, first, pointer

    ordered = [(key, spans) for key, spans in buckets.items() if eligible(spans)]
    ordered.sort(key=lambda pair: -plan(*pair)[0])
    taken, families = set(), []
    for key, spans in ordered:
        kind, rank, passage, witness = key
        available = {r: (i, j) for r, (i, j) in spans.items()
                     if all((r, kind, n) not in taken for n in range(i, j))}
        if not eligible(available):
            continue
        gain, first, pointer = plan(key, available)
        if gain <= 0:
            continue
        members = []
        for ref, (i, j) in available.items():
            taken.update((ref, kind, n) for n in range(i, j))
            members.append(dict(sites[ref], first_line=i + 1, last_line=j))
        evidence = ("note_and_html" if kind == "note" else
                    "source_passage" if witness == "passage" else "shared_source_article")
        families.append(dict(kind=kind, rank=rank, evidence=evidence, exact=passage,
                             anchor_text=first, pointer=pointer, members=members, net_words=gain))
    return sorted(families, key=lambda x: -x["net_words"])


def simulate(source, records, families, *, flagged=()):
    """In-memory typography only. Each slot must reconstruct the original byte for byte."""
    # Accept only a subset of freshly reconstructed groups, including the
    # exact references, note markup, eligibility and local scope.
    canonical = {fingerprint(f) for f in inventory(source, records, flagged)}
    families = list(families)
    for family in families:
        key = fingerprint(family)
        if key not in canonical:
            raise ValueError("Famille périmée, altérée ou répétée")
        canonical.remove(key)
    src = {lot: [a.copy() for a in aa] for lot, aa in source.items()}
    drafts = {lot: dict(record, sections=[s.copy() for s in record["sections"]])
              for lot, record in records.items()}
    articles = {a["id"]: a for aa in src.values() for a in aa}
    sections = {s["article_ids"][0]: s for record in drafts.values()
                for s in record["sections"] if len(s["article_ids"]) == 1}
    changes = defaultdict(list)
    dictionary = {}
    for family in families:
        anchor = family["members"][0]["number"]
        original = family["anchor_text"]
        if family["kind"] == "block":
            left, body = original.split("\n", 1)
            original, right = body.rsplit("\n", 1)
            label = left.removeprefix("Début ").removesuffix(".")
            if (right != f"Fin {label}." or family["pointer"] !=
                    f"Dans le champ de cet article, lire le bloc {label} sous {anchor}."):
                raise ValueError("Repère de bloc incohérent")
        elif family["pointer"] != f"Note identique reproduite sous {anchor}.":
            raise ValueError("Repère de note incohérent")
        if family["pointer"] in dictionary or original != family["exact"]:
            raise ValueError("Renvoi ambigu ou texte commun modifié")
        dictionary[family["pointer"]] = original
        for index, member in enumerate(family["members"]):
            ref = member["article_id"]
            replacement = family["pointer"] if index else family["anchor_text"]
            changes[ref, family["kind"]].append((member["first_line"] - 1, member["last_line"],
                                                  family["exact"], replacement))
    gain = 0
    for (ref, kind), spans in changes.items():
        row, field = (articles[ref], "note") if kind == "note" else (sections[ref], "text")
        original = row[field]
        lines = original.split("\n")
        printed, restored, cursor = [], [], 0
        for start, end, exact, replacement in sorted(spans):
            if start < cursor or end > len(lines) or "\n".join(lines[start:end]) != exact:
                raise ValueError(f"Plage non réversible dans {ref}")
            printed.extend(lines[cursor:start])
            restored.extend(lines[cursor:start])
            printed.append(replacement)
            restored.append(dictionary.get(replacement, exact))
            cursor = end
        if "\n".join(restored + lines[cursor:]) != original:
            raise ValueError(f"Échec de restitution de {ref}")
        row[field] = "\n".join(printed + lines[cursor:])
        if kind == "note" and row[field] != original:
            row.pop("note_html", None)
        gain += words(original) - words(row[field])
    if gain != sum(f["net_words"] for f in families):
        raise ValueError("Économie incohérente")
    return src, drafts


def trial(manifest, source, records, families, *, flagged):
    with tempfile.TemporaryDirectory() as out:
        path = Path(out) / "trial.pdf"

        def render(src, drafts):
            pages, lines = measure.render_pdf(path, src, drafts, manifest["as_of"],
                                              not manifest["full_scope_verified"])
            return dict(pages=pages, lines=lines, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

        notes = [f for f in families if f["kind"] == "note"]
        return dict(baseline=render(source, records), notes_only=render(*simulate(source, records, notes, flagged=flagged)),
                    combined=render(*simulate(source, records, families, flagged=flagged)))


def revision():
    def git(*args):
        return subprocess.check_output(["git", "-C", str(measure.ROOT), *args], text=True).strip()
    if git("status", "--porcelain", "--untracked-files=all", "--", "corpus", "contributions"):
        raise ValueError("Le corpus et les fiches doivent correspondre à la base intégrée.")
    return git("rev-parse", "HEAD")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dakota-directory", type=Path, required=True,
                        help="Répertoire local des deux relevés vérifiés par scripts/audit.py")
    parser.add_argument("--measure", action="store_true", help="Comparer trois compositions A4 temporaires")
    args = parser.parse_args()
    base = revision()
    report = renvois(measure.ROOT, read_alerts(args.dakota_directory))
    flagged = {item["article_id"] for item in report["signalements"]}
    manifest, source = measure.load_corpus(measure.ROOT)
    records = measure.get_contributions(measure.ROOT, "simplify", source)
    families = inventory(source, records, flagged)
    simulate(source, records, families, flagged=flagged)
    members = [r for f in families for r in f["members"]]
    result = dict(base=base, source_date=manifest["as_of"], flagged_excluded=len(flagged),
                  articles=len({r["article_id"] for r in members}), lots=len({r["lot"] for r in members}),
                  chapters=len({chapter(r) for r in members}), net_words=sum(f["net_words"] for f in families),
                  advisory_only=True, families=families)
    if args.measure:
        result["a4"] = trial(manifest, source, records, families, flagged=flagged)
    if revision() != base:
        raise ValueError("La base a avancé. Relancer sur la nouvelle révision.")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
