#!/usr/bin/env python3
"""Audit reference signals or prepare and score blinded, paired review packets."""
import argparse
import hashlib
import hmac
import json
import random
import re
import secrets
import subprocess
import tempfile
from difflib import SequenceMatcher
from io import BytesIO
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from lxml import html
import measure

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


def reading_copy(dest, source, records, families, base, date, incomplete):
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate
    from xml.sax.saxutils import escape

    anchors, targets = {}, {}
    for family in families:
        if family["kind"] != "note":
            raise ValueError("Seules les notes sont admises dans cette épreuve.")
        first, *others = family["members"]
        anchor = first["number"]
        anchors[anchor] = first["article_id"]
        for member in others:
            targets[member["number"]] = anchor, family["pointer"]
    if not anchors or len(targets) != sum(len(f["members"]) - 1 for f in families):
        raise ValueError("Repères absents ou répétés")

    # Read the page at draw time. A note always refers back to an earlier
    # heading. Both the placeholder and the final link must fit on one line.
    pages, links = {}, {}

    class Heading(measure.PrintedParagraph):
        def draw(self):
            if self.number in pages:
                raise ValueError("Note de référence ambiguë")
            self.canv.bookmarkHorizontal(anchors[self.number], 0, self.height)
            pages[self.number] = self.canv.getPageNumber()
            super().draw()

    class Pointer(measure.PrintedParagraph):
        def draw(self):
            number = self.number
            to, _ = targets[number]
            page = pages[to]
            visible = f"Pour {number}, lire la note sous {to}, p. {page}."
            link = measure.PrintedParagraph(
                f'<a href="#{anchors[to]}" color="#125B74"><u>{escape(visible)}</u></a>', measure.BODY)
            _, height = link.wrap(measure.BODY_WIDTH, self.height)
            if height != self.height or len(link.blPara.lines) != 1 or number in links:
                raise ValueError("Renvoi de note non vérifiable")
            link.drawOn(self.canv, 0, 0)
            links[number] = page

    def paragraphs():
        flow = iter(measure.manuscript_flow(source, records))
        prefix = "Note de la source · "
        for item in flow:
            text = item.getPlainText() if isinstance(item, measure.PrintedParagraph) else ""
            number = text.removeprefix(prefix) if text.startswith(prefix) else ""
            if number in anchors:
                item = Heading(escape(text) + "   |   À lire dans le contexte de chaque article concerné.", measure.REF)
                item.number = number
            yield item
            if number in targets:
                pointer = next(flow)
                if (not isinstance(pointer, measure.PrintedParagraph)
                        or pointer.getPlainText() != targets[number][1]):
                    raise ValueError("Le repère ne suit pas la rubrique attendue")
                item = Pointer(escape(targets[number][1]), measure.BODY)
                item.number = number
                yield item

    def margins(canvas, doc):
        x, y = measure.MARGIN, measure.HEIGHT - 13 * mm
        canvas.setFillColor(colors.HexColor("#263d48"))
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(x, y, "CODE DU TRAVAIL 2.0   /   V2")
        canvas.setFont("Helvetica", 9)
        canvas.drawRightString(measure.WIDTH - x, y, "ÉPREUVE DE LECTURE   /   NOTES COMMUNES")
        canvas.setStrokeColor(colors.HexColor("#aebbc1"))
        canvas.line(x, measure.HEIGHT - 16 * mm, measure.WIDTH - x, measure.HEIGHT - 16 * mm)
        footer = f"Source au {date}  |  Essai {base[:8]}  |  Projet indépendant"
        if incomplete:
            footer += "  |  Périmètre documentaire incomplet"
        canvas.drawString(x, 12 * mm, footer)
        canvas.drawRightString(measure.WIDTH - x, 12 * mm, str(doc.page))

    doc = BaseDocTemplate(dest, pagesize=measure.A4, title="Code du travail 2.0 — V2 · Épreuve des notes communes",
                          author="Code du travail 2.0", pageCompression=1, invariant=True)
    frame = Frame(measure.MARGIN, measure.MARGIN, measure.BODY_WIDTH, measure.HEIGHT - 2 * measure.MARGIN,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0, id="Manuscrit")
    doc.addPageTemplates(PageTemplate("A4", [frame], onPage=margins))
    doc.build(list(paragraphs()))
    if pages.keys() != anchors.keys() or links.keys() != targets.keys():
        raise ValueError("Une note manque dans le rendu")
    return doc.page, doc.canv._manuscript_lines, len(pages), len(links)


