"""Prepares a Word document for x2t, in the converter's own copy. Only documents that need it change:

1. Japanese fonts of Word get the stand-ins that word_fonts.py made, with the same height of lines.
2. Japanese pages often have a grid of lines, which x2t does not know. Their paragraphs get the height that the grid
   gives them.
3. Word leaves a quarter of a letter free between Japanese and Latin letters or digits, which moves the ends of lines.
4. x2t writes vertical Japanese pages horizontally. Such a page is written lying down with letters that are turned to
   the left, and finish() turns the page to the right in the PDF.
5. x2t draws tables that run from right to left from left to right, see rtl_tables.py.
"""
import copy
import math
import re
import shutil
import sys
import zipfile
import zlib
from xml.etree import ElementTree

import rtl_tables

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
MAX_XML = 40 * 1024 * 1024
PARTS = re.compile(r"word/(document|styles|numbering|fontTable|footnotes|endnotes|header\d*|footer\d*|theme/theme\d*)\.xml")
WIDE = re.compile(r"[\u1100-\u11ff\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")

GOTHIC, MINCHO = "PDFumi Yu Gothic", "PDFumi Yu Mincho"
# What Word's Japanese fonts are called in documents, by the font that stands in for them
STAND_INS = {
    GOTHIC: ("yu gothic", "yu gothic medium", "yu gothic light", "yu gothic regular", "游ゴシック", "游ゴシック medium",
             "游ゴシック light", "游ゴシック体"),
    MINCHO: ("yu mincho", "yu mincho light", "yu mincho demibold", "yu mincho regular", "游明朝", "游明朝 light",
             "游明朝 demibold", "游明朝体"),
    "PDFumi MS Gothic": ("ms gothic", "ms ゴシック"),
    "PDFumi MS PGothic": ("ms pgothic", "ms pゴシック"),
    "PDFumi MS Mincho": ("ms mincho", "ms 明朝"),
    "PDFumi MS PMincho": ("ms pmincho", "ms p明朝"),
    "PDFumi UI Gothic": ("meiryo ui", "yu gothic ui"),
}
BY_NAME = {name: font for font, names in STAND_INS.items() for name in names}
# The height of a line in Word, as a share of the size of the letters
HEIGHTS = {GOTHIC: 1.433, MINCHO: 1.433, "meiryo": 1.95, "メイリオ": 1.95, "PDFumi UI Gothic": 1.651}
WIDE_HEIGHT, LATIN_HEIGHT = 1.3, 1.22
FONT_ATTRIBUTES = ("ascii", "hAnsi", "eastAsia", "cs")
DEBUG = False  # Tests that look for mistakes want them raised


def plain(name):
    """Full-width letters in the names of fonts mean the same as normal ones."""
    return "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in name).replace("\u3000", " ").strip().lower()


def on(element):
    return element is not None and element.get(W + "val", "1") not in ("0", "false", "off")


class Styles:
    """What a paragraph and its letters get from their styles."""

    def __init__(self, root, theme):
        self.theme, self.styles, self.usual = theme, {}, None
        self.paragraph_base = self.run_base = None
        if root is None:
            return
        for style in root.iter(W + "style"):
            self.styles[style.get(W + "styleId")] = style
            if style.get(W + "type") == "paragraph" and style.get(W + "default") in ("1", "true"):
                self.usual = style.get(W + "styleId")
        self.paragraph_base = root.find(f"{W}docDefaults/{W}pPrDefault/{W}pPr")
        self.run_base = root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr")

    def chain(self, identity, part):
        result, seen = [], set()
        while identity in self.styles and identity not in seen:
            seen.add(identity)
            style = self.styles[identity]
            result.append(style.find(W + part))
            based = style.find(W + "basedOn")
            identity = based.get(W + "val") if based is not None else None
        return result

    def of_paragraph(self, own):
        style = own.find(W + "pStyle") if own is not None else None
        return style.get(W + "val") if style is not None else self.usual

    def paragraph(self, own):
        """Its settings, the nearest first."""
        found = [own, *self.chain(self.of_paragraph(own), "pPr"), self.paragraph_base]
        return [level for level in found if level is not None]

    def run(self, own, paragraph):
        style = own.find(W + "rStyle") if own is not None else None
        found = [own, *(self.chain(style.get(W + "val"), "rPr") if style is not None else []),
                 *self.chain(self.of_paragraph(paragraph), "rPr"), self.run_base]
        return [level for level in found if level is not None]

    def font(self, levels, kind):
        for level in levels:
            fonts = level.find(W + "rFonts")
            if fonts is None:
                continue
            # A name of the theme goes before a name of the same level
            themed = fonts.get(f"{W}{kind}Theme") or (fonts.get(W + "cstheme") if kind == "cs" else None)
            if themed and self.theme.get(themed):
                return self.theme[themed]
            if fonts.get(W + kind):
                return fonts.get(W + kind)
        return ""


