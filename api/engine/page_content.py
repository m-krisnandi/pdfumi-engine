"""Reads what a PDF page shows: pieces of text with their look, ruling lines, filled areas and pictures."""
import re
from collections import Counter, namedtuple

import pymupdf

import zawgyi
from marks import DOUBTFUL, NOTHING

# Doubt is for text from a picture that may have been read wrongly
Style = namedtuple("Style", "family size bold italic color underline strike script doubt", defaults=[False])
# A horizontal line is at y, from x to x. Dashed is False, "dashed" or "dotted".
Line = namedtuple("Line", "at start end width color dashed drawn")
Fill = namedtuple("Fill", "x0 y0 x1 y1 color")
Picture = namedtuple("Picture", "x0 y0 x1 y1 data")

# In points. A filled area thinner than this is a line.
THIN = 2.6
MIN_LINE = 4
MIN_PICTURE = 8
# Text of this size was made smaller to fit the paper
SMALL_PRINT = 6.5
WHITE = (255, 255, 255)

# Free fonts that were made to replace an Office font of the same width
OFFICE_FONTS = {
    "liberationsans": "Arial", "arimo": "Arial", "helvetica": "Arial", "nimbussans": "Arial", "arial": "Arial",
    "liberationserif": "Times New Roman", "tinos": "Times New Roman", "times": "Times New Roman",
    "timesroman": "Times New Roman", "nimbusroman": "Times New Roman", "timesnewroman": "Times New Roman",
    "liberationmono": "Courier New", "cousine": "Courier New", "courier": "Courier New", "couriernew": "Courier New",
    "nimbusmonops": "Courier New", "carlito": "Calibri", "caladea": "Cambria", "liberationsansnarrow": "Arial Narrow",
    "msmincho": "MS Mincho", "mspmincho": "MS PMincho", "msgothic": "MS Gothic", "mspgothic": "MS PGothic",
}
# Free Chinese, Japanese and Korean fonts, and the one that every Excel has instead
for _place, _serif, _sans in (
        ("jp", "MS PMincho", "MS PGothic"), ("sc", "SimSun", "Microsoft YaHei"), ("tc", "PMingLiU", "Microsoft JhengHei"),
        ("hk", "PMingLiU", "Microsoft JhengHei"), ("kr", "Batang", "Malgun Gothic")):
    for _start, _office in (("notoserif", _serif), ("notosans", _sans), ("sourcehanserif", _serif), ("sourcehansans", _sans)):
        OFFICE_FONTS[_start + _place] = OFFICE_FONTS[_start + "cjk" + _place] = _office
OFFICE_FONTS.update({"ipamincho": "MS Mincho", "ipapmincho": "MS PMincho", "ipagothic": "MS Gothic", "ipapgothic": "MS PGothic"})
WEIGHTS = re.compile(
    r"[-,_ ]?(Bold|W\d|Italic|Oblique|Regular|Roman|Medium|Semi[Bb]old|Demi[Bb]old|Extra[Bb]old|Light|Black|Heavy|Book|"
    r"Identity|BoldMT|ItalicMT|BoldItalicMT)+(MT)?(-H|-V)?$")
BOLD_NAME = re.compile(r"bold|black|heavy|demi|[- ]W[6-9]\b", re.IGNORECASE)
ITALIC_NAME = re.compile(r"italic|oblique", re.IGNORECASE)


def family_of(name, known={}):
    """The name that Excel knows a PDF font by, so ABCDEF+LiberationSans-Bold gives Arial."""
    if name not in known:
        plain = name.split("+", 1)[-1]
        while WEIGHTS.search(plain) and WEIGHTS.sub("", plain):
            plain = WEIGHTS.sub("", plain)
        plain = re.sub(r"(PSMT|PS|MT)$", "", plain) or plain
        key = re.sub(r"[^a-z]", "", plain.lower())
        spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", plain.replace("-", " ").replace("_", " ")).strip()
        known[name] = OFFICE_FONTS.get(key, spaced if spaced.isprintable() and spaced else "Arial")[:31]
    return known[name]


def rgb(value):
    if isinstance(value, (int, float)):
        value = (value,) * 3
    if len(value) == 1:
        value = tuple(value) * 3
    return tuple(max(0, min(255, round(part * 255))) for part in value[:3])


class Piece:
    """Text of one line and one column, as characters in reading order: (x0, x1, text, style)."""

    __slots__ = ("chars", "x0", "x1", "y0", "y1", "base", "size", "turn")

    def __init__(self, chars, y0, y1, base, size, turn=0):
        self.chars = chars
        self.x0 = min(c[0] for c in chars)
        self.x1 = max(c[1] for c in chars)
        self.y0, self.y1, self.base, self.size, self.turn = y0, y1, base, size, turn

    @property
    def text(self):
        return "".join(c[2] for c in self.chars)

    @property
    def middle(self):
        return (self.y0 + self.y1) / 2

    def part(self, chars):
        return Piece(chars, self.y0, self.y1, self.base, self.size, self.turn)


