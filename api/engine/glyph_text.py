"""
Corrects PDFs whose fonts name the wrong letters for their glyphs, or none. The page looks right, but copied text does not.
The shape of a glyph tells its letters: the same shape is in a font of this server, or the PDF still has its name.
"""
import gzip
import hashlib
import io
import logging
import os
import re
import unicodedata
from collections import Counter

import pymupdf
from fontTools import agl
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.ttLib import TTFont

import glyph_reading
import writing_order
import zawgyi
from marks import DOUBTFUL, NOTHING, UNKNOWN

logging.getLogger("fontTools").setLevel(logging.CRITICAL)

TABLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "glyph_shapes.tsv.gz")  # See build_glyph_shapes.py
# Scripts whose letters take other shapes beside each other
SHAPED = re.compile("[\u1000-\u109f\uaa60-\uaa7f\ua9e0-\ua9fe\u0600-\u06ff\u0750-\u077f\ufb50-\ufdff\ufe70-\ufefc]")
SHAPED_NAME = re.compile("myanmar|burm|pyidaungsu|arab|naskh|kufi|urdu|farsi", re.I)
FEW = 3  # Different glyphs that have to disagree before a font counts as wrong
WRONG = 0.08  # Part of the glyphs
WIDE_ENOUGH = 0.15  # Part of the size, for a space


def shape_of(glyphs, name):
    """The outline of a glyph as a short key, or None if it draws nothing."""
    pen = DecomposingRecordingPen(glyphs)
    glyphs[name].draw(pen)
    if not pen.value:
        return None
    points = [(kind, tuple((round(x), round(y)) for point in at if point is not None for x, y in (point,))) for kind, at in pen.value]
    return hashlib.sha1(repr(points).encode()).digest()[:10]


def letters_of(font):
    """{glyph name: its letters} with the shapes that the font puts in the place of others."""
    known = {}
    for code, name in sorted(font.getBestCmap().items()):
        known.setdefault(name, unicodedata.normalize("NFKC", chr(code)) if 0xfb1d <= code <= 0xfefc else chr(code))
    if "GSUB" not in font:
        return known
    tables = [getattr(sub, "ExtSubTable", sub) for lookup in font["GSUB"].table.LookupList.Lookup for sub in lookup.SubTable]
    for _ in range(6):
        before = len(known)
        for sub in tables:
            if sub.LookupType == 1:
                for source, target in sub.mapping.items():
                    if source in known:
                        known.setdefault(target, known[source])
            elif sub.LookupType == 2:
                for source, targets in sub.mapping.items():
                    if source in known and len(targets) == 1:
                        known.setdefault(targets[0], known[source])
            elif sub.LookupType == 4:
                for first, ligatures in sub.ligatures.items():
                    for ligature in ligatures:
                        parts = [first, *ligature.Component]
                        if all(part in known for part in parts):
                            known.setdefault(ligature.LigGlyph, "".join(known[part] for part in parts))
        if len(known) == before:
            break
    return known


def shapes(known={}):
    """{shape: {letters: names of glyphs that look so}}, with names only where several letters look the same."""
    if not known:
        with gzip.open(TABLE, "rt", encoding="utf-8", newline="\n") as file:
            for line in file:
                shape, texts = line.rstrip("\n").split("\t", 1)
                known[bytes.fromhex(shape)] = texts
    return known


def choices_for(shape):
    parts = [part.split("\x1f") for part in shapes().get(shape, "").split("\x1e") if part]
    # Fonts make the sign for God from the h of any language
    return {re.sub("(?<=\u0644\u0644)[\u06be\u06c1]", "\u0647", text): names for text, *names in parts}


def script_of(text):
    return unicodedata.name(text[0], "").split(" ")[0]


CODES = re.compile(r"<([0-9a-fA-F\s]+)>")
BASE = {"MacRomanEncoding": "mac_roman", "WinAnsiEncoding": "cp1252"}


def read_map(data):
    """{code: text} from a ToUnicode map."""
    result = {}
    text = data.decode("latin1")

    def letters(value):
        value = re.sub(r"\s", "", value)
        # Some programs write a letter beyond U+FFFF with five digits
        return bytes.fromhex(value).decode("utf-16-be", "replace") if len(value) % 4 == 0 else chr(min(int(value, 16), 0x10ffff))

    for part in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        found = CODES.findall(part)
        for code, value in zip(found[::2], found[1::2]):
            result[int(code, 16)] = letters(value)
    for part in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for first, last, several, value in re.findall(r"<(\w+)>\s*<(\w+)>\s*(?:\[(.*?)\]|<([\w\s]+)>)", part, re.S):
            codes = range(int(first, 16), min(int(last, 16), 0xffff) + 1)
            if several:
                result.update(zip(codes, map(letters, CODES.findall(several))))
            elif letters(value):
                start = letters(value)
                result.update((code, start[:-1] + chr(min(ord(start[-1]) + code - codes[0], 0x10ffff))) for code in codes)
    return result