def first(levels, tag):
    return next((level.find(W + tag) for level in levels if level.find(W + tag) is not None), None)


def theme_fonts(root):
    """{"minorEastAsia": name}, with the font for Japanese where the theme names none."""
    result = {}
    if root is None:
        return result
    for part in ("major", "minor"):
        fonts = root.find(f".//{A}{part}Font")
        if fonts is None:
            continue
        latin, east = (fonts.find(A + tag) for tag in ("latin", "ea"))
        japanese = next((f.get("typeface") for f in fonts.findall(A + "font") if f.get("script") == "Jpan"), "")
        latin = latin.get("typeface", "") if latin is not None else ""
        result[part + "Ascii"] = result[part + "HAnsi"] = latin
        result[part + "EastAsia"] = (east.get("typeface") if east is not None else "") or japanese
    return result


def swap_fonts(root):
    """Put the names of the stand-ins in the place of Word's fonts."""
    changed = False
    for element in root.iter():
        names = [W + a for a in FONT_ATTRIBUTES] if element.tag == W + "rFonts" else \
            ["typeface"] if element.tag in (A + "latin", A + "ea", A + "font") else \
            [W + "name"] if element.tag == W + "font" else []
        for name in names:
            other = BY_NAME.get(plain(element.get(name, "")))
            if other:
                element.set(name, other)
                changed = True
    return changed


def height(font, wide):
    return HEIGHTS.get(font) or HEIGHTS.get(plain(font)) or (WIDE_HEIGHT if wide or font in STAND_INS else LATIN_HEIGHT)


def natural(paragraph, own, styles):
    """The height of its highest line in points, without a grid."""
    result = 0
    for run in paragraph.iter(W + "r"):
        text = "".join(t.text or "" for t in run.iter(W + "t"))
        if not text.strip():
            continue
        levels = styles.run(run.find(W + "rPr"), own)
        size = first(levels, "sz")
        size = float(size.get(W + "val", 20)) / 2 if size is not None else 10
        wide = bool(WIDE.search(text))
        result = max(result, size * height(styles.font(levels, "eastAsia" if wide else "ascii"), wide))
    if not result:
        mark = own.find(W + "rPr") if own is not None else None
        levels = styles.run(mark, own)
        size = first(levels, "sz")
        size = float(size.get(W + "val", 20)) / 2 if size is not None else 10
        result = size * height(styles.font(levels, "eastAsia"), True)
    return result


# What may stand before <w:spacing> in <w:pPr>
BEFORE_SPACING = {W + tag for tag in (
    "pStyle keepNext keepLines pageBreakBefore framePr widowControl numPr suppressLineNumbers pBdr shd tabs suppressAutoHyphens "
    "kinsoku wordWrap overflowPunct topLinePunct autoSpaceDE autoSpaceDN bidi adjustRightInd snapToGrid").split()}


def follow_grid(paragraph, pitch, styles):
    """Give the lines of a paragraph the height that the grid gives them in Word: whole steps of the grid."""
    own = paragraph.find(W + "pPr")
    levels = styles.paragraph(own)
    snap = first(levels, "snapToGrid")
    if snap is not None and not on(snap):
        return False
    line, rule = None, "auto"
    for level in reversed(levels):
        spacing = level.find(W + "spacing")
        if spacing is not None and spacing.get(W + "line"):
            line, rule = float(spacing.get(W + "line")), spacing.get(W + "lineRule", "auto")
    if rule == "exact":
        return False
    needed = natural(paragraph, own, styles)
    if rule == "atLeast":
        needed, times = max(needed, line / 20), 1
    else:
        times = line / 240 if line else 1
    steps = max(math.ceil(needed / pitch - 0.02), 1)
    if own is None:
        own = ElementTree.Element(W + "pPr")
        paragraph.insert(0, own)
    spacing = own.find(W + "spacing")
    if spacing is None:
        spacing = ElementTree.Element(W + "spacing")
        own.insert(sum(child.tag in BEFORE_SPACING for child in own), spacing)
    spacing.set(W + "line", str(max(round(steps * pitch * times * 20), 1)))
    spacing.set(W + "lineRule", "atLeast")
    return True