# Lexical signals for reviewers. A shared context is not a legal equivalence.
TOKEN = re.compile(r"[^\W_]+(?:[’'-][^\W_]+)*|\S")
CUES = {
    "champ": (r"\b(?:sauf|hors|lorsque|si|sous réserve|applicables?|exception|dérogation|entreprises?|"
              r"employeurs?|salariés?|personnes?|sociétés?|chapitre|section|alinéa|présent\w*|territori\w*|"
              r"département\w*|région\w*|collectivité\w*|professionnalisation|apprentissage|usage)\b"),
    "seuil": (r"(?<![\w‐‑-])(?!(?:19|20)\d\d\b)\d+(?![\w‐‑°-])|%|€|"
              r"\b(?:moins|plus|supérieur\w*|inférieur\w*|égal\w*|minimum|maximum|euros?|plafond\w*)\b"),
    "date_delai": (r"(?<![\w‐‑-])(?:19|20)\d\d(?![\w‐‑-])|"
                   r"\b(?:janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|"
                   r"décembre|heures?|jours?|semaines?|mois|années?|ans?|délai\w*|avant|après|durée)\b"),
    "polarite": r"\b(?:n['’]|ne\b|pas\b|non\b|ni\b|aucun\w*|sans\b|seul\w*|interdit\w*|doit\b|doivent\b|peut\b|peuvent\b)",
    "renvoi": r"\b(?:articles?|chapitre|section|alinéa|code|décret|loi|ordonnance)\b|\b[LRD]\s*\.?\s*\d|\d+[-‐‑]\d+",
}


def compare_passages(left, right):
    """Align literal tokens. Character offsets are local, zero-based and half-open."""
    texts = (left, right)
    tokens = [list(TOKEN.finditer(text)) for text in texts]
    matcher = SequenceMatcher(None, *[[m[0] for m in row] for row in tokens], autojunk=False)
    common, changes = 0, []
    for op, i, j, k, l in matcher.get_opcodes():
        if op == "equal":
            count = sum(m[0][0].isalnum() for m in tokens[0][i:j])
            if count >= 4:
                common += count
            continue
        change = {}
        context = []
        for label, text, row, a, b in zip(("left", "right"), texts, tokens, (i, k), (j, l)):
            start = row[a].start() if a < len(row) else len(text)
            stop = row[b-1].end() if a < b else start
            snippet = text[row[max(0, a-4)].start():row[min(len(row), b+4)-1].end()]
            change[label] = dict(start=start, stop=stop, exact=text[start:stop], context=snippet)
            context.append(snippet)
        change["signals"] = [key for key, pattern in CUES.items()
                             if any(re.search(pattern, s, re.I) for s in context)]
        if any(re.search(r"\b(?:et|ou)\b", change[side]["exact"], re.I) for side in ("left", "right")):
            change["signals"].append("coordination")
        changes.append(change)
    return common, changes


