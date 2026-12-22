"""Épreuve autonome des notes communes. Ne remplace jamais le manuscrit de référence."""
import argparse
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate

import cross_chapter as cross
import measure as m


def reading_copy(dest, source, records, families, base, date, incomplete):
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

    class Heading(m.PrintedParagraph):
        def draw(self):
            if self.number in pages:
                raise ValueError("Note de référence ambiguë")
            self.canv.bookmarkHorizontal(anchors[self.number], 0, self.height)
            pages[self.number] = self.canv.getPageNumber()
            super().draw()

    class Pointer(m.PrintedParagraph):
        def draw(self):
            number = self.number
            to, _ = targets[number]
            page = pages[to]
            visible = f"Pour {number}, lire la note sous {to}, p. {page}."
            link = m.PrintedParagraph(
                f'<a href="#{anchors[to]}" color="#125B74"><u>{escape(visible)}</u></a>', m.BODY)
            _, height = link.wrap(m.BODY_WIDTH, self.height)
            if height != self.height or len(link.blPara.lines) != 1 or number in links:
                raise ValueError("Renvoi de note non vérifiable")
            link.drawOn(self.canv, 0, 0)
            links[number] = page

    def paragraphs():
        flow = iter(m.manuscript_flow(source, records))
        prefix = "Note de la source · "
        for item in flow:
            text = item.getPlainText() if isinstance(item, m.PrintedParagraph) else ""
            number = text.removeprefix(prefix) if text.startswith(prefix) else ""
            if number in anchors:
                item = Heading(escape(text) + "   |   À lire dans le contexte de chaque article concerné.", m.REF)
                item.number = number
            yield item
            if number in targets:
                pointer = next(flow)
                if (not isinstance(pointer, m.PrintedParagraph)
                        or pointer.getPlainText() != targets[number][1]):
                    raise ValueError("Le repère ne suit pas la rubrique attendue")
                item = Pointer(escape(targets[number][1]), m.BODY)
                item.number = number
                yield item

    def margins(canvas, doc):
        x, y = m.MARGIN, m.HEIGHT - 13 * mm
        canvas.setFillColor(colors.HexColor("#263d48"))
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(x, y, "CODE DU TRAVAIL 2.0   /   V2")
        canvas.setFont("Helvetica", 9)
        canvas.drawRightString(m.WIDTH - x, y, "ÉPREUVE DE LECTURE   /   NOTES COMMUNES")
        canvas.setStrokeColor(colors.HexColor("#aebbc1"))
        canvas.line(x, m.HEIGHT - 16 * mm, m.WIDTH - x, m.HEIGHT - 16 * mm)
        footer = f"Source au {date}  |  Essai {base[:8]}  |  Projet indépendant"
        if incomplete:
            footer += "  |  Périmètre documentaire incomplet"
        canvas.drawString(x, 12 * mm, footer)
        canvas.drawRightString(m.WIDTH - x, 12 * mm, str(doc.page))

    doc = BaseDocTemplate(dest, pagesize=m.A4, title="Code du travail 2.0 — V2 · Épreuve des notes communes",
                          author="Code du travail 2.0", pageCompression=1, invariant=True)
    frame = Frame(m.MARGIN, m.MARGIN, m.BODY_WIDTH, m.HEIGHT - 2 * m.MARGIN,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0, id="Manuscrit")
    doc.addPageTemplates(PageTemplate("A4", [frame], onPage=margins))
    doc.build(list(paragraphs()))
    if pages.keys() != anchors.keys() or links.keys() != targets.keys():
        raise ValueError("Une note manque dans le rendu")
    return doc.page, doc.canv._manuscript_lines, len(pages), len(links)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dakota-directory", type=Path, required=True)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    base = cross.revision()
    dest = args.output.resolve()
    if dest.suffix.lower() != ".pdf" or dest.is_relative_to(m.ROOT.resolve()):
        parser.error("Indiquer un nouveau PDF hors du dépôt.")
    report = cross.renvois(m.ROOT, cross.read_alerts(args.dakota_directory))
    flagged = {item["article_id"] for item in report["signalements"]}
    manifest, source = m.load_corpus(m.ROOT)
    records = m.get_contributions(m.ROOT, "simplify", source)
    notes = [f for f in cross.inventory(source, records, flagged) if f["kind"] == "note"]
    src, drafts = cross.simulate(source, records, notes, flagged=flagged)
    if drafts != records:
        raise ValueError("Changement imprévu de la rédaction")
    buf = BytesIO()
    result = reading_copy(buf, src, drafts, notes, base, manifest["as_of"], not manifest["full_scope_verified"])
    if cross.revision() != base:
        raise ValueError("Révision modifiée en cours de composition")
    with dest.open("xb") as out:
        out.write(buf.getbuffer())
    print(base, "pages, lignes, notes communes, liens", *result)


if __name__ == "__main__":
    main()
