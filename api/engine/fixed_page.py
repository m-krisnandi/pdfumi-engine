"""Pages such as slides, where the place of everything matters: a picture of the page without its text, and the text in boxes on top."""
import io
import re
import unicodedata
from dataclasses import dataclass, field, replace
from xml.sax.saxutils import escape, quoteattr

import numpy as np
import pymupdf
from docx.enum.section import WD_SECTION
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import parse_xml
from docx.shared import Pt
from PIL import Image

import writing_order
from writing_order import RTL

EMU = 12700
DPI = 200
# Long sets of slides get smaller pictures, or they would take longer than a visitor waits
MANY_PAGES, DPI_OF_MANY = 40, 120
# A larger page gets fewer dots per inch, to keep the picture and the memory small
MAX_PIXELS = 7_000_000
NAMESPACES = " ".join(
    f'xmlns:{key}="{uri}"'
    for key, uri in {
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
        "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
        "wps": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
        "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    }.items()
)
BOLD = re.compile(r"bold|black|heavy|semibold|demi|-w[6-9]", re.I)
ITALIC = re.compile(r"italic|oblique", re.I)
CJK = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef\uac00-\ud7af]")
# What Word calls the fonts whose name in a PDF has no spaces
FAMILIES = {
    "meiryoui": "Meiryo UI", "meiryo": "Meiryo", "yugothicui": "Yu Gothic UI", "yugothic": "Yu Gothic",
    "yumincho": "Yu Mincho", "yukyoyoko": "YuKyokasho Yoko", "mspgothic": "MS PGothic", "msgothic": "MS Gothic",
    "msuigothic": "MS UI Gothic", "mspmincho": "MS PMincho", "msmincho": "MS Mincho", "arial": "Arial",
    "timesnewroman": "Times New Roman", "couriernew": "Courier New", "segoeui": "Segoe UI",
    "trebuchetms": "Trebuchet MS", "helvetica": "Arial", "helveticaneue": "Helvetica Neue", "times": "Times New Roman",
    "courier": "Courier New", "hiraginosans": "Hiragino Sans", "hirakakuprow": "Hiragino Kaku Gothic ProN",
    "hirakakupron": "Hiragino Kaku Gothic ProN", "opensans": "Open Sans", "comicsansms": "Comic Sans MS",
    # Free fonts with the widths of a font that Word has
    "carlito": "Calibri", "caladea": "Cambria", "liberationsans": "Arial", "liberationserif": "Times New Roman",
    "liberationmono": "Courier New", "arimo": "Arial", "tinos": "Times New Roman", "cousine": "Courier New",
    "msyahei": "Microsoft YaHei", "microsoftyahei": "Microsoft YaHei", "malgungothic": "Malgun Gothic",
}
# Fonts in PDFs often name a kanji by its twin among the radicals, which no search finds
RADICALS = str.maketrans(
    {chr(code): unicodedata.normalize("NFKC", chr(code)) for code in range(0x2F00, 0x2FD6)}
    | dict(zip("\u2ec4\u2ed1\u2ed8\u2edd\u2ee9\u2eed\u2ef2", "\u897f\u9577\u9752\u98df\u9ec4\u6b6f\u4e80"))
)
# Paper that people also print tables and reports on, lying down
PAPER = ((842, 595), (792, 612), (1191, 842), (1008, 612), (1224, 792))
# A space is about this wide, as a share of the size
SPACE = 0.3


@dataclass
class Line:
    spans: list
    box: pymupdf.Rect
    turn: int
    upright: bool
    base: float
    size: float
    text: str = ""

    def __post_init__(self):
        self.text = "".join(span["text"] for span in self.spans)


@dataclass
class Group:
    lines: list = field(default_factory=list)
    align: str = "left"

    @property
    def box(self):
        box = pymupdf.Rect(self.lines[0].box)
        for line in self.lines[1:]:
            box |= line.box
        return box


def without_tag(name):
    """AAAAAB+MS-PGothic gives MSPGothic: its dash belongs to the name, while others stand before Bold and the like."""
    return re.sub(r"^MS-(?=[A-Z])", "MS", name.split("+", 1)[-1])


