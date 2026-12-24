import argparse
import os
from collections import Counter

import docx
import pymupdf
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from pdf2docx.common import constants
from pdf2docx.font.Fonts import Fonts
from pdf2docx.page.RawPageFactory import RawPageFactory
from pdf2docx.page.RawPageFitz import RawPageFitz

import glyph_text
import rtl_page
import scan_content
import scan_to_page
import writing_order
from fixed_page import (
    Writer, family, pages_with_fixed_place, without_doubled_signs, without_tag, write_fixed_page,
)
from long_docx import Pages
from upright import make_upright
from user_error import run

# Marks a space that is not in the PDF, but follows from the gap between two words
SYNTHETIC = 512
SAME_LOOK = ("size", "flags", "font", "color", "alpha")


def join_words(line):
    """
    A space that MuPDF adds between two words, or that the PDF takes from another font, is a
    span of its own, and pdf2docx drops those. This joins them with the text before them.
    """
    spans = []
    for span in line["spans"]:
        last = spans[-1] if spans else None
        blank = all(char["c"].isspace() for char in span["chars"])
        same_look = last and all(last[key] == span[key] for key in SAME_LOOK) and (
            last["char_flags"] | SYNTHETIC == span["char_flags"] | SYNTHETIC
        )
        if last and (same_look or blank):
            last["chars"] += span["chars"]
            last["bbox"] = tuple(pymupdf.Rect(last["bbox"]) | pymupdf.Rect(span["bbox"]))
        else:
            spans.append(span)
    for span in spans:
        span["chars"] = without_doubled_signs(span["chars"])
    line["spans"] = spans


class PageWithSpaces(RawPageFitz):
    mirrored = False  # Whether the page that was read last runs from right to left

    def _preprocess_text(self, **settings):
        blocks = super()._preprocess_text(**settings)
        PageWithSpaces.mirrored = writing_order.right_to_left(blocks)
        writing_order.mend(blocks, self.page_engine, pymupdf.TEXT_MEDIABOX_CLIP | pymupdf.TEXT_CID_FOR_UNKNOWN_UNICODE)
        for block in blocks:
            for line in block.get("lines", []):
                join_words(line)
        return blocks

    def extract_raw_dict(self, **settings):
        raw = super().extract_raw_dict(**settings)
        if raw and PageWithSpaces.mirrored:
            rtl_page.mirror(raw)
        return raw


# pdf2docx has no setting for the class that reads a page
RawPageFactory.MAP["PYMUPDF"] = PageWithSpaces


# Full stops and question marks of Arabic, Urdu and Burmese also end a paragraph
constants.SENTENCE_END_PUNC += "\u061f\u06d4\u104b"

# pdf2docx cuts names at the first dash
Fonts._normalized_font_name = staticmethod(lambda name: without_tag(name).split("-")[0])
read_family_name = Fonts.get_font_family_name


def known_family_name(font):
    """Fonts in PDFs made on a Mac have no name inside. pdf2docx then takes the name in the PDF if this fails."""
    name = read_family_name(font)
    if not name.strip():
        raise ValueError("font without a name")
    return name


Fonts.get_font_family_name = staticmethod(known_family_name)


def same_place(a, b):
    return all(abs(x - y) < 1 for x, y in zip(a, b))


def place_hidden_pictures(doc):
    """
    pdf2docx only finds pictures that a page lists as images. PDFs made from Word can draw them
    as patterns instead, so this puts such pictures below them as normal images.
    """
    for page in doc:
        listed = [rect for image in page.get_images(full=True) for rect in page.get_image_rects(image)]
        for block in page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
            rect = pymupdf.Rect(block["bbox"]) if block["type"] == 1 else pymupdf.Rect()
            if rect.is_empty or any(same_place(rect, other) for other in listed):
                continue
            a, b, c, d, *_ = block["transform"]
            if a > 0 and d > 0 and abs(b) < 0.01 and abs(c) < 0.01:
                page.insert_image(rect, stream=block["image"], mask=block.get("mask"), keep_proportion=False, overlay=False)
            else:
                page.insert_image(rect, pixmap=page.get_pixmap(clip=rect, dpi=200), overlay=False)


def is_light(rgb):
    red, green, blue = rgb
    return 0.299 * red + 0.587 * green + 0.114 * blue > 200


def light_texts(doc):
    """The words of light text on a dark area, with the color of that area."""
    found = {}
    for page in doc:
        fills = [(d["rect"], d["fill"]) for d in page.get_drawings() if d.get("fill")]
        if not fills:
            continue
        for block in page.get_text("dict", flags=0)["blocks"]:
            for span in (span for line in block["lines"] for span in line["spans"]):
                if not is_light(pymupdf.sRGB_to_rgb(span["color"])):
                    continue
                box = pymupdf.Rect(span["bbox"])
                middle = (box.tl + box.br) / 2
                under = [fill for rect, fill in fills if middle in rect]
                if under:
                    fill = tuple(round(value * 255) for value in under[-1])
                    if not is_light(fill):
                        found.update((word, "%02X%02X%02X" % fill) for word in span["text"].split())
    return found