def write_map(known, wide):
    size = 4 if wide else 2
    lines = [f"<{code:0{size}x}> <{text.encode('utf-16-be').hex()}>" for code, text in sorted(known.items()) if text]
    parts = [f"{len(lines[n:n + 100])} beginbfchar\n" + "\n".join(lines[n:n + 100]) + "\nendbfchar" for n in range(0, len(lines), 100)]
    return ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /Pdfumi def\n/CMapType 2 def\n"
            f"1 begincodespacerange\n<{'0' * size}> <{'f' * size}>\nendcodespacerange\n" + "\n".join(parts)
            + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n").encode()


class PdfFont:
    """A TrueType font in a PDF: the glyph for each code, and the text that the PDF names for it."""

    def __init__(self, doc, xref, kind, encoding):
        self.doc, self.xref, self.wide = doc, xref, kind == "Type0"
        self.font = TTFont(io.BytesIO(doc.extract_font(xref)[3]), lazy=True)
        order = self.font.getGlyphOrder()
        key, value = doc.xref_get_key(xref, "ToUnicode")
        self.map = read_map(doc.xref_stream(int(value.split()[0])) or b"") if key == "xref" else {}
        self.glyphs, self.base, self.beside = {}, BASE.get(encoding), False
        self.unknown, self.drawn, self.mixed_up, self.zawgyi = set(), 0, False, False
        if self.wide:
            if encoding != "Identity-H":
                return
            inner = int(re.search(r"\d+", doc.xref_get_key(xref, "DescendantFonts")[1])[0])
            if doc.xref_get_key(xref, "DescendantFonts")[0] == "xref":
                inner = int(re.search(r"\d+", doc.xref_object(inner))[0])
            key, value = doc.xref_get_key(inner, "CIDToGIDMap")
            if key == "xref":
                table = doc.xref_stream(int(value.split()[0]))
                numbers = [int.from_bytes(table[n:n + 2], "big") for n in range(0, len(table) - 1, 2)]
                self.glyphs = {code: order[number] for code, number in enumerate(numbers) if 0 < number < len(order)}
            else:
                self.glyphs = dict(enumerate(order))
        else:
            tables = self.font["cmap"].tables if "cmap" in self.font else []
            for table in sorted(tables, key=lambda table: table.platformID == 1):
                for code, name in getattr(table, "cmap", {}).items():
                    code = code - 0xf000 if 0xf000 <= code <= 0xf0ff else code
                    if code < 256:
                        self.glyphs[code] = name

    def symbols(self):
        """Whether it is a font like Wingdings, which has numbers of its own for its signs."""
        texts = [text for text in self.map.values() if text.strip()]
        return sum("\ue000" <= text[0] <= "\uf8ff" for text in texts) > 0.3 * len(texts)

    def lacks_letters(self):
        """Whether a glyph with a shape has no letter at all."""
        outlines = self.font.getGlyphSet()
        return any(self.named(code) is None and name != ".notdef" and name in outlines and shape_of(outlines, name)
                   for code, name in self.glyphs.items())

    def named(self, code):
        """What a reader makes of the code now."""
        if code in self.map or self.wide:
            return self.map.get(code)
        return bytes([code]).decode(self.base, "replace") if self.base else None


def by_name(name):
    """The letters that a glyph name such as uni0627.init or afii57409 tells, or nothing."""
    name = re.split(r"[.]", name)[0]
    return "" if re.fullmatch(r"(glyph|gid|cid|g|c|a|index)\d+", name) else plain(agl.toUnicode(name))


def names_tell(font):
    """{code: text} if the PDF still has the names of the glyphs, and they make sense."""
    outlines = font.font.getGlyphSet()
    drawn = {code: name for code, name in font.glyphs.items() if name != ".notdef" and name in outlines and shape_of(outlines, name)}
    found = {code: by_name(name) for code, name in drawn.items()}
    if not drawn or sum(map(bool, found.values())) < 0.9 * len(drawn):
        return {}
    blank = {code: " " for code, name in font.glyphs.items() if name in ("space", "uni0020", "uni00A0", "nonbreakingspace")}
    return {**{code: text or UNKNOWN + DOUBTFUL for code, text in found.items()}, **blank}


def plain(text):
    return unicodedata.normalize("NFKC", text)