def family(name, asian=False):
    """The name that Word knows a font by. Fonts drawn as shapes have no name, and get a common one."""
    if not name.strip() or name.startswith("Type3"):
        return "Yu Gothic" if asian else "Arial"
    plain = re.split(r"[-,]", without_tag(name))[0]
    key = re.sub(r"(ps)?mt$|[\s_]", "", plain.lower())
    return FAMILIES.get(key) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", re.sub(r"(PS)?MT$", "", plain)).replace("_", " ").strip()


def without_doubled_signs(chars):
    """A Burmese glyph can stand for two letters, and its vowel sign is then read twice. No word doubles one."""
    kept = []
    for char in chars:
        if not (kept and char["c"] == kept[-1]["c"] and "\u102b" <= char["c"] <= "\u103e"):
            kept.append(char)
    return kept


def text_lines(page):
    """The visible lines of text, each cut where a wide gap shows that two texts stand side by side."""
    lines = []
    flags = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES | pymupdf.TEXT_MEDIABOX_CLIP
    for block in writing_order.mend(page.get_text("rawdict", flags=flags)["blocks"], page, flags):
        for raw in block.get("lines", []):
            across, up = raw["dir"]
            turn = round(np.degrees(np.arctan2(up, across)))
            parts, spans, last = [], [], None
            for span in raw["spans"]:
                if not span.get("alpha", 255):
                    continue
                chars = []
                for char in span["chars"]:
                    if not turn and last and not raw["wmode"] and char["bbox"][0] - last[2] > span["size"] * 1.6:
                        if chars:
                            spans.append((span, chars))
                        parts.append(spans)
                        spans, chars = [], []
                    chars.append(char)
                    if char["c"].strip():
                        last = char["bbox"]
                if chars:
                    spans.append((span, chars))
            parts.append(spans)
            for part in parts:
                line = make_line(part, turn, raw["wmode"])
                if line:
                    lines.append(line)
    return lines


def make_line(part, turn, wmode):
    spans, end, blank = [], None, True
    for span, chars in part:
        run = []
        for char in chars:
            space = char["c"].isspace()
            gap = char["bbox"][0] - end if end is not None and not turn and not wmode else 0
            if gap > 0.25 * span["size"] and not space and not blank:
                # The PDF only moved on here, so a space of that width keeps the place of what follows
                spans += [make_span(span, run)] if run else []
                spans.append({**span, "text": " ", "box": pymupdf.Rect(), "gap": gap})
                run = []
            run.append(char)
            blank, end = space, char["bbox"][2]
        if run:
            spans.append(make_span(span, run))
    while spans and not spans[0]["text"].strip():
        spans.pop(0)
    while spans and not spans[-1]["text"].strip():
        spans.pop()
    if not spans:
        return None
    spans[0]["text"], spans[-1]["text"] = spans[0]["text"].lstrip(), spans[-1]["text"].rstrip()
    box = pymupdf.Rect()
    for span in spans:
        box |= span["box"]
    main = max((span for span in spans if "base" in span), key=lambda span: (span["size"], len(span["text"])))
    return Line(spans, box, turn, not wmode, main["base"][1], main["size"])


def make_span(span, chars):
    box = pymupdf.Rect()
    for char in chars:
        if char["c"].strip():
            box |= pymupdf.Rect(char["bbox"])
    text = "".join(char["c"] for char in without_doubled_signs(chars)).translate(RADICALS)
    return {**span, "text": text, "box": box, "base": chars[0]["origin"]}


def group_lines(lines, rules):
    """Lines that follow each other as one text share a box, so they can be edited together."""
    groups = []
    for line in sorted(lines, key=lambda line: (line.base, line.box.x0)):
        found = None
        if line.upright and not line.turn:
            for group in reversed(groups):
                last = group.lines[-1]
                if last.turn or not last.upright:
                    continue
                step = line.base - last.base
                if not 0.95 * line.size < step < 1.9 * line.size or abs(line.size - last.size) > 0.12 * line.size:
                    continue
                if len(group.lines) > 1 and abs(step - (last.base - group.lines[-2].base)) > 0.06 * step + 0.3:
                    continue
                if any(last.base < y < line.base - line.size * 0.5 and x0 < line.box.x1 and x1 > line.box.x0 for x0, x1, y in rules):
                    continue
                align = shared_edge(group, line, lines)
                if align:
                    found = group
                    group.align = align
                    break
        if found:
            found.lines.append(line)
        else:
            groups.append(Group([line]))
    return groups