def let_rows_grow(document):
    """Rows of a fixed height cut off text when Word needs a little more room than the PDF."""
    for row in document.element.body.iter(qn("w:tr")):
        height = row.find(qn("w:trPr") + "/" + qn("w:trHeight"))
        if height is not None and any((text.text or "").strip() for text in row.iter(qn("w:t"))):
            height.set(qn("w:hRule"), "atLeast")


def join_columns(document):
    """
    pdf2docx starts the second column with a section of its own. Many apps start a new page there,
    so both columns become one section, with a column break between them.
    """
    ends = list(document.element.body.iter(qn("w:sectPr")))
    for first, second in zip(ends, ends[1:]):
        kind = second.find(qn("w:type"))
        paragraph = first.getparent().getparent()
        if kind is None or kind.get(qn("w:val")) != "nextColumn" or paragraph.tag != qn("w:p"):
            continue
        before = first.find(qn("w:type"))
        if before is None:
            second.remove(kind)
        else:
            kind.set(qn("w:val"), before.get(qn("w:val")))
        first.getparent().remove(first)
        run, end = OxmlElement("w:r"), OxmlElement("w:br")
        end.set(qn("w:type"), "column")
        run.append(end)
        following = paragraph.getnext()
        if following.tag == qn("w:p"):
            following.insert(1 if following.pPr is not None else 0, run)
        else:
            paragraph.append(run)


def flatten_section_ends(document):
    """The empty paragraph that ends a section takes a line that the PDF does not have."""
    body = document.element.body
    for paragraph in body.findall(qn("w:p")):
        empty = not any(True for _ in paragraph.iter(qn("w:t"), qn("w:drawing")))
        breaks = any(True for _ in paragraph.iter(qn("w:br")))
        if empty and (breaks or paragraph.find(qn("w:pPr") + "/" + qn("w:sectPr")) is not None or paragraph.pPr is None):
            look = docx.text.paragraph.Paragraph(paragraph, document).paragraph_format
            look.space_before = look.space_after = Pt(0)
            look.line_spacing = Pt(1)


def name_fonts(document):
    """PDFs write "TimesNewRomanPSMT" for a font that Word only finds as "Times New Roman"."""
    for fonts in document.element.body.iter(qn("w:rFonts")):
        for key, value in fonts.attrib.items():
            if not key.endswith("Theme") and key != qn("w:hint"):
                fonts.set(key, family(value, key == qn("w:eastAsia")))


def leave_room_below(document):
    """
    Each page of the PDF starts a page of its own in Word. A small bottom margin then changes nothing
    to see, but a line that Word sets a little taller no longer pushes the last lines to an extra page.
    """
    for section in document.sections:
        section.bottom_margin = min(section.bottom_margin, Pt(12))
        section.footer_distance = min(section.footer_distance, Pt(8))


def shade_light_texts(document, fills):
    """
    pdf2docx can lose the dark area behind light text, which leaves white text on white paper.
    The paragraph then gets the color of that area.
    """
    for element in document.element.body.iter(qn("w:p")):
        if any(cell.find(qn("w:tcPr") + "/" + qn("w:shd")) is not None for cell in element.iterancestors(qn("w:tc"))):
            continue
        paragraph = docx.text.paragraph.Paragraph(element, document)
        runs = [run for run in paragraph.runs if run.text.strip()]
        if not runs or not all(run.font.color.rgb and is_light(run.font.color.rgb) for run in runs):
            continue
        fill = next((fills[word] for run in runs for word in run.text.split() if word in fills), None)
        properties = element.get_or_add_pPr()
        if fill and properties.find(qn("w:shd")) is None:
            shade = OxmlElement("w:shd")
            for key, value in (("val", "clear"), ("color", "auto"), ("fill", fill)):
                shade.set(qn("w:" + key), value)
            properties.insert_element_before(
                shade, "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct",
                "w:topLinePunct", "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd", "w:snapToGrid",
                "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents", "w:suppressOverlap", "w:jc",
                "w:textDirection", "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle",
                "w:rPr", "w:sectPr", "w:pPrChange",
            )


# The order that the standard gives, which pdf2docx does not always keep
ORDER = {
    "rPr": "rStyle rFonts b bCs i iCs caps smallCaps strike dstrike outline shadow emboss imprint noProof snapToGrid vanish "
    "webHidden color spacing w kern position sz szCs highlight u effect bdr shd fitText vertAlign rtl cs em lang eastAsianLayout "
    "specVanish oMath",
    "pPr": "pStyle keepNext keepLines pageBreakBefore framePr widowControl numPr suppressLineNumbers pBdr shd tabs "
    "suppressAutoHyphens kinsoku wordWrap overflowPunct topLinePunct autoSpaceDE autoSpaceDN bidi adjustRightInd "
    "snapToGrid spacing ind contextualSpacing mirrorIndents suppressOverlap jc textDirection textAlignment "
    "textboxTightWrap outlineLvl divId cnfStyle rPr sectPr pPrChange",
    "tblPr": "tblStyle tblpPr tblOverlap bidiVisual tblStyleRowBandSize tblStyleColBandSize tblW jc tblCellSpacing "
    "tblInd tblBorders shd tblLayout tblCellMar tblLook tblCaption tblDescription tblPrChange",
    "tcPr": "cnfStyle tcW gridSpan hMerge vMerge tcBorders shd noWrap tcMar textDirection tcFitText vAlign hideMark",
    "tcBorders": "top start left bottom end right insideH insideV tl2br tr2bl",
}