KANJI_OR_KANA = r"[\u3041-\u3096\u30a1-\u30fa\u30fc\u3400-\u9fff\uf900-\ufaff々]"
# After these letters Word leaves a gap; the second group is for digits, the first for other Latin letters
GAPS = {kind: re.compile(f"(?<={KANJI_OR_KANA})(?={other})|(?<={other})(?={KANJI_OR_KANA})")
        for kind, other in (("autoSpaceDE", r"[A-Za-z\u00c0-\u024f\u0370-\u04ff]"), ("autoSpaceDN", "[0-9]"))}


def leave_gaps(paragraph, styles):
    """The gap of Word between Japanese and other letters, as wider spacing after the letter before it."""
    own = paragraph.find(W + "pPr")
    parents = {child: parent for parent in paragraph.iter() for child in parent}
    runs = [run for run in paragraph.iter(W + "r") if run.find(W + "t") is not None
            and all(child.tag in (W + "rPr", W + "t") for child in run)]
    whole, starts = "", {}
    for run in runs:
        starts[run] = len(whole)
        whole += "".join(t.text or "" for t in run.findall(W + "t"))
    if not WIDE.search(whole):
        return False
    levels, places = styles.paragraph(own), set()
    for kind, gap in GAPS.items():
        setting = first(levels, kind)
        if setting is None or on(setting):
            places.update(match.start() for match in gap.finditer(whole))
    if not places:
        return False
    for run in runs:
        text = "".join(t.text or "" for t in run.findall(W + "t"))
        start, settings = starts[run], run.find(W + "rPr")
        ends = sorted(p - start for p in places if start < p <= start + len(text))
        if not ends:
            continue
        found = styles.run(settings, own)
        size, spacing = first(found, "sz"), first(found, "spacing")
        size = float(size.get(W + "val", 20)) / 2 if size is not None else 10
        wider = round(size * 5 + float(spacing.get(W + "val", 0) if spacing is not None else 0))
        pieces, last = [], 0
        for end in ends:
            pieces += [(text[last:end - 1], False), (text[end - 1:end], True)]
            last = end
        pieces.append((text[last:], False))
        parent = parents[run]
        at = list(parent).index(run)
        parent.remove(run)
        for part, gap in [p for p in pieces if p[0]]:
            new = ElementTree.Element(W + "r", run.attrib)
            if settings is not None:
                new.append(copy.deepcopy(settings))
            if gap:
                if new.find(W + "rPr") is None:
                    new.append(ElementTree.Element(W + "rPr"))
                put(new.find(W + "rPr"), "spacing", str(wider))
            letters = ElementTree.SubElement(new, W + "t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
            letters.text = part
            parent.insert(at, new)
            at += 1
    return True


BEFORE_LETTER_SPACING = {W + tag for tag in (
    "rStyle rFonts b bCs i iCs caps smallCaps strike dstrike outline shadow emboss imprint noProof snapToGrid vanish webHidden "
    "color").split()}


def put(settings, tag, value):
    element = settings.find(W + tag)
    if element is None:
        element = ElementTree.Element(W + tag)
        settings.insert(sum(child.tag in BEFORE_LETTER_SPACING for child in settings), element)
    element.set(W + "val", value)


def sections(body):
    """[(its settings, its blocks)] in the order of the document."""
    result, blocks = [], []
    for block in body:
        if block.tag == W + "sectPr":
            result.append((block, blocks))
            blocks = []
            continue
        blocks.append(block)
        inner = block.find(f"{W}pPr/{W}sectPr") if block.tag == W + "p" else None
        if inner is not None:
            result.append((inner, blocks))
            blocks = []
    if blocks and result:
        result[-1][1].extend(blocks)
    return result


def grid_of(section):
    grid = section.find(W + "docGrid")
    if grid is None or grid.get(W + "type", "default") not in ("lines", "linesAndChars", "snapToChars"):
        return 0
    pitch = float(grid.get(W + "linePitch", 0)) / 20
    return pitch if 5 <= pitch <= 100 else 0


def in_tables(block):
    return {id(p) for table in block.iter(W + "tbl") for p in table.iter(W + "p")}


def is_vertical(section):
    direction = section.find(W + "textDirection")
    return direction is not None and direction.get(W + "val") in ("tbRl", "tbRlV", "rl", "rlV")


def stand_up(block, styles):
    """Use letters that are turned to the left, and turn pictures to the left as well."""
    for paragraph in block.iter(W + "p"):
        own = paragraph.find(W + "pPr")
        for run in paragraph.iter(W + "r"):
            settings = run.find(W + "rPr")
            levels = styles.run(settings, own)
            if settings is None:
                settings = ElementTree.Element(W + "rPr")
                run.insert(0, settings)
            fonts = settings.find(W + "rFonts")
            if fonts is None:
                fonts = ElementTree.Element(W + "rFonts")
                settings.insert(int(settings.find(W + "rStyle") is not None), fonts)
            name = styles.font(levels, "eastAsia")
            gothic = re.search(r"gothic|ゴシック|meiryo|メイリオ|sans|hiragino kaku", plain(name))
            fonts.attrib.pop(W + "eastAsiaTheme", None)
            fonts.set(W + "eastAsia", "PDFumi Gothic Vertical" if gothic else "PDFumi Mincho Vertical")
    for picture in block.iter(A + "xfrm"):
        # Pictures stand upright in vertical text
        picture.set("rot", str((int(picture.get("rot", "0")) - 5400000) % 21600000))
    for frame in block.iter(WP + "inline"):
        extent = frame.find(WP + "extent")
        across, down = extent.get("cx"), extent.get("cy")
        more = (int(across) - int(down)) // 2
        effect = frame.find(WP + "effectExtent")
        if effect is None:
            effect = ElementTree.Element(WP + "effectExtent")
            frame.insert(1, effect)
        for side, room in (("l", -more), ("r", -more), ("t", more), ("b", more)):
            effect.set(side, str(max(room, 0)))


def lie_down(section, blocks, styles, others):
    """Turn a vertical section, and return the size in points that its pages get."""
    section.remove(section.find(W + "textDirection"))
    size, margins = section.find(W + "pgSz"), section.find(W + "pgMar")
    wide, high = int(size.get(W + "w")), int(size.get(W + "h"))
    size.attrib.pop(W + "orient", None)
    # A size of its own, so that finish() knows these pages
    while any(abs(high - w) < 8 and abs(wide - h) < 8 for w, h in others):
        wide += 10
    size.set(W + "w", str(high))
    size.set(W + "h", str(wide))
    if high > wide:
        size.set(W + "orient", "landscape")
    if margins is not None:
        old = {side: margins.get(W + side, "0") for side in ("top", "right", "bottom", "left")}
        for side, source in (("left", "top"), ("top", "right"), ("right", "bottom"), ("bottom", "left")):
            margins.set(W + side, old[source].lstrip("-"))
    for block in blocks:
        stand_up(block, styles)
    return high / 20, wide / 20


def prepare(source):
    """Change the document at this path when it needs it. Returns the sizes of the pages that finish() must turn."""
    try:
        return change(source)
    except Exception as error:
        if DEBUG:
            raise
        print(f"left the pages of a .docx as they are: {type(error).__name__}", file=sys.stderr, flush=True)
        return []


def change(source):
    with zipfile.ZipFile(source) as package:
        names = [name for name in package.namelist() if PARTS.fullmatch(name)]
        if "word/document.xml" not in names or sum(package.getinfo(name).file_size for name in names) > MAX_XML:
            return []
        texts = {name: package.read(name) for name in names}
        settings = package.read("word/settings.xml") if "word/settings.xml" in package.namelist() else b""
    roots = {}
    for name, text in texts.items():
        # Names of namespaces matter to Word files: attributes such as mc:Ignorable list them
        keep_prefixes(text)
        roots[name] = ElementTree.fromstring(text)
    changed = {name for name, root in roots.items() if swap_fonts(root)}
    turned_tables = {name for name, root in roots.items() if re.match(r"word/(document|header|footer|footnotes|endnotes)", name)
                     and rtl_tables.turn_word_tables(root, roots.get("word/styles.xml"))}
    if turned_tables:
        changed |= turned_tables | ({"word/styles.xml"} & set(roots))
    theme = theme_fonts(next((root for name, root in roots.items() if name.startswith("word/theme/")), None))
    styles = Styles(roots.get("word/styles.xml"), theme)
    body = roots["word/document.xml"].find(W + "body")
    parts, turned = sections(body), []
    sizes = [(int(s.find(W + "pgSz").get(W + "w")), int(s.find(W + "pgSz").get(W + "h")))
             for s, _ in parts if s.find(W + "pgSz") is not None and not is_vertical(s)]
    tables_too = re.search(rb"<w:adjustLineHeightInTable\s*(w:val=\"(1|true|on)\")?\s*/>", settings)
    for name, root in roots.items():
        if not name.startswith("word/theme/") and any([leave_gaps(p, styles) for p in root.iter(W + "p")]):
            changed.add(name)
    for section, blocks in parts:
        pitch = grid_of(section)
        if pitch:
            for block in blocks:
                skipped = set() if tables_too else in_tables(block) if block.tag != W + "tbl" else {id(p) for p in block.iter(W + "p")}
                for paragraph in list(block.iter(W + "p")):
                    if id(paragraph) not in skipped and follow_grid(paragraph, pitch, styles):
                        changed.add("word/document.xml")
        if is_vertical(section) and section.find(W + "pgSz") is not None:
            turned.append(lie_down(section, blocks, styles, sizes))
            changed.add("word/document.xml")
    if turned and len(turned) == len(parts):
        for name, root in roots.items():
            if re.match(r"word/(header|footer|footnotes|endnotes)", name):
                stand_up(root, styles)
                changed.add(name)
    # Almost every document lists these fonts, but one that uses neither them nor Japanese stays as it is
    lists = {name for name in roots if re.match(r"word/(theme/|fontTable)", name)}
    if changed - lists or any(WIDE.search("".join(root.itertext())) for root in roots.values()):
        rewrite(source, {name: with_namespaces(roots[name], texts[name]) for name in changed})
    return turned


def keep_prefixes(text):
    for prefix, address in re.findall(rb'xmlns:([\w.-]+)="([^"]+)"', text):
        if not re.fullmatch(rb"ns\d+", prefix):
            ElementTree.register_namespace(prefix.decode(), address.decode())


def with_namespaces(root, text):
    """ElementTree leaves out namespaces that no element uses, but mc:Ignorable may still name them."""
    result = ElementTree.tostring(root, encoding="unicode")
    start = re.search(r"<[^?!][^>]*>", result)
    missing = "".join(f' xmlns:{prefix.decode()}="{address.decode()}"' for prefix, address in
                      dict(re.findall(rb'xmlns:([\w.-]+)="([^"]+)"', text)).items() if f"xmlns:{prefix.decode()}=" not in start[0])
    at = start.start() + re.match(r"<[^\s/>]+", start[0]).end()
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + result[:at] + missing + result[at:]).encode()