def corrections(font):
    """
    {code: right text} for a font whose letters are wrong, from the table of shapes. `font.unknown` holds the codes of the
    shapes that are not in it.
    """
    outlines, right, blank, missing, found = font.font.getGlyphSet(), {}, {}, set(), {}
    best, told = {}, set()
    for code, name in font.glyphs.items():
        if name == ".notdef" or name not in outlines:
            continue
        shape, now = shape_of(outlines, name), font.named(code)
        if not shape:
            if now is None or now.strip("\0 "):
                blank[code] = " " if outlines[name].width > WIDE_ENOUGH * font.font["head"].unitsPerEm else NOTHING
            continue
        choices = choices_for(shape)
        if choices:
            found[code] = choices
        else:
            font.unknown.add(code)
    font.drawn = len(found) + len(font.unknown)
    # An alef can look like an l, and a Cyrillic letter like a Latin one. Most of a font is in one script.
    scripts = Counter(script_of(text) for choices in found.values() if len(choices) == 1 for text in choices)
    longer = [plain(font.named(code)) for code, choices in found.items() if len(plain(font.named(code) or "")) > max(map(len, choices))]
    for code, choices in found.items():
        now, name = font.named(code), font.glyphs[code]
        best[code] = next((text for text, names in choices.items() if name in names or by_name(name) == text), None) \
            or max(choices, key=lambda text: scripts[script_of(text)])
        if now is None:
            # The first glyph of a syllable can hold all its letters, and the others then have none
            (told if any(plain(text) in others for text in choices for others in longer) else missing).add(code)
        elif now == "\0":
            continue  # How some programs name a glyph that the text does not use
        elif plain(now) in map(plain, choices) or "\ue000" <= now[:1] <= "\uf8ff":
            continue
        right[code] = best[code]
    if not right.keys() - told:
        return {}  # Fonts keep empty places for the glyphs that a PDF does not need
    wrong = len(right) - len(missing) - len(told)
    if wrong and font.mixed_up or wrong >= FEW and wrong > WRONG * len(found):
        return {**blank, **best}
    # A program can also write the text beside its glyphs, and then needs no letters for some of them
    if font.beside and font.map or font.zawgyi or not missing or not (font.shaped or font.garbled):
        return {}
    return {code: text for code, text in {**blank, **right}.items() if font.named(code) is None and code not in told}


class Report:
    """What `mended` found: colours for the doubtful words, and whether some text may still be wrong."""

    def __init__(self):
        self.unsure, self.changed = False, False


def rename(doc, xref):
    """A name of its own for a font, because a page can have several with the same one."""
    name = f"/PF{xref}"
    doc.xref_set_key(xref, "BaseFont", name)
    kind, value = doc.xref_get_key(xref, "DescendantFonts")
    if kind != "null":
        inner = int(re.search(r"\d+", value)[0])
        if kind == "xref":
            inner = int(re.search(r"\d+", doc.xref_object(inner))[0])
        doc.xref_set_key(inner, "BaseFont", name)


def texts_of(doc):
    """{font name: its text as a reader sees it}, and the glyphs of each font."""
    texts, glyphs = {}, {}
    for page in doc:
        for span in page.get_texttrace():
            for code, glyph, *_ in span["chars"]:
                texts.setdefault(span["font"], []).append(chr(code) if code > 0 else "\ufffd")
                glyphs.setdefault(span["font"], set()).add(glyph)
    return {name: "".join(letters) for name, letters in texts.items()}, glyphs


def read_texts(doc):
    """{font name: its text} as a reader copies it, which can also stand beside the glyphs."""
    texts = {}
    for page in doc:
        for block in page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]:
            for span in (span for line in block["lines"] for span in line["spans"]):
                texts.setdefault(span["font"], []).append(re.sub(f"[{NOTHING}{DOUBTFUL}]", "", span["text"]))
    return {name: " ".join(parts) for name, parts in texts.items()}


def read_letters(doc, fonts):
    """{font number: {code: text}} from the pictures of the pages, and the numbers of the fonts that stay unsure."""
    with pymupdf.open(stream=doc.tobytes(), filetype="pdf") as copy:
        for xref in fonts:
            rename(copy, xref)
        with pymupdf.open(stream=copy.tobytes(), filetype="pdf") as named:
            _, used = texts_of(named)
            blanks, wide = {}, 0
            for xref, font in fonts.items():
                outlines, order = font.font.getGlyphSet(), font.font.getGlyphOrder()
                own = [glyph for glyph in used.get(f"PF{xref}", ()) if glyph < len(order)]
                blanks[f"PF{xref}"] = {glyph for glyph in own if not shape_of(outlines, order[glyph])}
                wide += sum(outlines[order[glyph]].width > 0.9 * font.font["head"].unitsPerEm for glyph in own) > 0.4 * len(own)
            found = glyph_reading.letters_for(named, blanks, wide > 0)
    result, unsure = {}, set()
    for xref, font in fonts.items():
        name, own = f"PF{xref}", {}
        for code, glyph in font.glyphs.items():
            number = font.font.getGlyphID(glyph)
            if number in blanks[name]:
                own[code] = " "
            elif number in used.get(name, ()):
                text, sure = found.get((name, number), (UNKNOWN, False))
                own[code] = text if sure else (font.named(code) or text if text == UNKNOWN else text) + DOUBTFUL
        drawn = {code: text for code, text in own.items() if text != " "}
        read = {code: text for code, text in drawn.items() if DOUBTFUL not in text}
        sure = len(read)
        if sure < 0.5 * len(drawn):
            # A script that Tesseract does not know here
            unsure.add(xref)
        elif sum(text == font.named(code) for code, text in read.items()) < 0.7 * sure:
            result[xref] = own
            if sure < len(drawn):
                unsure.add(xref)
    return result, unsure