def shared_edge(group, line, lines):
    """
    How the line stands under the lines of the group. Two lines can have the same middle by
    chance, so lines that start where other lines nearby start are never centred.
    """
    members = group.lines + [line]
    near = 0.12 * line.size + 0.6
    boxes = [other.box for other in group.lines] + [line.box]
    edges = [("left", lambda b: b.x0), ("center", lambda b: (b.x0 + b.x1) / 2), ("right", lambda b: b.x1)]
    for name, edge in reversed(edges) if RTL.search(line.text) else edges:
        if all(abs(edge(box) - edge(boxes[0])) < near for box in boxes) and (
            len(group.lines) == 1 or group.align == name
        ):
            if name == "left" or RTL.search(line.text) or not any(starts_with_others(member, members, lines) for member in members):
                return name
    return None


def starts_with_others(line, members, lines):
    return any(
        abs(other.box.x0 - line.box.x0) < 0.08 * line.size and abs(other.base - line.base) < 6 * line.size
        and abs(other.box.x1 - line.box.x1) > 0.3 * line.size
        for other in lines if other.base != line.base and all(other is not member for member in members)
    )


def flat_rules(page):
    rules = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l" and abs(item[1].y - item[2].y) < 0.5:
                rules.append((min(item[1].x, item[2].x), max(item[1].x, item[2].x), item[1].y))
            elif item[0] == "re":
                rules += [(item[1].x0, item[1].x1, item[1].y0), (item[1].x0, item[1].x1, item[1].y1)]
    return rules


def background(doc, number, dpi):
    """The page as a picture without its text (None for a page with nothing but text), and where its text shows."""
    small = doc[number].get_pixmap(dpi=72, colorspace="gray", alpha=False)
    small = np.frombuffer(small.samples, np.uint8).reshape(small.height, small.width).astype(np.int16)
    with pymupdf.open() as single:
        single.insert_pdf(doc, from_page=number, to_page=number, links=False, annots=True)
        page = single[0]
        page.add_redact_annot(page.rect, fill=False, cross_out=False)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        scale = min(dpi / 72, (MAX_PIXELS / max(abs(page.rect), 1)) ** 0.5)
        pixels = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        bare = page.get_pixmap(dpi=72, colorspace="gray", alpha=False)
    bare = np.frombuffer(bare.samples, np.uint8).reshape(bare.height, bare.width)
    shows = np.abs(small - bare) > 6 if bare.shape == small.shape else np.ones(small.shape, bool)
    if np.frombuffer(pixels.samples_mv, np.uint8).min() >= 254:
        return None, shows
    image = Image.frombytes("RGB", (pixels.width, pixels.height), pixels.samples)
    photo, drawing = io.BytesIO(), io.BytesIO()
    image.save(photo, "JPEG", quality=86, subsampling=0, optimize=True)
    # Flat art stays free of the dirt around edges that JPEG makes
    if len(photo.getvalue()) < 600_000:
        image.quantize(256, dither=Image.Dither.NONE).save(drawing, "PNG", optimize=True)
        close = np.abs(np.asarray(Image.open(drawing).convert("RGB"), np.int16) - np.asarray(image, np.int16)).max(axis=2)
        if (close > 12).mean() < 0.0005 and len(drawing.getvalue()) < 1.3 * len(photo.getvalue()):
            return drawing, shows
    return photo, shows