def rewrite(source, parts):
    if not parts:
        return
    target = source.with_name("prepared" + source.suffix)
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as new:
        for item in old.infolist():
            if item.filename in parts:
                new.writestr(item.filename, parts[item.filename])
            else:
                with old.open(item) as inside, new.open(item, "w") as outside:
                    shutil.copyfileobj(inside, outside, 1 << 20)
    target.replace(source)


def finish(output, turned):
    """Turn the pages of these sizes to the right. A PDF that is not as expected stays as it is."""
    if not turned:
        return
    try:
        turn_pages(output, turned)
    except (AttributeError, IndexError, ValueError) as error:
        if DEBUG:
            raise
        print(f"left the pages of a PDF as they are: {type(error).__name__}", file=sys.stderr, flush=True)


def turn_pages(output, turned):
    """Add the pages with their turn at the end of the PDF, as an update of it."""
    data = output.read_bytes()
    pages = []
    for match in re.finditer(rb"(?<=\n)(\d+) 0 obj\s*<<(?:(?!endobj).)*?/Type /Page\n(?:(?!endobj).)*?endobj", data, re.DOTALL):
        box = re.search(rb"/MediaBox \[ 0 0 ([\d.]+) ([\d.]+) \]", match[0])
        if box and any(abs(float(box[1]) - w) < 0.3 and abs(float(box[2]) - h) < 0.3 for w, h in turned):
            pages.append((int(match[1]), match[0].replace(b"/Type /Page\n", b"/Type /Page\n/Rotate 90\n")))
    trailer = data[data.rindex(b" 0 obj", 0, data.rindex(b"/Type /XRef")) - 12:]
    size, root = int(re.search(rb"/Size (\d+)", trailer)[1]), re.search(rb"/Root \d+ 0 R", trailer)[0]
    info, before = re.search(rb"/Info \d+ 0 R", trailer), re.findall(rb"startxref\s+(\d+)", data)[-1]
    if not pages:
        return
    added, rows, index = b"\n", b"", b""
    for number, text in pages:
        rows += bytes([1]) + (len(data) + len(added)).to_bytes(5, "big") + b"\0\0"
        index += b"%d 1 " % number
        added += text + b"\n"
    start = len(data) + len(added)
    rows, index = rows + bytes([1]) + start.to_bytes(5, "big") + b"\0\0", index + b"%d 1" % size
    packed = zlib.compress(rows)
    added += b"%d 0 obj\n<<\n/Type /XRef\n/Filter /FlateDecode\n/Index [ %s ]\n/W [ 1 5 2 ]\n/Size %d\n%s\n%s\n/Prev %s\n/Length %d\n>>\nstream\r\n" % (
        size, index, size + 1, root, info[0] if info else b"", before, len(packed)) + packed + b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % start
    with open(output, "ab") as file:
        file.write(added)
