"""Corrects the text behind the letters of a PDF from x2t, for Hebrew, Arabic and Burmese. How a page looks stays.

x2t draws the right glyphs, but notes the letters of a word in the wrong order beside them, so a search or a copy
finds other words. The glyphs in the PDF keep the numbers that they have in the font on this server, and
letter_tables.py wrote down what each of them stands for.

1. The table from glyphs to letters (ToUnicode) of these fonts is written again.
2. x2t leaves a gap for a space, which most programs understand, but not in Burmese. On pages with these fonts every
   such gap gets a real space of the same width.
3. Burmese draws some signs before the letter that they follow in the text. Such a syllable gets its text beside it
   (ActualText), as browsers and Word do.
"""
import functools
import hashlib
import json
import os
import re
import struct
import sys
from pathlib import Path

from pdf_update import Pdf

TABLES = Path(os.environ.get("LETTER_TABLES", "/app/letters"))
SCRIPTS = re.compile("[\u05d0-\u05ea\u0620-\u06d3\u1000-\u109f]")
BURMESE = re.compile("[\u1000-\u109f\uaa60-\uaa7f\ua9e0-\ua9ff]")
# A glyph that starts one of these is drawn before its letter: the vowel e, and the medial ra
DRAWN_FIRST = re.compile("^[\u1031\u103c]")
SIGN = re.compile("^[\u102b-\u103e\u1056-\u1059\u105e-\u1060\u1062-\u1064\u1067-\u106d\u1071-\u1074\u1082-\u108d\u108f\u109a-\u109d]")
KINZI = re.compile("^\u1004\u103a\u1039|^\u101b\u103a\u1039|^\u105a\u103a\u1039")
# Lam with alef is one glyph. Many programs turn right-to-left text around letter by letter, and would write its two
# letters the wrong way around, unless the text stands beside the glyph too.
LAM_ALEF = re.compile("^\u0644[\u0622\u0623\u0625\u0627]$")
GAP = 150  # From this width, in thousandths of the size of the letters, a gap is a space
DEBUG = False  # Tests that look for mistakes want them raised
# In the text of x2t: a font, a move, and letters. BT starts from the corner again.
PIECE = re.compile(rb"/(F\d+) ([\d.]+) Tf|(-?[\d.]+) (-?[\d.]+) Td|(?:\[([^\]]*)\]|(<[0-9A-Fa-f]*>))\s*T[Jj]|\bBT\b")
SHOWN = re.compile(rb"<([0-9A-Fa-f]*)>|(-?[\d.]+)")


def font_key(font):
    """Names a font by its header, without the checksum, which changes when a program leaves glyphs out."""
    count = struct.unpack(">H", font[4:6])[0]
    for at in range(12, 12 + count * 16, 16):
        tag, _, offset, length = struct.unpack(">4sIII", font[at:at + 16])
        if tag == b"head":
            head = font[offset:offset + length]
            return hashlib.sha256(head[:8] + bytes(4) + head[12:]).hexdigest()[:32]
    raise ValueError("a font without a header")


@functools.lru_cache(maxsize=16)
def table_for(key):
    file = TABLES / f"{key}.json"
    if not file.is_file():
        return None
    table = json.loads(file.read_text("utf-8"))
    return table["space"], {int(glyph): texts for glyph, texts in table["letters"].items()}