class Writer:
    def __init__(self, document, pages):
        self.document = document
        self.dpi = DPI if pages <= MANY_PAGES else DPI_OF_MANY
        self.number = 0

    def anchor(self, box, name, graphic, behind, turn=0):
        self.number += 1
        x, y, width, height = (round(value * EMU) for value in (box.x0, box.y0, max(box.width, 1), max(box.height, 1)))
        return (
            f'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="{self.number * 1024}" '
            f'behindDoc="{int(behind)}" locked="0" layoutInCell="1" allowOverlap="1"><wp:simplePos x="0" y="0"/>'
            f'<wp:positionH relativeFrom="page"><wp:posOffset>{x}</wp:posOffset></wp:positionH>'
            f'<wp:positionV relativeFrom="page"><wp:posOffset>{y}</wp:posOffset></wp:positionV>'
            f'<wp:extent cx="{width}" cy="{height}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
            f'<wp:docPr id="{10000 + self.number}" name="{name} {self.number}"/><wp:cNvGraphicFramePr/>'
            f'<a:graphic>{graphic.format(cx=width, cy=height, rot=round(turn % 360 * 60000), id=10000 + self.number)}</a:graphic></wp:anchor>'
        )

    def picture(self, box, stream):
        relation, _ = self.document.part.get_or_add_image(stream)
        return "<w:r><w:drawing>" + self.anchor(
            box, "Background",
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr>'
            '<pic:cNvPr id="{id}" name="Background"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill>'
            f'<a:blip r:embed="{relation}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm>'
            '<a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            "</pic:spPr></pic:pic></a:graphicData>", True,
        ) + "</w:drawing></w:r>"

    def text_box(self, box, paragraphs, turn, vertical, wrap="none"):
        flow = "eaVert" if vertical else "horz"
        paragraphs = paragraphs.replace("{", "{{").replace("}", "}}")
        return '<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>' + self.anchor(
            box, "Text",
            '<a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp>'
            '<wps:cNvSpPr txBox="1"/><wps:spPr><a:xfrm rot="{rot}"><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln></wps:spPr>'
            f"<wps:txbx><w:txbxContent>{paragraphs}</w:txbxContent></wps:txbx>"
            f'<wps:bodyPr rot="0" vert="{flow}" wrap="{wrap}" lIns="0" tIns="0" rIns="0" bIns="0" anchor="t" anchorCtr="0">'
            "<a:noAutofit/></wps:bodyPr></wps:wsp></a:graphicData>", False, turn,
        ) + "</w:drawing></mc:Choice></mc:AlternateContent></w:r>"

    def run(self, span, links):
        text = "".join(char for char in span["text"] if char >= " " or char == "\t")
        name, asian = quoteattr(family(span["font"])), quoteattr(family(span["font"], True))
        size = max(round(span["size"] * 2), 2)
        looks = f'<w:rFonts w:ascii={name} w:hAnsi={name} w:eastAsia={asian} w:cs={name}/>'
        if span["flags"] & pymupdf.TEXT_FONT_BOLD or BOLD.search(span["font"]):
            looks += "<w:b/><w:bCs/>"
        if span["flags"] & pymupdf.TEXT_FONT_ITALIC or ITALIC.search(span["font"]):
            looks += "<w:i/><w:iCs/>"
        looks += f'<w:color w:val="{span["color"]:06X}"/><w:kern w:val="0"/><w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
        if "gap" in span:
            looks = looks.replace("<w:kern", f'<w:spacing w:val="{round((span["gap"] - SPACE * span["size"]) * 20)}"/><w:kern')
        if RTL.search(text):
            looks += "<w:rtl/>"
        run = f'<w:r><w:rPr>{looks}</w:rPr><w:t xml:space="preserve">{escape(text)}</w:t></w:r>'
        middle = (span["box"].tl + span["box"].br) / 2
        uri = next((uri for rect, uri in links if middle in rect), None)
        if uri:
            relation = self.document.part.relate_to(uri, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
            run = f'<w:hyperlink r:id="{relation}">{run}</w:hyperlink>'
        return run

    def paragraph(self, line, height, align, links):
        rtl = "<w:bidi/>" if RTL.search(line.text) else ""
        return (
            f'<w:p><w:pPr><w:kinsoku w:val="0"/><w:overflowPunct w:val="0"/><w:autoSpaceDE w:val="0"/><w:autoSpaceDN w:val="0"/>{rtl}'
            f'<w:snapToGrid w:val="0"/><w:spacing w:before="0" w:after="0" w:line="{round(height * 20)}" w:lineRule="exact"/>'
            f'<w:jc w:val="{align}"/></w:pPr>{"".join(self.run(span, links) for span in line.spans)}</w:p>'
        )

    def group(self, group, links):
        first = group.lines[0]
        if not first.upright or first.turn:
            return self.turned(first, links)
        size = first.size
        step = (group.lines[-1].base - first.base) / (len(group.lines) - 1) if len(group.lines) > 1 else size * 1.25
        below = max(descent(span) * span["size"] for span in first.spans)
        box = group.box
        top = first.base + below - step
        room = 0.04 * box.width + 2
        sides = {"left": (0, 2 * room), "center": (room, room), "right": (2 * room, 0)}[group.align]
        place = pymupdf.Rect(box.x0 - sides[0], top, box.x1 + sides[1], top + step * len(group.lines) + 1)
        if justified(group) and not RTL.search(first.text):
            # Lines that fill the width are one text again, so Word spreads its words like the PDF does
            place.x0, place.x1 = box.x0, box.x1 + 0.3
            texts = [self.paragraph(line, step, "both", links) for line in running_texts(group)]
            return self.text_box(place, "".join(texts), 0, False, "square")
        align, wrap = group.align, "none"
        if RTL.search(first.text) and align != "center":
            # Word swaps left and right in paragraphs that run from right to left
            place = pymupdf.Rect(box.x0 - 2 * room - 0.8 * box.width, place.y0, box.x1, place.y1)
            align, wrap = "left", "square"
        return self.text_box(place, "".join(self.paragraph(line, step, align, links) for line in group.lines), 0, False, wrap)

    def turned(self, line, links):
        box, size = line.box, line.size
        if not line.upright:
            place = pymupdf.Rect(box.x0, box.y0, box.x1, box.y1 + size)
            return self.text_box(place, self.paragraph(line, box.width, "left", links), 0, True)
        # The box is laid flat around the middle of the text, and Word turns it around that middle
        angle = np.radians(line.turn)
        cos, sin = abs(np.cos(angle)), abs(np.sin(angle))
        height = size * 1.25
        length = max((box.width - height * sin) / cos if cos > sin else (box.height - height * cos) / sin, size)
        middle = (box.tl + box.br) / 2
        place = pymupdf.Rect(middle.x - length / 2 - 2, middle.y - height / 2, middle.x + length / 2 + 2, middle.y + height / 2)
        return self.text_box(place, self.paragraph(line, height, "center", links), line.turn, False)


def justified(group):
    if len(group.lines) < 4 or group.align != "left":
        return False
    edge = group.box.x1
    return sum(abs(line.box.x1 - edge) < 0.6 for line in group.lines) > 0.6 * len(group.lines)


def running_texts(group):
    edge, texts, spans = group.box.x1, [], []
    for line in group.lines:
        if spans and not (CJK.search(spans[-1]["text"][-1:]) and CJK.search(line.text[:1])):
            spans.append({**spans[-1], "text": " "})
        spans += [{key: value for key, value in span.items() if key != "gap"} for span in line.spans]
        if abs(line.box.x1 - edge) >= 0.6:
            texts.append(replace(line, spans=spans))
            spans = []
    return texts + ([replace(line, spans=spans)] if spans else [])


def descent(span):
    """The room below the baseline, as a share of the size."""
    return min(max(-span.get("descender", -0.2), 0.1), 0.45)


def part_of(pixels, box):
    x0, y0, x1, y1 = pymupdf.Rect(box).irect
    return pixels[max(y0, 0):y1 + 1, max(x0, 0):x1 + 1]


def write_fixed_page(writer, doc, number):
    document = writer.document
    page = doc[number]
    section = document.add_section(WD_SECTION.NEW_PAGE) if document.paragraphs else document.sections[0]
    section.page_width, section.page_height = Pt(page.rect.width), Pt(page.rect.height)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin", "header_distance", "footer_distance"):
        setattr(section, side, Pt(14))
    links = [(link["from"], link["uri"]) for link in page.get_links() if link.get("uri")]
    art, shows = background(doc, number, writer.dpi)
    # Text under a photo or in the color of the paper stays hidden
    lines = [line for line in text_lines(page) if part_of(shows, line.box).any()]
    parts = [writer.picture(page.rect, art)] if art else []
    parts += [writer.group(group, links) for group in reading_order(group_lines(lines, flat_rules(page)))]
    paragraph = (
        f'<w:p {NAMESPACES}><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/>'
        f'<w:rPr><w:sz w:val="2"/></w:rPr></w:pPr>{"".join(parts)}</w:p>'
    )
    document.element.body.insert_element_before(parse_xml(paragraph), "w:sectPr")
    # MuPDF keeps decoded pictures for later pages, up to 256 MB
    pymupdf.TOOLS.store_shrink(100)


def needs_fixed_place(page):
    """Whether a page is laid out like a slide, a flyer or a CV with a coloured side, and not as running text."""
    texts = [
        (pymupdf.Rect(line["bbox"]), line["dir"], sum(len(span["text"].strip()) for span in line["spans"]), line["spans"][0]["size"])
        for block in page.get_text("dict", flags=0)["blocks"] for line in block["lines"]
    ]
    texts = [text for text in texts if text[2]]
    if not texts:
        return False
    letters = sum(count for _, _, count, _ in texts)
    # A scan with hidden letters is one picture, and stays one
    if all(trace["type"] == 3 or not trace["opacity"] for trace in page.get_texttrace()):
        return False
    width, height = page.rect.width, page.rect.height
    if width > 1.15 * height and not any(abs(width - w) < 4 and abs(height - h) < 4 for w, h in PAPER):
        return True
    drawings = page.get_drawings()
    # Areas of color, and photos, that carry text
    areas = [drawing["rect"] & page.rect for drawing in drawings if colourful(drawing.get("fill"))]
    areas += [pymupdf.Rect(image["bbox"]) & page.rect for image in page.get_image_info()]
    carried = 0
    for area in areas:
        if area.is_empty or area.height < 0.15 * height or abs(area) < 0.08 * width * height:
            continue
        inside = sum(count for box, _, count, _ in texts if (box.tl + box.br) / 2 in area)
        if inside > 0.03 * letters:
            carried = max(carried, abs(area) / (width * height))
    running = sum(count for box, _, count, _ in texts if box.width > 0.6 * width) / letters
    if carried > (0.25 if running > 0.5 else 0.08):
        return True
    if many_columns(texts):
        return True
    if width > 1.15 * height:
        curves = sum(any(item[0] == "c" for item in drawing["items"]) for drawing in drawings)
        turned = any(abs(direction[1]) > 0.01 for _, direction, _, _ in texts)
        sizes = sorted(size for _, _, count, size in texts for _ in range(count))
        return running < 0.5 and (curves > 5 or turned or bool(page.get_image_info()) or sizes[len(sizes) // 2] >= 15)
    return False


def pages_with_fixed_place(pages):
    """A set of slides stays one, also where a single slide holds only text."""
    pages = list(pages)
    fixed = {page.number for page in pages if needs_fixed_place(page)}
    lying = [page for page in pages if page.rect.width > 1.15 * page.rect.height]
    if len(lying) > 2 and sum(page.number in fixed for page in lying) >= 0.6 * len(lying):
        fixed |= {page.number for page in lying if page.get_text().strip()}
    return fixed


def many_columns(texts):
    """Three or more columns of running text, as in a magazine."""
    starts = {}
    for box, _, count, size in texts:
        if count > 14 and box.width > 7 * size:
            starts.setdefault(round(box.x0 / 3), []).append(box)
    columns = sorted((box for box in starts.values() if len(box) >= 8), key=lambda boxes: boxes[0].x0)
    end, found = 0, 0
    for boxes in columns:
        if boxes[0].x0 > end:
            found += 1
            end = sorted(box.x1 for box in boxes)[len(boxes) // 2]
    return found >= 3


def colourful(fill):
    return fill is not None and min(fill) < 0.93


def reading_order(groups):
    """Column by column where a gap runs down the page, and otherwise from top to bottom."""
    if len(groups) < 2:
        return groups
    boxes = [group.box for group in groups]
    top, bottom = min(box.y0 for box in boxes), max(box.y1 for box in boxes)

    def parts(low, high, gap):
        order = sorted(range(len(groups)), key=lambda index: low(boxes[index]))
        result, end = [[]], low(boxes[order[0]])
        for index in order:
            if result[-1] and low(boxes[index]) > end + gap:
                result.append([])
            result[-1].append(index)
            end = max(end, high(boxes[index]))
        return result

    def tall(part):
        return max(boxes[i].y1 for i in part) - min(boxes[i].y0 for i in part) > 0.5 * (bottom - top) and len(part) > 1

    columns = parts(lambda box: box.x0, lambda box: box.x1, 6)
    rows = parts(lambda box: box.y0, lambda box: box.y1, -1)
    chosen = columns if len(columns) > 1 and all(map(tall, columns)) or len(rows) == 1 else rows
    if len(chosen) == 1:
        return sorted(groups, key=lambda group: (group.lines[0].base, group.box.x0))
    return [group for part in chosen for group in reading_order([groups[index] for index in part])]