def mended(doc):
    """(the document with right letters for its glyphs, a report). It is the same document if no font has this fault."""
    try:
        return corrected(doc)
    except Exception as error:
        # The text as the PDF has it is better than no file
        print(f"[WARNING] Fonts are not checked: {type(error).__name__}")
        return doc, Report()


def corrected(doc):
    report, seen, fonts = Report(), set(), {}
    # It names the letters of the scripts in SHAPED wrongly, and those of others rightly
    onlyoffice = (doc.metadata or {}).get("producer", "").startswith("ONLYOFFICE")
    shaped_wrong = writing_order.problem_of(doc, list(doc)) == "letters"
    old = set(map(zawgyi.plain_name, zawgyi.fonts_of(doc))) if zawgyi.can_convert() else set()
    texts, _ = texts_of(doc)
    suspects = [font for font, text in texts.items() if glyph_reading.looks_wrong(text)]
    garbled = {zawgyi.plain_name(font) for font in suspects} if suspects and glyph_reading.page_disagrees(doc, suspects) else set()

    for page in doc:
        beside = b"/ActualText" in page.read_contents()
        for xref, kind, form, name, _, encoding, *_ in page.get_fonts(full=True):
            if xref in seen or kind != "ttf":
                continue
            seen.add(xref)
            try:
                font = PdfFont(doc, xref, form, encoding)
                font.name = zawgyi.plain_name(name)
                font.garbled = font.name in garbled
                font.beside, font.shaped = beside, bool(SHAPED.search("".join(font.map.values())) or SHAPED_NAME.search(name))
                font.mixed_up = font.shaped and onlyoffice
                font.zawgyi = font.name in old and not font.mixed_up  # `zawgyi` changes its text later
                # A program that names one font wrongly does so with the others
                if garbled or shaped_wrong or font.mixed_up or font.shaped and not beside and font.lacks_letters():
                    fonts[xref] = font
            except Exception as error:
                print(f"[WARNING] Font {xref} is not checked: {type(error).__name__}")
    if garbled - {font.name for font in fonts.values()}:
        names = set(map(zawgyi.plain_name, texts))
        for font in fonts.values():
            font.garbled = font.garbled or font.name not in names
    right, to_read = {xref: corrections(font) for xref, font in fonts.items()}, {}
    faulty = any(right.values()) and not onlyoffice
    for xref, font in fonts.items():
        if font.shaped:
            # Shapes that no table has, in a font whose letters are wrong
            left = any(not (font.named(code) or "\ufffd").isascii() for code in font.unknown)
            report.unsure = report.unsure or bool(left and right[xref])
        elif font.symbols():
            continue
        elif font.unknown and (faulty or garbled and not onlyoffice):
            names = {} if font.map else names_tell(font)
            if names:
                right[xref] = names
            elif len(font.unknown) > 0.1 * font.drawn:
                to_read[xref] = font
    if to_read:
        letters, unsure = read_letters(doc, to_read)
        right.update(letters)
        report.unsure = report.unsure or any(fonts[xref].garbled or xref in letters for xref in unsure)
    for xref, letters in right.items():
        if letters:
            report.changed = True
            if fonts[xref].shaped:
                zawgyi.UNICODE_FONTS.add(fonts[xref].name)
            number = doc.get_new_xref()
            doc.update_object(number, "<<>>")
            doc.update_stream(number, write_map({**fonts[xref].map, **letters}, fonts[xref].wide))
            doc.xref_set_key(xref, "ToUnicode", f"{number} 0 R")
    if report.changed:
        doc = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
    if garbled:
        # Also the kinds of fonts that are not mended, such as most Japanese ones
        wrong = [name for name, text in read_texts(doc).items() if glyph_reading.looks_wrong(text)]
        report.unsure = report.unsure or bool(wrong) and glyph_reading.page_disagrees(doc, wrong)
    return doc, report