def tidy(document):
    """Word may call a file damaged when its parts stand in another order or miss a value."""
    body = document.element.body
    for name, order in ORDER.items():
        places = {qn("w:" + key): place for place, key in enumerate(order.split())}
        for parent in body.iter(qn("w:" + name)):
            children = sorted(parent, key=lambda child: places.get(child.tag, len(places)))
            if children != list(parent):
                parent[:] = children
    for cell in body.iter(qn("w:tcPr")):
        for repeated in cell.findall(qn("w:tcMar"))[:-1]:
            cell.remove(repeated)
    for link in list(body.iter(qn("w:hyperlink"))):
        # Apps leave out the text of a link that stands inside a run
        if link.getparent().tag == qn("w:r"):
            link.getparent().addnext(link)
    for shade in body.iter(qn("w:shd")):
        if shade.get(qn("w:val")) is None:
            shade.set(qn("w:val"), "clear")
    for element in body.iter():
        for key in (qn("w:color"), qn("w:fill")):
            value = element.get(key)
            if value and value.startswith("#"):
                element.set(key, value[1:])


def highlight(document, colors):
    """Mark the words that `scan_to_page` gave a colour of their own, and give them the colour of the text beside them."""
    marked = {"%06X" % color: "%06X" % (color ^ 1) for color in colors}
    for color in document.element.body.iter(qn("w:color")) if marked else ():
        value = (color.get(qn("w:val")) or "").lstrip("#").upper()
        if value in marked and color.getparent().tag == qn("w:rPr"):
            light = sum(bytes.fromhex(marked[value])) > 3 * 140  # Not readable on yellow
            color.set(qn("w:val"), "000000" if light else marked[value])
            mark = OxmlElement("w:highlight")
            mark.set(qn("w:val"), "yellow")
            color.getparent().append(mark)


def convert_pdf_to_docx(input_path, output_path, start_page=0, end_page=None):
    with pymupdf.open(input_path) as doc:
        doc, letters = glyph_text.mended(doc)
        problem = writing_order.problem_of(doc, doc.pages(start_page, end_page), letters.changed)
        if letters.unsure:
            problem = "letters"
        scans, doubtful = scan_content.read_scans(doc, scan_to_page.read, searchable=True), Counter()
        for number, scan in scans.items():
            if scan:
                doubtful += scan_to_page.write(doc, number, scan)
        fixed = pages_with_fixed_place(doc.pages(start_page, end_page))
        flowing = [number for number in range(*slice(start_page, end_page).indices(len(doc))) if number not in fixed]
        # pdf2docx misplaces shapes on rotated pages, and silently drops text that runs
        # downwards or upside down, so it gets the pages upright.
        make_upright(doc)
        document = docx.Document()
        writer = Writer(document, len(fixed))
        places = {number: place for place, number in enumerate(flowing)}
        rest_path = output_path + ".rest.pdf"
        with pymupdf.open() as rest:
            rest.insert_pdf(doc)
            rest.select(flowing or [0])
            place_hidden_pictures(rest)
            fills = light_texts(rest) if flowing else {}
            rest.save(rest_path)
        try:
            with Pages(rest_path) as pages:
                body = document.element.body
                for number in sorted(fixed | set(flowing)):
                    before = max(len(body) - 1, 0)
                    PageWithSpaces.mirrored = False
                    if number in fixed:
                        write_fixed_page(writer, doc, number)
                        rtl_page.finish_fixed(list(body)[before:-1])
                    else:
                        pages.write(places[number], document)
                        rtl_page.finish(document, list(body)[before:-1], PageWithSpaces.mirrored)
        finally:
            os.remove(rest_path)
    let_rows_grow(document)
    name_fonts(document)
    join_columns(document)
    flatten_section_ends(document)
    leave_room_below(document)
    shade_light_texts(document, fills)
    highlight(document, [*doubtful, *writing_order.DOUBTFUL_COLORS])
    tidy(document)
    document.save(output_path)
    if problem:
        print(f"NOTICE: text={problem}")
    if scans:
        unread = sum(scan is None for scan in scans.values())
        print(f"NOTICE: scanned={len(scans)} unread={unread} doubtful={doubtful.total()}")


def main():
    parser = argparse.ArgumentParser(description="Smallpdf-grade PDF to Word (True Editable DOCX)")
    parser.add_argument("input", help="Path to input PDF")
    parser.add_argument("output", help="Path to output DOCX")
    args = parser.parse_args()

    convert_pdf_to_docx(args.input, args.output)
    print("SUCCESS")


if __name__ == "__main__":
    run(main)