class Font:
    """One font of the PDF: how wide its letters are and, if this file corrects it, what they stand for."""

    def __init__(self, pdf, number):
        self.texts, self.space, self.used_space = None, None, False
        head = pdf.object(number)
        self.child = int(re.search(rb"/DescendantFonts \[ (\d+) 0 R \]", head)[1])
        self.head = pdf.object(self.child)
        self.widths = [float(n) for n in re.search(rb"/W \[ 0 \[([\d.\s-]*)\]\s*\]", self.head)[1].split()]
        glyphs, unicode = re.search(rb"/CIDToGIDMap (\d+) 0 R", self.head), re.search(rb"/ToUnicode (\d+) 0 R", head)
        file = re.search(rb"/FontDescriptor (\d+) 0 R", self.head)
        file = re.search(rb"/FontFile2 (\d+) 0 R", pdf.object(int(file[1]))) if file else None
        if not (glyphs and unicode and file):
            return
        self.glyph_map, self.unicode = int(glyphs[1]), int(unicode[1])
        script = pdf.stream(self.unicode)
        now = {int(code, 16): bytes.fromhex(text.decode()).decode("utf-16-be", "replace")
               for code, text in re.findall(rb"<([0-9A-Fa-f]{4})> <((?:[0-9A-Fa-f]{4})+)>", script.partition(b"beginbfchar")[2])}
        known = set("".join(now.values()))
        # Not a font for these scripts
        if not any(SCRIPTS.match(char) or "\ufb1d" <= char <= "\ufefc" for char in known):
            return
        table = table_for(font_key(pdf.stream(int(file[1]))))
        if table is None:
            print("a font for right-to-left or Burmese text has no table of letters", file=sys.stderr, flush=True)
            return
        self.numbers = pdf.stream(self.glyph_map)
        self.space = len(self.numbers) // 2
        if len(self.widths) != self.space:
            raise ValueError("widths and glyphs differ")
        self.texts = {}
        for code in range(self.space):
            texts = table[1].get(int.from_bytes(self.numbers[2 * code:2 * code + 2], "big"), [])
            own = now.get(code, "")
            # Some letters look the same, such as two forms of the Arabic yeh. Then the document knows which one it has.
            if own in texts or not texts:
                self.texts[code] = own
            else:
                self.texts[code] = next((text for text in texts if set(text) <= known), texts[0])
        self.space_glyph = table[0]
        self.space_width = 0

    def objects(self):
        """What to write for this font."""
        texts, numbers, result = dict(self.texts), self.numbers, {}
        if self.used_space:
            texts[self.space] = " "
            numbers += self.space_glyph.to_bytes(2, "big")
            end = re.search(rb"/W \[ 0 \[[\d.\s-]*", self.head).end()
            result[self.child] = self.head[:end] + b"%d " % self.space_width + self.head[end:]
            result[self.glyph_map] = (numbers,)
        # A glyph without a meaning says so, because some programs write its number instead
        rows = [b"<%04X> <%s>" % (code, (text or "\0").encode("utf-16-be").hex().upper().encode()) for code, text in sorted(texts.items())]
        blocks = [b"%d beginbfchar\n%s\nendbfchar\n" % (len(part), b"\n".join(part)) for part in
                  (rows[at:at + 100] for at in range(0, len(rows), 100))]
        result[self.unicode] = (b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo
<< /Registry (Adobe)
 /Ordering (UCS)
 /Supplement 0
 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
""" + b"".join(blocks) + b"endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n",)
        return result


def typed_order(texts):
    """The text of the glyphs of one Burmese syllable, in the order in which it is typed."""
    first = [text for text in texts if DRAWN_FIRST.match(text)]
    kinzi = [text for text in texts if KINZI.match(text)]
    rest = [text for text in texts if text not in first and text not in kinzi]
    if not rest:
        return "".join(texts)
    # Fonts put the dot above before the vowel below, which people type first
    for n, text in enumerate(rest[:-1]):
        if text == "\u1036" and rest[n + 1][0] in "\u102f\u1030":
            rest[n:n + 2] = [rest[n + 1][0], text + rest[n + 1][1:]]
    # After the letter itself: the letters below it, then ya, ra, wa and ha, then e, then all other signs
    below = next((n for n, text in enumerate(rest[1:], 1) if not text.startswith("\u1039")), len(rest))
    ya = next((n for n, text in enumerate(rest[below:], below) if not text.startswith("\u103b")), len(rest))
    wa = next((n for n, text in enumerate(rest[ya:], ya) if not re.match("[\u103d\u103e]", text)), len(rest))
    ra, e = [t for t in first if t[0] == "\u103c"], [t for t in first if t[0] == "\u1031"]
    if wa > ya and rest[wa - 1][-1] not in "\u103d\u103e":
        # One glyph for the ha and the vowel u below it: the e goes between them
        head, tail = re.match("([\u103d\u103e]+)(.*)", rest[wa - 1], re.S).groups()
        rest[wa - 1:wa] = [head, tail]
    return "".join([*kinzi, *rest[:ya], *ra, *rest[ya:wa], *e, *rest[wa:]])


def syllables(texts):
    """Where each Burmese syllable that needs its text beside it starts and ends: {start: (end, text)}."""
    result, start = {}, 0
    while start < len(texts):
        end = start
        while end < len(texts) and (DRAWN_FIRST.match(texts[end]) or not texts[end]):
            end += 1
        end += 1
        while end < len(texts) and (SIGN.match(texts[end]) or KINZI.match(texts[end])) and not DRAWN_FIRST.match(texts[end]):
            end += 1
        end = min(end, len(texts))
        part = texts[start:end]
        typed = typed_order([text for text in part if text])
        # A glyph without a meaning, which only makes room, goes into the syllable after it
        if typed != "".join(part) or typed and not part[0]:
            # Only the glyphs whose order differs: some programs write the others twice
            first, last = start, end
            while typed.startswith(texts[first]) and texts[first]:
                typed, first = typed[len(texts[first]):], first + 1
            while typed.endswith(texts[last - 1]) and texts[last - 1]:
                typed, last = typed[:-len(texts[last - 1])], last - 1
            result[first] = last, typed
        start = end
    return result


class Page:
    """Goes through the text of one page and writes it again."""

    def __init__(self, fonts):
        self.fonts = fonts
        # Writes the spaces for the fonts that stay as they are
        self.helper = next(name for name, font in fonts.items() if font.texts is not None)

    def written(self, content):
        if re.search(rb"\bBI\s", content):
            raise ValueError("a picture inside the text")
        out, end = [], 0
        name, size, x, y, before = None, b"0", 0.0, 0.0, None
        for piece in PIECE.finditer(content):
            out.append(content[end:piece.start()])
            end = piece.end()
            shown = self.shown(piece[5] or piece[6]) if piece[5] or piece[6] else []
            if piece[0] == b"BT":
                name, x, y, before = None, 0.0, 0.0, None
            elif piece[1]:
                name, size = piece[1].decode(), piece[2]
            elif piece[3]:
                x, y = x + float(piece[3]), y + float(piece[4])
            if not shown:
                out.append(piece[0])
                continue
            self.between(out, before, size, x, y)
            text, right, pen = self.line(name, size, shown)
            before = len(out), name, size, x + right * float(size) / 1000, y, x + pen * float(size) / 1000
            out.append(text or piece[0])
        out.append(content[end:])
        return b"".join(out)

    @staticmethod
    def shown(content):
        """Codes and moves: [int, or float]"""
        result = []
        for codes, move in SHOWN.findall(content):
            result += [float(move)] if move else [int(codes[at:at + 4], 16) for at in range(0, len(codes), 4)]
        return result

    def space(self, name, size, back):
        """A space after moving back this much, written in this font or by the helper."""
        writer = name if self.fonts[name].texts is not None else self.helper
        font = self.fonts[writer]
        font.used_space = True
        text = b"%s<%04X>" % (b"%.3f" % back if abs(back) >= 0.0005 else b"", font.space)
        if writer != name:
            text = b"/%s %s Tf\n[%s] TJ\n/%s %s Tf" % (writer.encode(), size, text, name.encode(), size)
        return text, font.space_width

    def between(self, out, before, size, x, y):
        """A gap between two pieces of one line gets its space at the end of the first."""
        if not before:
            return
        place, name, other_size, right, line, pen = before
        scale = float(size) / 1000
        if other_size == size and abs(line - y) < 500 * scale and GAP * scale <= x - right <= 1000 * scale:
            space, shown = self.space(name, size, (pen - right) / scale)[0], out[place]
            last = re.search(rb"(?:\[([^\]]*)\]|(<[0-9A-Fa-f]*>))\s*T[Jj]$", shown)
            if space.startswith(b"/"):
                out[place] += b"\n" + space
            elif last:
                # Chrome passes over a space that is alone
                out[place] = shown[:last.start()] + b"[%s%s] TJ" % (last[1] or last[2], space)
            else:
                out[place] += b"\n[%s] TJ" % space

    def line(self, name, size, shown):
        """The letters again (None if they can stay), the right edge of the last one, and where the pen ends."""
        font, pen, right, items, spaced = self.fonts[name], 0.0, 0.0, [], False
        for item in shown:
            if isinstance(item, float):
                pen -= item
                items.append(item)
                continue
            wide = font.widths[item] if item < len(font.widths) else 0
            if wide and items and pen - right >= GAP:
                # Take back the moves since the last letter, and move on after the space
                at = pen
                while items and isinstance(items[-1], float):
                    at += items.pop()
                text, width = self.space(name, size, at - right)
                items += [text, right + width - pen]
                spaced = True
            items.append(item)
            pen += wide
            if wide:
                right = max(right, pen)
        return self.text(font, items, spaced), right, pen

    @staticmethod
    def text(font, items, spaced):
        codes = [n for n, item in enumerate(items) if not isinstance(item, float)]
        texts = [" " if isinstance(items[n], bytes) else (font.texts or {}).get(items[n], "").strip("\0") for n in codes]
        beside = syllables(texts) if any(BURMESE.search(text) for text in texts) else {
            n: (n + 1, text) for n, text in enumerate(texts) if LAM_ALEF.match(text)}
        if not beside and not spaced:
            return None
        starts = {codes[start]: text for start, (_, text) in beside.items()}
        ends = {codes[last - 1] for last, _ in beside.values()}
        out, part = [], []

        def close():
            if part:
                out.append(b"[%s] TJ" % b"".join(part))
                part.clear()

        for n, item in enumerate(items):
            if isinstance(item, float):
                if abs(item) >= 0.0005:
                    part.append(b"%.3f" % item)
                continue
            if isinstance(item, bytes) and not item.startswith(b"/"):
                part.append(item)
                continue
            if isinstance(item, bytes):
                close()
                out.append(item)
                continue
            if n in starts:
                close()
                out.append(b"/Span <</ActualText <FEFF%s>>> BDC" % starts[n].encode("utf-16-be").hex().upper().encode())
            part.append(b"<%04X>" % item)
            if n in ends:
                close()
                out.append(b"EMC")
        close()
        return b"\n".join(out)


def correct(output):
    """Correct the PDF at this path. One that is not as expected stays as it is."""
    try:
        return change(output)
    except Exception as error:
        if DEBUG:
            raise
        # Never the message, which may hold text of the document
        print(f"left the letters of a PDF as they are: {type(error).__name__}", file=sys.stderr, flush=True)
        return False


def change(output):
    pdf = Pdf(output)
    fonts, pages = {}, []
    for number in pdf.places:
        head = pdf.object(number)
        if not re.search(rb"/Type /Page\b", head):
            continue
        listed = re.search(rb"/Font <<([^>]*)>>", head)
        contents = re.search(rb"/Contents \[ (\d+) 0 R \]", head)
        if not listed or not contents:
            continue
        own = {name.decode(): int(font) for name, font in re.findall(rb"/(F\d+) (\d+) 0 R", listed[1])}
        for font in own.values():
            if font not in fonts:
                fonts[font] = Font(pdf, font)
        pages.append((int(contents[1]), own))
    wrong = {number: font for number, font in fonts.items() if font.texts is not None}
    if not wrong:
        return False
    for font in wrong.values():
        font.space_width = width_of_space(font, pdf)
    objects = {}
    for content, own in pages:
        if any(font in wrong for font in own.values()):
            old = pdf.stream(content)
            new = Page({name: fonts[font] for name, font in own.items()}).written(old)
            if new != old:
                objects[content] = (new,)
    for font in wrong.values():
        objects.update(font.objects())
    info = re.search(rb"/Info (\d+) 0 R", pdf.trailer)
    if info:
        # PDF to Word of this site distrusts these scripts in files of x2t. This says that the letters are right.
        objects[int(info[1])] = re.sub(rb">>\s*$", b"/PDFumiLetters (1)\n>>", pdf.object(int(info[1])))
    pdf.update(objects)
    return True


def width_of_space(font, pdf):
    """In thousandths of the size, from the table of widths inside the font."""
    file = pdf.stream(int(re.search(rb"/FontFile2 (\d+) 0 R", pdf.object(int(re.search(rb"/FontDescriptor (\d+) 0 R", font.head)[1])))[1]))
    tables = {}
    for at in range(12, 12 + struct.unpack(">H", file[4:6])[0] * 16, 16):
        tag, _, offset, _ = struct.unpack(">4sIII", file[at:at + 16])
        tables[tag] = offset
    units = struct.unpack(">H", file[tables[b"head"] + 18:tables[b"head"] + 20])[0]
    count = struct.unpack(">H", file[tables[b"hhea"] + 34:tables[b"hhea"] + 36])[0]
    at = tables[b"hmtx"] + 4 * min(font.space_glyph, count - 1)
    return round(struct.unpack(">H", file[at:at + 2])[0] * 1000 / units)
