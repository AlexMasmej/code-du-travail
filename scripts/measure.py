#!/usr/bin/env python3
"""Compose the coded manuscript and report physical A4 pages and reviewed coverage."""
import argparse
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

from lxml import html
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import BaseDocTemplate, Frame, LongTable, PageTemplate, Paragraph, TableStyle

ROOT = Path(__file__).resolve().parents[1]
PAGE_GOAL = 1_000
# Article versions whose external references were checked against the JO (docs/evaluation.md#v1).
JO_REFERENCES = {
    "LEGIARTI000040477365": "annexe-i",
    "LEGIARTI000023018851": "annexe-ii",
    "LEGIARTI000032980606": "r4453-3",
    "LEGIARTI000043948605": "r4453-4",
}
MARGIN = 22 * mm
WIDTH, HEIGHT = A4
BODY_WIDTH = WIDTH - 2 * MARGIN
pdfmetrics.registerFont(TTFont("Manuscrit", str(Path(__file__).parent / "fonts/DejaVuSerif.ttf")))
BODY = ParagraphStyle("Texte", fontName="Manuscrit", fontSize=11, leading=15, spaceAfter=5,
                      splitLongWords=1, allowWidows=0, textColor=colors.HexColor("#172024"))
HEADING = ParagraphStyle("Subdivision", parent=BODY, fontName="Helvetica-Bold", fontSize=11,
                         spaceBefore=8, spaceAfter=4, keepWithNext=True)
REF = ParagraphStyle("Référence", parent=HEADING, fontSize=10, spaceBefore=6, spaceAfter=2)
CELL = ParagraphStyle("Cellule", parent=BODY, spaceAfter=0, leading=14)


class PrintedParagraph(Paragraph):
    def draw(self):
        super().draw()
        self.canv._manuscript_lines = getattr(self.canv, "_manuscript_lines", 0) + len(self.blPara.lines)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def get_contributions(root, mission, unit_ids):
    records = {}
    for path in sorted((root / "contributions" / mission).glob("*.json")):
        record = read_json(path)
        if record["unit"] != path.stem or path.stem not in unit_ids or record["mission"] != mission:
            raise ValueError(f"Contribution sans lot correspondant : {path}")
        records[path.stem] = record
    return records


def load_corpus(root):
    manifest = read_json(root / "corpus/manifest.json")
    units = read_json(root / "corpus/units.json")
    source, seen = {}, set()
    for unit in units:
        key = unit["id"]
        articles = read_json(root / "corpus/articles" / f"{key}.json")
        ids = [a["id"] for a in articles]
        if (key in source or not ids or ids != unit["article_ids"] or len(ids) != len(set(ids))
                or seen.intersection(ids)):
            raise ValueError(f"Inventaire d'articles incohérent : {key}")
        seen.update(ids)
        source[key] = articles
    if not seen or len(seen) != manifest["article_count"] or len(units) != manifest["unit_count"]:
        raise ValueError("Inventaire et manifeste discordants")
    return manifest, source


def markup(node):
    """Whitelisted inline semantics. No external resource is fetched or embedded."""
    if not isinstance(node.tag, str):
        return ""
    if node.tag in {"script", "style"}:
        return ""
    if node.tag == "img":
        return escape(node.get("alt", "").strip()) or "[Illustration dans la source]"
    if node.tag == "br":
        return "<br/>"
    content = escape(node.text or "") + "".join(markup(c) + escape(c.tail or "") for c in node)
    tag = {"sup": "super", "sub": "sub"}.get(node.tag)
    return f"<{tag}>{content}</{tag}>" if tag and content.strip() else content