def trimmed(chars):
    start, end = 0, len(chars)
    while start < end and chars[start][2].isspace():
        start += 1
    while end > start and chars[end - 1][2].isspace():
        end -= 1
    return chars[start:end]


def split_at_gaps(chars, gap):
    """Words this far apart belong to different columns."""
    parts, part, last = [], [], None
    for char in chars:
        blank = char[2].isspace()
        if last is not None and not blank and max(char[0] - last[1], last[0] - char[1]) > gap:
            parts.append(part)
            part = []
        part.append(char)
        if not blank:
            last = char
    parts.append(part)
    return [p for p in map(trimmed, parts) if p]


def mend_ligatures(chars):
    """The Arabic letters lam and alef are drawn as one, and MuPDF gives the two in the wrong order."""
    for index in range(len(chars) - 1):
        one, two = chars[index], chars[index + 1]
        if two[2] == "\u0644" and one[2] in "\u0622\u0623\u0625\u0627" and one[1] - one[0] < 0.01:
            chars[index], chars[index + 1] = two, one


def enlargement(doc):
    """How much larger to read the pages, so that a sheet that was printed very small gets letters of a normal size."""
    sizes = Counter()
    for number in range(min(len(doc), 5)):
        for block in doc[number].get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    sizes[round(span["size"], 1)] += len(span["text"].strip())
    half, seen = sum(sizes.values()) / 2, 0
    for size in sorted(sizes):
        seen += sizes[size]
        if seen >= half and size > 0:
            return min(10 / size, 2.5) if size < SMALL_PRINT else 1
    return 1


SILENT = "\u200b\ufeff\u200e\u200f" + NOTHING + DOUBTFUL


def read_text(page, zoom=1):
    pieces = []
    seen = set()
    blocks = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]
    zawgyi.mend(blocks, page)
    for block in blocks:
        for line in block.get("lines", []):
            chars, sizes = [], []
            y0 = y1 = base = None
            direction = tuple(round(v) for v in line["dir"])
            for span in line["spans"]:
                size = round(span["size"] * zoom * 2) / 2 or 0.5
                name, flags = span["font"], span["flags"]
                style = Style(
                    family_of(name), size, bool(flags & 16 or BOLD_NAME.search(name)),
                    bool(flags & 2 or ITALIC_NAME.search(name)), span["color"] & 0xFFFFFF, False, False,
                    1 if flags & 1 else 0)
                for char in span["chars"]:
                    text = char["c"]
                    if text in SILENT or (ord(text[0]) < 32 and text != "\t"):
                        continue
                    text = " " if text in "\t\xa0" else text
                    cx0, cy0, cx1, cy1 = (value * zoom for value in char["bbox"])
                    origin = char["origin"][1] * zoom
                    if text != " ":
                        # Some programs print a letter twice to make it look bold
                        key = (text, round(cx0), round(origin), size)
                        if key in seen:
                            continue
                        seen.add(key)
                        y0 = cy0 if y0 is None else min(y0, cy0)
                        y1 = cy1 if y1 is None else max(y1, cy1)
                        sizes.append(size)
                        if base is None or not style.script:
                            base = origin
                    chars.append((cx0, cx1, text, style))
            if not sizes:
                continue
            mend_ligatures(chars)
            size = max(sizes)
            if direction in ((0, -1), (0, 1)):
                pieces.append(Piece(trimmed(chars), y0, y1, y1, size, 90 if direction == (0, -1) else 180))
                continue
            # The boxes of characters are higher than the letters
            y0, y1 = max(y0, base - size * 0.95), min(y1, base + size * 0.3)
            for part in split_at_gaps(chars, max(size, 6)):
                pieces.append(Piece(part, y0, y1, base, size))
    return pieces


def dash_of(path):
    """Whether the strokes of a line are long, or as short as dots."""
    strokes = [float(n) for n in re.findall(r"[\d.]+", path.get("dashes", "").split("]")[0])]
    if not strokes:
        return False
    return "dotted" if strokes[0] <= 2.2 * (path.get("width") or 0.5) else "dashed"