def variants(source, records, flagged, exact):
    """Compare integrated text in distinct chapters. Never infer clause alignment to the source."""
    articles, rows, sites = locate(source, records, flagged)
    occupied = {(m["article_id"], p) for f in exact if f["kind"] == "block" for m in f["members"]
                for p in range(m["first_line"], m["last_line"] + 1)}
    windows, index = [], defaultdict(list)
    for ref, (_, draft, incorporated) in sorted(rows.items()):
        if incorporated:
            continue
        lines = draft.split("\n")
        spans = [(1, len(lines), draft)]
        if len(lines) > 1:
            spans.extend((i, i, line) for i, line in enumerate(lines, 1))
        for first, last, passage in spans:
            if any((ref, n) in occupied for n in range(first, last + 1)):
                continue
            terms = tuple(m[0] for m in TOKEN.finditer(passage) if m[0][0].isalnum())
            if not 30 <= len(terms) <= 600:
                continue
            rank = articles[ref]["number"][0]
            # Sample only one side of the join. Common boilerplate is not a useful seed.
            for key in sorted({terms[i:i+5] for i in range(0, len(terms)-4, 5)}):
                index[rank, key].append(len(windows))
            windows.append((ref, first, last, passage, terms))

    def member(window):
        ref, first, last, passage, _ = window
        article = articles[ref]
        # Include the entire frozen witness, never guess which paragraphs were rewritten.
        original = article["text"]
        return dict(sites[ref], first_line=first, last_line=last, exact=passage,
                    source=dict(first_line=1, last_line=original.count("\n")+1, exact=original,
                                note=article.get("note") or ""))

    pairs = []
    for i, (ref, _, _, passage, terms) in enumerate(windows):
        rank = articles[ref]["number"][0]
        hits = Counter()
        for key in {terms[p:p+5] for p in range(len(terms)-4)}:
            ids = index.get((rank, key), ())
            if len(ids) <= 40:
                hits.update(ids)
        for j in sorted(hits):
            other, _, _, text, seq = windows[j]
            if (j >= i or hits[j] < 2 or rows[ref][0] == rows[other][0]
                    or chapter(articles[ref]) == chapter(articles[other]) or terms == seq
                    or min(len(terms), len(seq)) * 2 < max(len(terms), len(seq))):
                continue
            common, changes = compare_passages(text, passage)
            if common >= 24 and common * 2 >= max(len(terms), len(seq)):
                pairs.append((-common, j, i, changes))
    selected = []
    for negative, j, i, changes in sorted(pairs):
        slots = {(ref, n) for ref, a, b, _, _ in (windows[j], windows[i]) for n in range(a, b + 1)}
        if slots & occupied:
            continue
        occupied.update(slots)
        selected.append(dict(common_words=-negative, left=member(windows[j]), right=member(windows[i]),
                             differences=changes))
    return selected


def variantes(directory, unit=None):
    base = revision()
    manifest, source = load_corpus(ROOT)
    if unit is not None and unit not in source:
        raise ValueError(f"Lot inconnu : {unit}")
    report = renvois(ROOT, read_alerts(directory))
    flagged = {item["article_id"] for item in report["signalements"]}
    records = get_contributions(ROOT, "simplify", source)
    exact = inventory(source, records, flagged)
    pairs = variants(source, records, flagged, exact)
    if revision() != base:
        raise ValueError("La base a avancé. Relancer sur la nouvelle révision.")
    result = dict(base=base, source_date=manifest["as_of"], flagged_excluded=len(flagged), advisory_only=True)
    if unit is not None:
        # Filter only after both global selections. A paragraph cannot acquire a new partner here.
        pairs = [p for p in pairs if unit in (p["left"]["lot"], p["right"]["lot"])]
        fields = ("lot", "number", "article_id", "first_line", "last_line")
        result["lot"] = unit
        result["exact_groups"] = [
            dict(kind=f["kind"], members=[{k: m[k] for k in fields} for m in f["members"]])
            for f in exact if any(m["lot"] == unit for m in f["members"])
        ]
    result.update(common_words=sum(p["common_words"] for p in pairs), pairs=pairs)
    return result


def reading_queue(source, records, families, previous=None):
    """Rank disjoint reading tasks. Matching hashes only locate earlier observations."""
    articles, by_number, lot_of = {}, defaultdict(list), {}
    for lot, rows in source.items():
        for article in rows:
            ref = article["id"]
            articles[ref] = article
            by_number[article["number"]].append(ref)
            lot_of[ref] = lot
    stamps = {lot: fingerprint([source[lot], records[lot]]) for lot in source}
    prior = {}
    if previous is not None:
        if not isinstance(previous, dict) or previous.get("reading_schema") != 1:
            raise ValueError("Rapport de lecture incompatible")
        for task in previous["reading_queue"]:
            key = task["family_id"]
            if key in prior:
                raise ValueError("Famille répétée dans le rapport précédent")
            prior[key] = task["context_sha256"]
    tasks, waves = [], []
    for index, family in enumerate(families):
        refs, targets = set(), set()
        for member in family["members"]:
            refs.add(member["article_id"])
            refs.update(member["incoming_article_ids"])
            targets.update(member["outgoing"])
        for number in targets:
            refs.update(by_number[number])
        lots = sorted({lot_of[ref] for ref in refs})
        unresolved = sorted(n for n in targets if len(by_number[n]) != 1)
        key = fingerprint([family["kind"], family["rank"], family["exact"],
                           sorted(m["article_id"] for m in family["members"])])
        stamp = fingerprint([family, [(lot, stamps[lot]) for lot in lots], unresolved])
        task = dict(family_id=key, family_index=index, context_sha256=stamp,
                    same_recorded_inputs=prior.get(key) == stamp,
                    kind=family["kind"], net_words=family["net_words"],
                    anchor=family["members"][0]["number"], lots=lots,
                    unresolved_numbers=unresolved, can_publish=False)
        tasks.append(task)
        for wave, occupied in waves:
            if len(wave) < 3 and occupied.isdisjoint(lots):
                break
        else:
            wave, occupied = [], set()
            waves.append((wave, occupied))
        wave.append(index)
        occupied.update(lots)
    return dict(reading_schema=1, reading_queue=tasks, reading_waves=[w for w, _ in waves])