def table_flow(table):
    """Print ordinary grids; serialize wider grids and rowspans with their coordinates."""
    rows = [r for r in table.xpath(".//tr") if next(r.iterancestors("table"), None) is table]
    grid, occupied, cols = [], set(), 0
    for y, row in enumerate(rows):
        cells, x = [], 0
        for cell in row.xpath("./td|./th"):
            while (y, x) in occupied:
                x += 1
            sx = max(1, int(cell.get("colspan", "1")))
            sy = max(1, int(cell.get("rowspan", "1")))
            # Line breaks retain separate paragraphs in the same cell.
            parts = [markup(c) for c in cell] if not (cell.text or "").strip() and all(
                c.tag in {"p", "div"} and not (c.tail or "").strip() for c in cell
            ) else [markup(cell)]
            value = "<br/>".join(p for p in parts if p.strip())
            cells.append((x, sx, sy, value))
            for dy in range(1, sy):
                occupied.update((y + dy, col) for col in range(x, x + sx))
            x += sx
        grid.append(cells)
        cols = max(cols, x)
    for caption in table.xpath("./caption"):
        yield PrintedParagraph(markup(caption), HEADING)
    if not cols:
        yield PrintedParagraph(markup(table), BODY)
        return
    if cols <= 5 and all(sx == sy == 1 for row in grid for _, sx, sy, _ in row):
        values = [[PrintedParagraph(value or " ", CELL) for _, _, _, value in row] for row in grid]
        for row in values:
            row.extend([""] * (cols - len(row)))
        yield LongTable(values, colWidths=[BODY_WIDTH / cols] * cols, splitInRow=1,
                        style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                          ("GRID", (0, 0), (-1, -1), .35, colors.lightgrey)]))
        return
    for y, row in enumerate(grid, 1):
        entries = []
        for x, sx, sy, value in row:
            label = f"C{x + 1}" if sx == 1 else f"C{x + 1}–{x + sx}"
            if sy > 1:
                label += f", L{y}–{y + sy - 1}"
            entries.append(f"{label} · {value or '—'}")
        if entries:
            yield PrintedParagraph(f"Ligne {y} &nbsp; " + " &nbsp; | &nbsp; ".join(entries), BODY)


def meaningful(fragment):
    return bool(re.sub(r"<[^>]+>", "", fragment).strip())


def html_flow(node):
    if not isinstance(node.tag, str) or node.tag in {"script", "style"}:
        return
    if node.tag == "table":
        yield from table_flow(node)
        return
    blocks = {"p", "div", "table", "li", "ol", "ul", "section", "blockquote", "center"}
    buf = escape(node.text or "")
    for child in node:
        if child.tag in blocks:
            if meaningful(buf):
                yield PrintedParagraph(buf, BODY)
            buf = ""
            yield from html_flow(child)
        else:
            buf += markup(child)
        buf += escape(child.tail or "")
    if meaningful(buf):
        yield PrintedParagraph(buf, BODY)


def body_flow(article):
    if article.get("text_html"):
        yield from html_flow(html.fragment_fromstring(article["text_html"], create_parent="div"))
    else:
        yield from plain_flow(article["text"])


def plain_flow(text):
    for line in text.splitlines():
        if line.strip():
            yield PrintedParagraph(escape(line), BODY)


def notes_flow(article, incorporated):
    # Keep the note unless its effects have been incorporated in the accepted wording.
    if not incorporated and str(article.get("note") or "").strip():
        yield PrintedParagraph(f"Note de la source · {escape(article['number'])}", REF)
        if article.get("note_html"):
            yield from html_flow(html.fragment_fromstring(article["note_html"], create_parent="div"))
        else:
            yield from plain_flow(article["note"])
    if article.get("requires_facsimile"):
        anchor = JO_REFERENCES.get(article.get("id"))
        if anchor:
            url = f"https://www.codedutravail.tech/v1/#{anchor}"
            yield PrintedParagraph(f'Pièce externe · <a href="{url}"><u>JO, fac-similé et textes applicables · codedutravail.tech/v1/</u></a>', BODY)
        else:
            yield PrintedParagraph("Pièce externe · Vérifier le fac-similé du Journal officiel cité par cet article.", BODY)


def groups(articles, record):
    if record is None:
        return [([a], None, set()) for a in articles]
    sections = record["sections"]
    ids = [article_id for section in sections for article_id in section["article_ids"]]
    if ids != [a["id"] for a in articles]:
        raise ValueError(f"Couverture incomplète, répétée ou désordonnée : {record['unit']}")
    start, result = 0, []
    for section in sections:
        end = start + len(section["article_ids"])
        if start == end or not section["text"].strip():
            raise ValueError(f"Section vide : {record['unit']}")
        covered = articles[start:end]
        incorporated = set(section.get("incorporated_note_ids", []))
        available = {a["id"] for a in covered if str(a.get("note") or "").strip()}
        if not incorporated.issubset(available):
            raise ValueError(f"Note incorporée sans source dans la section : {record['unit']}")
        result.append((covered, section["text"], incorporated))
        start = end
    return result


def manuscript_flow(source, rewrites):
    previous = []
    for unit, articles in source.items():
        for covered, draft, incorporated in groups(articles, rewrites.get(unit)):
            # When a rewrite spans subdivisions, its own wording must retain their scope.
            paths = [list(a.get("path", [])) for a in covered]
            path = list(os.path.commonprefix(paths))
            shared = len(os.path.commonprefix([previous, path]))
            if path[shared:]:
                yield PrintedParagraph(escape(" / ".join(path[shared:])), HEADING)
            previous = path
            first, last = covered[0]["number"], covered[-1]["number"]
            label = "Article " + first if len(covered) == 1 else f"Articles {first} à {last}"
            yield PrintedParagraph(escape(label), REF)
            yield from body_flow(covered[0]) if draft is None else plain_flow(draft)
            for article in covered:
                yield from notes_flow(article, article["id"] in incorporated)