def read_drawings(page, zoom=1):
    """Horizontal lines, vertical lines, filled areas in the order in which they are painted, and round dots."""
    across, down, fills, dots = [], [], [], []
    area = page.rect * zoom

    def line(x0, y0, x1, y1, width, color, dashed=False):
        x0, x1 = sorted((x0, x1))
        y0, y1 = sorted((y0, y1))
        if y1 - y0 <= 1 and x1 - x0 >= MIN_LINE:
            across.append(Line((y0 + y1) / 2, x0, x1, width, color, dashed, True))
        elif x1 - x0 <= 1 and y1 - y0 >= MIN_LINE:
            down.append(Line((x0 + x1) / 2, y0, y1, width, color, dashed, True))

    for path in page.get_cdrawings():
        kind = path["type"]
        x0, y0, x1, y1 = (value * zoom for value in path["rect"])
        if kind in ("s", "fs") and path.get("stroke_opacity", 1) != 0:
            color = rgb(path.get("color") or (0,))
            width = (path.get("width") or 0.5) * zoom
            dashed = dash_of(path)
            if color != WHITE:
                for item in path["items"]:
                    if item[0] == "l":
                        line(*(value * zoom for value in (*item[1], *item[2])), width, color, dashed)
                    elif item[0] == "re":
                        a, b, c, d = (value * zoom for value in item[1])
                        for edge in ((a, b, c, b), (a, d, c, d), (a, b, a, d), (c, b, c, d)):
                            line(*edge, width, color, dashed)
        if kind in ("f", "fs") and path.get("fill") is not None and path.get("fill_opacity", 1) > 0.05:
            opacity = path.get("fill_opacity", 1)
            color = tuple(round(255 - (255 - part) * opacity) for part in rgb(path["fill"]))
            boxes = [tuple(value * zoom for value in item[1]) for item in path["items"] if item[0] == "re"]
            if any(item[0] == "c" for item in path["items"]) and max(x1 - x0, y1 - y0) < 8:
                if 1.5 < x1 - x0 and abs((x1 - x0) - (y1 - y0)) < 1:
                    dots.append((x0, y0, x1, y1, color))
                continue
            if not boxes and len(path["items"]) <= 12:
                boxes = [(x0, y0, x1, y1)]
            for a, b, c, d in boxes:
                a, b, c, d = max(a, area.x0), max(b, area.y0), min(c, area.x1), min(d, area.y1)
                wide, high = c - a, d - b
                if wide <= 0 or high <= 0:
                    continue
                if min(wide, high) <= THIN:
                    if color != WHITE and max(wide, high) >= MIN_LINE:
                        if wide > high:
                            across.append(Line((b + d) / 2, a, c, high, color, False, True))
                        else:
                            down.append(Line((a + c) / 2, b, d, wide, color, False, True))
                elif wide * high < 0.9 * area.width * area.height:
                    fills.append(Fill(a, b, c, d, color))
    return across, down, join_fills(fills), dots


def add_bullets(pieces, dots):
    """Browsers draw the bullets of a list instead of writing them."""
    for x0, y0, x1, y1, color in dots:
        middle = (y0 + y1) / 2
        right = [p for p in pieces if not p.turn and p.y0 < middle < p.y1 and 0 <= p.x0 - x1 < 1.5 * p.size]
        if right:
            text = min(right, key=lambda p: p.x0)
            number = color[0] << 16 | color[1] << 8 | color[2]
            style = text.chars[0][3]._replace(color=number, bold=False, italic=False, underline=False, strike=False)
            pieces.append(Piece([(x0, x1, "•", style)], text.y0, text.y1, text.base, text.size))


def join_fills(fills):
    """Word fills a cell in strips, one for each line of text."""
    joined = []
    for fill in fills:
        for index in range(len(joined) - 1, max(-1, len(joined) - 9), -1):
            other = joined[index]
            if other.color != fill.color:
                continue
            same_x = abs(other.x0 - fill.x0) < 1 and abs(other.x1 - fill.x1) < 1
            if same_x and fill.y0 <= other.y1 + 0.8 and other.y0 <= fill.y1 + 0.8:
                joined[index] = Fill(other.x0, min(other.y0, fill.y0), other.x1, max(other.y1, fill.y1), fill.color)
                break
        else:
            joined.append(fill)
    return joined


def read_pictures(page, zoom=1):
    pictures = []
    for info in page.get_image_info():
        box = pymupdf.Rect(info["bbox"]) & page.rect
        if box.is_empty or min(box.width, box.height) < MIN_PICTURE:
            continue
        # A picture behind the whole page is a background or a scan
        if box.width * box.height > 0.8 * page.rect.width * page.rect.height:
            continue
        pictures.append(Picture(*(value * zoom for value in box), page.get_pixmap(clip=box, dpi=150).tobytes("png")))
        if len(pictures) == 20:
            break
    return pictures


def underline(pieces, across):
    """Take lines under words out of the ruling lines, and note them in the look of the words."""
    rest = []
    by_row = sorted(across, key=lambda line: line.at)
    for line in by_row:
        found = False
        for piece in pieces:
            if piece.turn or line.width > piece.size * 0.15 + 0.5:
                continue
            distance = line.at - piece.base
            under = 0 <= distance <= piece.size * 0.25
            through = piece.size * 0.15 <= -distance <= piece.size * 0.4
            if not (under or through) or line.start < piece.x0 - 2 or line.end > piece.x1 + 2:
                continue
            found = True
            piece.chars = [
                (c[0], c[1], c[2], c[3]._replace(underline=c[3].underline or under, strike=c[3].strike or through))
                if line.start - 1 <= (c[0] + c[1]) / 2 <= line.end + 1 else c for c in piece.chars]
        if not found:
            rest.append(line)
    return rest