def repetitions(directory, measure_pages=False, preview=None, previous=None):
    """Reuse the pinned reference audit and add a strictly advisory cross-chapter report."""
    base = revision()
    report = renvois(ROOT, read_alerts(directory))
    flagged = {item["article_id"] for item in report["signalements"]}
    manifest, source = load_corpus(ROOT)
    records = get_contributions(ROOT, "simplify", source)
    families = inventory(source, records, flagged)
    members = [r for f in families for r in f["members"]]
    result = dict(base=base, source_date=manifest["as_of"], flagged_excluded=len(flagged),
                  articles=len({r["article_id"] for r in members}), lots=len({r["lot"] for r in members}),
                  chapters=len({chapter(r) for r in members}), net_words=sum(f["net_words"] for f in families),
                  advisory_only=True, families=families)
    prior = None
    if previous is not None:
        prior = json.loads(previous.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    result.update(reading_queue(source, records, families, prior))
    if measure_pages:
        result["a4"] = trial(manifest, source, records, families, flagged=flagged)
    else:
        simulate(source, records, families, flagged=flagged)
    if preview is not None:
        dest = preview.resolve()
        if dest.suffix.lower() != ".pdf" or dest.is_relative_to(ROOT.resolve()):
            raise ValueError("Indiquer un nouveau PDF hors du dépôt.")
        notes = [f for f in families if f["kind"] == "note"]
        src, drafts = simulate(source, records, notes, flagged=flagged)
        if drafts != records:
            raise ValueError("Changement imprévu de la rédaction")
        buf = BytesIO()
        pages, lines, anchors, links = reading_copy(
            buf, src, drafts, notes, base, manifest["as_of"], not manifest["full_scope_verified"])
        result["preview"] = dict(pages=pages, lines=lines, anchors=anchors, links=links,
                                 sha256=hashlib.sha256(buf.getbuffer()).hexdigest())
    if revision() != base:
        raise ValueError("La base a avancé. Relancer sur la nouvelle révision.")
    if preview is not None:
        with dest.open("xb") as out:
            out.write(buf.getbuffer())
    return result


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
    repeat = sub.add_parser("repetitions", help="Mesurer les répétitions exactes entre chapitres")
    repeat.add_argument("directory", type=Path, help="Dossier contenant les deux relevés de renvois")
    repeat.add_argument("--previous", type=Path, help="Comparer les pièces du précédent rapport de lecture")
    repeat.add_argument("--measure", action="store_true", help="Comparer trois compositions A4 complètes")
    repeat.add_argument("--preview", type=Path, help="Épreuve des notes uniquement, nouveau PDF hors du dépôt")
    near = sub.add_parser("variantes", help="Comparer les passages proches entre chapitres, sans réécriture")
    near.add_argument("directory", type=Path, help="Dossier contenant les deux relevés de renvois")
    near.add_argument("--lot", help="Limiter la sélection globale aux paires et groupes exacts touchant ce lot")
    args = parser.parse_args()
    if args.mode == "repetitions":
        print(json.dumps(repetitions(args.directory, args.measure, args.preview, args.previous), ensure_ascii=False, indent=2))
    elif args.mode == "variantes":
        try:
            result = variantes(args.directory, args.lot)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.mode == "draw":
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