def render_pdf(path, source, rewrites, date, incomplete):
    def margins(canvas, doc):
        canvas.setFillColor(colors.HexColor("#263d48"))
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(MARGIN, HEIGHT - 13 * mm, "CODE DU TRAVAIL 2.0")
        canvas.setFont("Helvetica", 9)
        canvas.drawRightString(WIDTH - MARGIN, HEIGHT - 13 * mm, "MANUSCRIT EXPÉRIMENTAL")
        canvas.setStrokeColor(colors.HexColor("#aebbc1"))
        canvas.line(MARGIN, HEIGHT - 16 * mm, WIDTH - MARGIN, HEIGHT - 16 * mm)
        footer = f"Source au {date}  |  Projet indépendant"
        if incomplete:
            footer += "  |  Périmètre documentaire incomplet"
        canvas.drawString(MARGIN, 12 * mm, footer)
        canvas.drawRightString(WIDTH - MARGIN, 12 * mm, str(doc.page))

    doc = BaseDocTemplate(str(path), pagesize=A4, title="Code du travail 2.0 — Manuscrit expérimental",
                          author="Code du travail 2.0", pageCompression=1, invariant=True)
    frame = Frame(MARGIN, MARGIN, BODY_WIDTH, HEIGHT - 2 * MARGIN, leftPadding=0, rightPadding=0,
                  topPadding=0, bottomPadding=0, id="Manuscrit")
    doc.addPageTemplates(PageTemplate("A4", [frame], onPage=margins))
    doc.build(list(manuscript_flow(source, rewrites)))
    return doc.page, doc.canv._manuscript_lines


def build(root, output, *, source_commit=None, generated_at=None):
    if source_commit is not None and not re.fullmatch(r"[a-f0-9]{40}", source_commit):
        raise ValueError("Révision de publication invalide")
    manifest, source = load_corpus(root)
    rewrites = get_contributions(root, "simplify", source)
    audits = get_contributions(root, "red-team", source)
    date = manifest["as_of"]
    findings = [f for record in audits.values() for f in record["findings"]]
    covered = sum(len(source[unit]) for unit in rewrites)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        dest = Path(temp)
        manuscript = dest / "manuscrit.pdf"
        full_scope = manifest.get("full_scope_verified") is True
        pages, lines = render_pdf(manuscript, source, rewrites, date, not full_scope)
        baseline, source_lines = render_pdf(dest / "source.pdf", source, {}, date, not full_scope) if rewrites else (pages, lines)
        metrics = {
            "source_date": date, "source_articles": manifest["article_count"], "covered_articles": covered,
            "fixed_findings": sum(len(set(r.get("addresses", []))) for r in rewrites.values()),
            "lines_saved": source_lines - lines, "source_lines": source_lines, "manuscript_lines": lines,
            "baseline_pages": baseline, "manuscript_pages": pages, "page_goal": PAGE_GOAL,
            "external_references_verified": len(set(manifest.get("external_facsimile_articles", ())) & JO_REFERENCES.keys()),
            "full_scope_verified": full_scope,
            "goal_met": full_scope and covered == manifest["article_count"] and 0 < pages <= PAGE_GOAL,
            "audited_units": len(audits), "confirmed_findings": len(findings), "rejected_findings": None,
            "source_findings": sum(f["target"] == "source" for f in findings),
            "draft_findings": sum(f["target"] == "draft" for f in findings),
            "policy_questions": sum(f["disposition"] == "arbitrage-requis" for f in findings),
            "manuscript_url": "data/manuscrit.pdf",
        }
        if source_commit is not None:
            metrics["source_commit"] = source_commit
            metrics["generated_at"] = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        (dest / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manuscript.replace(output / manuscript.name)
        (dest / "metrics.json").replace(output / "metrics.json")
    return metrics


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--source-commit", help="Commit exact du corpus et de l’outillage publiés")
    args = parser.parse_args()
    checked_out = subprocess.check_output(
        ["git", "-C", str(args.root), "rev-parse", "--verify", "HEAD"], text=True).strip()
    if args.source_commit and args.source_commit != checked_out:
        parser.error("La révision annoncée ne correspond pas au commit extrait")
    commit = args.source_commit or checked_out
    print(json.dumps(build(args.root, args.output or args.root / "dist/data", source_commit=commit), ensure_ascii=False))
