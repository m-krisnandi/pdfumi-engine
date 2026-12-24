"""Puts the letters of Arabic, Hebrew and Burmese lines in the order in which people type them."""
import re
import unicodedata

import pymupdf

import zawgyi
from marks import DOUBTFUL, NOTHING

RTL = re.compile(r"[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]")
FORMS = re.compile(r"[\ufb1d-\ufdf9\ufdfc\ufe70-\ufefc]")
BURMESE = re.compile(r"[\u1000-\u109f\ua9e0-\ua9fe\uaa60-\uaa7f]")
# Texts further apart than this, as a share of the size, belong to different columns
WIDE_GAP = 1.6
DOUBTFUL_COLORS = set()  # Of the words that `take_marks` found
TEXT_ONLY = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
OPEN, CLOSE = "([{<«", ")]}>»"
SHADDA = "\u0651"
# Letters and digits of Arabic, Persian and Urdu that look the same in some place of a word. A font names only one of them.
TWINS = ["\u064a\u06cc\u0649", "\u0647\u06c1\u06be\u06d5", "\u0643\u06a9"] + [chr(0x660 + n) + chr(0x6f0 + n) for n in range(10)]
# Macs write Persian letters into Arabic text, where a search for the Arabic word then finds nothing
ARABIC_ONLY, NOT_ARABIC = "\u0629\u064a\u0643", "\u067e\u0686\u0698\u06af\u0679\u0688\u0691\u06ba\u06d2\u06c1"
AS_ARABIC = {0x6cc: 0x64a, 0x6be: 0x647, 0x6a9: 0x643}
# and Arabic letters and digits into Persian and Urdu text
URDU, PERSIAN = "\u0679\u0688\u0691\u06ba\u06d2", "\u067e\u0686\u0698\u06af"
OTHER_LANGUAGE = re.compile("(?![\u067e\u0686\u0698\u06af\u06a9\u06cc\u06be])[\u0671-\u06d3\u06d5]")
AS_URDU, AS_PERSIAN = {0x647: 0x6c1}, {0x6be: 0x647}
AS_EASTERN_DIGITS = {0x660 + n: 0x6f0 + n for n in range(10)}
# A number keeps its order, with one of these signs inside it. After an Arabic letter a dash does not count:
# 0812-3456 is drawn as 3456-0812 there.
BETWEEN_DIGITS = ".,:/\u066b\u066c\u060c"
BESIDE_DIGITS = "%$+-#\u00b0\u20ac\u00a3\u20aa"


def is_rtl(text):
    return bool(RTL.search(text)) and unicodedata.bidirectional(text[0]) not in ("AN", "EN")


def is_mark(text):
    return unicodedata.category(text[0]) == "Mn"


def is_latin(text):
    return unicodedata.bidirectional(text[0]) == "L"


def is_digit(text):
    return unicodedata.bidirectional(text[0]) in ("EN", "AN")


def right_to_left(blocks):
    """Whether most letters of a page belong to a script that runs from right to left."""
    count = {True: 0, False: 0}
    for char in (c["c"] for b in blocks for l in b.get("lines", []) for s in l["spans"] for c in s["chars"]):
        if char.isalpha():
            count[bool(RTL.match(char))] += 1
    return count[True] > count[False]


def text_of(blocks):
    return "".join(c["c"] for block in blocks for line in block.get("lines", []) for span in line["spans"] for c in span["chars"])


def mend(blocks, page=None, flags=0):
    """Changes the lines of a page from `get_text("rawdict")`. Lines in other scripts stay as they are."""
    text = text_of(blocks)
    if NOTHING in text or DOUBTFUL in text:
        take_marks(blocks)
    if BURMESE.search(text):
        if page is not None:
            zawgyi.mend(blocks, page)
        mend_burmese(blocks)
    if RTL.search(text):
        glyphs = []
        if page is not None:
            # A program can add the text of a word beside its glyphs, and MuPDF then no longer tells where each letter stands
            flags = flags & ~pymupdf.TEXT_CID_FOR_UNKNOWN_UNICODE | pymupdf.TEXT_IGNORE_ACTUALTEXT | pymupdf.TEXT_PRESERVE_LIGATURES
            glyphs = page.get_text("rawdict", flags=flags)["blocks"]
        mend_rtl(blocks, glyphs)
    return blocks


def take_marks(blocks):
    """Leaves out the signs of `marks`, and gives doubtful words a colour of their own that nobody sees."""
    for block in blocks:
        for line in block.get("lines", []):
            chars, doubtful = letters(line), set()
            for place, (char, _) in enumerate(chars):
                if char["c"] == DOUBTFUL:
                    start = end = place
                    while start and not chars[start - 1][0]["c"].isspace():
                        start -= 1
                    while end < len(chars) and not chars[end][0]["c"].isspace():
                        end += 1
                    doubtful |= set(range(start, end))
            other = {id(span): {**span, "color": span["color"] ^ 1} for span in line["spans"]}
            DOUBTFUL_COLORS.update(other[id(span)]["color"] for place, (_, span) in enumerate(chars) if place in doubtful)
            kept = [(char, other[id(span)] if place in doubtful else span) for place, (char, span) in enumerate(chars)
                    if char["c"] not in (NOTHING, DOUBTFUL)]
            line.update(rebuilt(line, kept))
        if "lines" in block:
            block["lines"] = [line for line in block["lines"] if line["spans"]]


def letters(line):
    """The characters of a line, each with the span it came from."""
    return [(char, span) for span in line["spans"] for char in span["chars"]]


def rebuilt(line, chars):
    """The line with these characters, in spans of one look."""
    spans = []
    for char, span in chars:
        if spans and spans[-1][0] is span:
            spans[-1][1].append(char)
        else:
            spans.append((span, [char]))
    made = []
    for span, own in spans:
        box = pymupdf.Rect()
        for char in own:
            box |= pymupdf.Rect(char["bbox"])
        made.append({**span, "chars": own, "bbox": tuple(box), "origin": own[0]["origin"]})
    box = pymupdf.Rect()
    for span in made:
        box |= pymupdf.Rect(span["bbox"])
    return {**line, "spans": made, "bbox": tuple(box)}


def is_level(line):
    return abs(line["dir"][1]) < 0.01 and line["dir"][0] > 0 and not line["wmode"] and any(s["chars"] for s in line["spans"])


def base_of(line):
    return line["spans"][0]["chars"][0]["origin"][1]


def size_of(line):
    return max(span["size"] for span in line["spans"])


# Hebrew and Arabic


def rows_of(blocks):
    """The level lines of a page, together with those beside them."""
    places = [(block, line) for block in blocks for line in block.get("lines", []) if is_level(line)]
    rows = []
    for block, line in sorted(places, key=lambda place: base_of(place[1])):
        near = 0.3 * size_of(line)
        row = next((r for r in reversed(rows[-6:]) if abs(base_of(r[0][1]) - base_of(line)) < near), None)
        if row:
            row.append((block, line))
        else:
            rows.append([(block, line)])
    return rows


def mend_rtl(blocks, glyphs):
    """Joins the parts of each line, which MuPDF cuts where the direction changes, and sorts their letters."""
    text = text_of(blocks)
    known, spaced = set(text), has_spaces(blocks)
    mostly = right_to_left(blocks)
    drawn = [[pair for _, line in row for pair in letters(line)] for row in rows_of(glyphs)]
    for row in rows_of(blocks):
        chars = [pair for _, line in row for pair in letters(line)]
        if not any(RTL.search(char["c"]) for char, _ in chars):
            if mostly:
                for block, line in row:
                    place = next(n for n, other in enumerate(block["lines"]) if other is line)
                    block["lines"][place] = with_space_after(end_at_the_left(line))
            continue
        glyph_by_glyph = better(chars, drawn, known)
        # In a script that slants, a letter without a width of its own is still a letter of its own
        slanting = bool(drawn) and len(glyph_by_glyph) == len(chars) and glyph_by_glyph[0][1] is chars[0][1]
        chars = glyph_by_glyph
        home, first = row[0]
        for block, line in row:
            block["lines"] = [other for other in block["lines"] if other is not line]
        chars = [({**char, "number": number}, span) for number, (char, span) in enumerate(chars)]
        for part in split([pair for pair in chars if not (spaced and pair[0].get("synthetic"))]):
            if any(RTL.search(char["c"]) for char, _ in part):
                part = logical(part, slanting)
            line = rebuilt(first, part)
            home["lines"].append(with_space_after(end_at_the_left(line) if mostly else line))
    for block in blocks:
        if block.get("lines"):
            box = pymupdf.Rect()
            for line in block["lines"]:
                box |= pymupdf.Rect(line["bbox"])
            block["bbox"] = tuple(box)
    blocks[:] = [block for block in blocks if block["type"] == 1 or block["lines"]]
    text = text_of(blocks)
    twins = twins_for(text)
    if twins:
        for block in blocks:
            for line in block.get("lines", []):
                for char, _ in letters(line):
                    char["c"] = char["c"].translate(twins)


def twins_for(text):
    """Which letters of this page stand for their twins in its own language."""
    def has(some):
        return any(letter in text for letter in some)

    if has(ARABIC_ONLY) and not has(NOT_ARABIC):
        return AS_ARABIC
    twins = {}
    if has(URDU):
        twins = AS_URDU
    elif has(PERSIAN) and not has(ARABIC_ONLY) and not OTHER_LANGUAGE.search(text):
        twins = AS_PERSIAN
    return {**twins, **AS_EASTERN_DIGITS} if re.search("[\u06f0-\u06f9]", text) else twins


def has_spaces(blocks):
    """Whether the text itself holds the spaces between the words. MuPDF adds some where letters only leave a gap."""
    chars = [c for block in blocks for line in block.get("lines", []) for span in line["spans"] for c in span["chars"]]
    return sum(c["c"] == " " and not c.get("synthetic") for c in chars) > 0.08 * len(chars)


def better(chars, drawn, known):
    """The same line as single glyphs, when the font names enough of them."""
    base, size = chars[0][0]["origin"][1], chars[0][1]["size"]
    left, right = min(c["bbox"][0] for c, _ in chars), max(c["bbox"][2] for c, _ in chars)
    line = next((l for l in drawn if abs(l[0][0]["origin"][1] - base) < 0.3 * size), None)
    if not line or abs(min(c["bbox"][0] for c, _ in line) - left) > size or abs(max(c["bbox"][2] for c, _ in line) - right) > size:
        return chars
    unknown = [char["bbox"] for char, _ in line if char["c"] == "\ufffd"]
    if len(unknown) > 0.15 * len(line):
        # MuPDF gives the number of a glyph without a name as a letter
        named = [c["c"].isspace() or is_rtl(c["c"]) or not any(abs(c["bbox"][0] - b[0]) + abs(c["bbox"][2] - b[2]) < 0.1 for b in unknown)
                 for c, _ in chars]
        return chars if all(named) else [(c if known_one else {**c, "c": "\u25a1"}, span) for (c, span), known_one in zip(chars, named)]
    result = []
    for char, span in line:
        x0, _, x1, _ = char["bbox"]
        at = middle(char)
        if char["c"] == "\ufffd":
            # The letters of one glyph follow each other backwards
            inside = [pair[0] for pair in chars if x0 - 0.15 <= middle(pair[0]) <= x1 + 0.15 and is_rtl(pair[0]["c"])]
            own = [other for other in inside if middle(other) < x1 - 0.15]
            inside = own if any(not is_mark(other["c"]) for other in own) else inside
            text = "".join(other["c"] for other in inside if other["bbox"][2] - other["bbox"][0] < x1 - x0 + 0.01)
            # A letter that the font does not name stays visible as one, instead of leaving a word that looks right
            result.append(({**char, "c": text[::-1] or "\u25a1"}, span))
            continue
        text = plain(char)
        if is_mark(text or "a") and any(box[0] - 0.01 <= at <= box[2] + 0.01 for box in unknown):
            continue
        for twins in TWINS:
            if text in twins and text and text not in known:
                here = [pair[0]["c"] for pair in chars if pair[0]["c"] in twins and abs(middle(pair[0]) - at) < 0.3]
                text = next(iter(here or [twin for twin in twins if twin in known]), text)
                char = {**char, "c": text}
        result.append((char, span))
    return result


def with_space_after(line):
    """The next line can go on with the same paragraph, and pdf2docx only adds a space between Latin words."""
    char, span = letters(line)[-1]
    if not char["c"].isspace():
        x1 = char["bbox"][2]
        span["chars"].append({**char, "c": " ", "bbox": (x1, char["bbox"][1], x1, char["bbox"][3])})
    return line


def end_at_the_left(line):
    """A Latin end of a line that runs to the left: its full stop is drawn first, and typed last."""
    chars = letters(line)
    texts = [char["c"] for char, _ in chars]
    if len(chars) < 3 or texts[0] not in ".!?:,;" or not (is_latin(texts[1]) or is_digit(texts[1])) or texts[-1] in ".!?:,;":
        return line
    return rebuilt(line, chars[1:] + chars[:1])


def middle(char):
    return (char["bbox"][0] + char["bbox"][2]) / 2


def split(chars):
    """The characters from left to right, cut at wide gaps."""
    # A sort keeps the order of what stands at one place
    chars = sorted((pair for pair in chars if pair[0]["c"] not in "\u200b\u200e\u200f\u202a\u202b\u202c\ufeff"),
                   key=lambda pair: middle(pair[0]))
    parts, end = [], None
    for char, span in chars:
        if not char["c"].isspace():
            if end is None or char["bbox"][0] - end > WIDE_GAP * span["size"]:
                parts.append([])
            end = max(char["bbox"][2], end or 0)
        if parts:
            parts[-1].append((char, span))
    for part in parts:
        while part and part[-1][0]["c"].isspace():
            part.pop()
    return [part for part in parts if part]


def plain(char):
    """Letters in the shape for their place in a word, and joined letters, as normal letters."""
    text = char["c"]
    return "".join(c for c in unicodedata.normalize("NFKC", text) if c != " ") if FORMS.match(text) else text


def clusters(part, slanting=False):
    """Letters from left to right, each with the marks above and below it: (characters, their span)."""
    groups, small = [], []
    for char, span in part:
        number, text = char["number"], plain(char)
        wide = char["bbox"][2] - char["bbox"][0] > 0.01
        if is_mark(text):
            small.append((number, text, char, span))
        elif not wide and text.isspace():
            continue
        elif not wide and is_rtl(text):
            small.append((number, text, char, span))
        else:
            groups.append([number, text, char, span])
    homes = [group for group in groups if is_rtl(group[1])]
    joined = {}
    for number, text, char, span in small:
        at = middle(char)
        if is_mark(text):
            # A mark between two letters belongs to the right one, which comes first
            home = min(homes, key=lambda g: (round(max(g[2]["bbox"][0] - at, at - g[2]["bbox"][2], 0), 1), -g[2]["bbox"][0]), default=None)
        else:
            # The further letters of one glyph have no width, and stand at its right edge
            home = next((g for g in homes if abs(g[2]["bbox"][2] - at) < 0.02), None)
            if slanting and home and not (home[1] == "\u0644" and text in "\u0622\u0623\u0625\u0627"):
                home = None
        if home is None or max(home[2]["bbox"][0] - at, at - home[2]["bbox"][2]) > span["size"]:
            groups.append([number, text, char, span])
        else:
            joined.setdefault(id(home), []).append((number, text, at))
    result = []
    for number, text, char, span in groups:
        typed = list(text)
        further = [item for item in joined.get(id(char), [])] or joined.get(next((id(g) for g in homes if g[2] is char), None), [])
        more = sorted((item for item in further if not is_mark(item[1])), key=lambda item: abs(item[0] - number))
        typed += [item[1] for item in more]
        count, (x0, _, x1, _) = len(typed), char["bbox"]
        marks = [[] for _ in typed]
        for _, mark, at in sorted((item for item in further if is_mark(item[1])), key=lambda item: item[1][0] != SHADDA):
            # On joined letters a mark belongs to the letter it stands over
            place = min(max(int((x1 - at) / (x1 - x0) * count), 0), count - 1) if x1 > x0 else 0
            marks[place].append(mark)
        result.append((middle(char), "".join(letter + "".join(own) for letter, own in zip(typed, marks)), char, span))
    return [group[1:] for group in sorted(result, key=lambda group: group[0])]


def logical(part, slanting=False):
    groups = clusters(part, slanting)
    texts = [text for text, _, _ in groups]
    # From the right to the left, and then each piece of Latin text and each number back again
    order = list(range(len(groups)))[::-1]
    result, index, strong = [], 0, "AL" if any(unicodedata.bidirectional(t[0]) == "AL" for t in texts) else "R"
    while index < len(order):
        end = left_to_right(texts, order, index, strong)
        if end > index:
            piece = order[index:end][::-1]
            if any(is_latin(texts[place]) for place in piece):
                strong = "L"
            result += piece
            index = end
        else:
            kind = unicodedata.bidirectional(texts[order[index]][0])
            strong = kind if kind in ("AL", "R") else strong
            result.append(order[index])
            index += 1
    return mirrored([({**char, "c": letter}, span) for place in result for text, char, span in [groups[place]] for letter in text])


def left_to_right(texts, order, start, strong):
    """The end of the Latin text or number that starts here, or the start itself."""
    piece, end, latin = start, start, False
    # Latin text runs on until the next Hebrew or Arabic letter, but does not begin or end with a sign
    if not (is_latin(texts[order[start]]) or is_digit(texts[order[start]])):
        beside = strong != "AL" and texts[order[start]] in BESIDE_DIGITS
        if not (beside and start + 1 < len(order) and is_digit(texts[order[start + 1]])):
            return start
    while piece < len(order) and not is_rtl(texts[order[piece]]):
        text = texts[order[piece]]
        piece += 1
        if is_latin(text):
            latin, end = True, piece
        elif is_digit(text) and latin:
            end = piece
    if latin:
        return end
    end = start + 1
    while end < len(order):
        text = texts[order[end]]
        after = texts[order[end + 1]] if end + 1 < len(order) else " "
        if is_digit(text):
            end += 1
        elif is_digit(after) and is_digit(texts[order[end - 1]]) and (text in BETWEEN_DIGITS or strong != "AL" and text in "+-"):
            end += 2
        elif strong != "AL" and text in BESIDE_DIGITS and text not in "+-" and is_digit(texts[order[end - 1]]):
            end += 1
        else:
            break
    return end


def mirrored(chars):
    """Some programs name the bracket that is drawn, and not the one that was typed. A pair then starts with the closing one."""
    texts = [char["c"] for char, _ in chars]
    brackets = [text for text in texts if text in OPEN + CLOSE]
    # A single closing bracket can belong to one on the line before
    if not brackets or brackets[0] in OPEN or not any(text in OPEN for text in brackets):
        return chars
    swap = dict(zip(OPEN + CLOSE, CLOSE + OPEN))
    return [({**char, "c": swap.get(char["c"], char["c"])}, span) for char, span in chars]


# Text that a PDF names wrongly

# These end a word. An alef cannot follow another, and no letter has a sign for nothing.
INSIDE_WORD = re.compile("[\u0629\u0649\u064b-\u064d](?=[\u0621-\u064a])|\u0627\u0627|[\u0000-\u0008\u25a1\ufffd](?=[\u0621-\u064a])|(?<=[\u0621-\u064a])[\u0000-\u0008\u25a1\ufffd]")


def problem(text):
    """
    Why the text of a page cannot be trusted. "zawgyi": Burmese in the old encoding, which other programs read
    as Burmese with wrong signs. "letters": the PDF tells wrong letters for its glyphs. None if all seems well.
    """
    burmese = len(BURMESE.findall(text))
    if burmese > 20:
        if len(OLD_SIGN.findall(text)) > 0.02 * burmese and OLD_LETTER.search(text):
            return "zawgyi"
        if len(LOOSE_SIGN.findall(text)) > 0.02 * burmese:
            return "letters"
    arabic = len(re.findall("[\u0621-\u06d3]", text))
    if arabic > 20 and len(INSIDE_WORD.findall(text)) > 0.02 * arabic:
        return "letters"
    return None


def has_right_letters(doc):
    """Whether converter/pdf_letters.py of this site corrected the letters of this PDF."""
    kind, info = doc.xref_get_key(-1, "Info")
    return kind == "xref" and doc.xref_get_key(int(info.split()[0]), "PDFumiLetters")[0] != "null"


def problem_of(doc, pages, mended=False):
    """The worst problem with the text of these pages, see `problem`. "converted" stands for Zawgyi that becomes Unicode."""
    converted = False
    # This program numbers the letters of a word backwards, for each script that it has to shape
    backwards = (not mended and (doc.metadata or {}).get("producer", "").startswith("ONLYOFFICE")
                 and not has_right_letters(doc))
    for page in pages:
        text = page.get_text()
        if BURMESE.search(text) and zawgyi.can_convert() and zawgyi.fonts_of(doc):
            blocks = page.get_text("rawdict", flags=TEXT_ONLY)["blocks"]
            before = text_of(blocks)
            zawgyi.mend(blocks, page)
            text = text_of(blocks)
            converted = converted or text != before
        found = "letters" if backwards and (RTL.search(text) or BURMESE.search(text)) else problem(text)
        if found == "letters" and not backwards and BURMESE.search(text):
            # Signs that MuPDF gives twice look like a fault too, until they are mended
            blocks = page.get_text("rawdict", flags=TEXT_ONLY)["blocks"]
            mend(blocks, page, TEXT_ONLY)
            found = problem(text_of(blocks))
        if found:
            return found
    return "converted" if converted else None


# Burmese

CONSONANT = "[\u1000-\u102a\u103f\u104e\u1050-\u1055\u105a-\u105d\u1061\u1065\u1066\u106e-\u1070\u1075-\u1081]"
MARKS = "[\u102b-\u103e\u1056-\u1059\u105e-\u1060\u1062-\u1064\u1067-\u106d\u1071-\u1074\u1082-\u108d]"
E, RA = "\u1031", "\u103c"
# The e and the ra stand left of their consonant on paper, and after it in the text
DRAWN_FIRST = re.compile(f"({E}?)({RA}?)({CONSONANT}(?:\u1039{CONSONANT})*)(\u103b?)")
# Zawgyi uses the sign for stacked letters to end a syllable, and writes the ra before its consonant as another letter
OLD_SIGN = re.compile(f"\u1039(?!{CONSONANT})|(?<![\u1000-\u109f])\u103b(?={CONSONANT})")
OLD_LETTER = re.compile(f"[\u1060-\u1097]|(?<![\u1000-\u109f])\u103b(?={CONSONANT})")
LOOSE_SIGN = re.compile("(?<![\u1000-\u109f])[\u102b-\u1030\u1032-\u103e]|\u1039(?!" + CONSONANT + ")|[\u102d-\u1030\u1032\u1036][\u103b-\u103e]|\u1031[\u103b-\u103e]")
DOUBLED = re.compile("([\u102b-\u103e]{1,3})\\1")
OUT_OF_PLACE = re.compile(f"(?<![\u1000-\u102a\u1039\u103b-\u103f\u1050-\u1055\u105a-\u1061\u1065\u1066\u106e-\u1070\u1075-\u1081]){E}(?={CONSONANT}|{RA})")
IN_PLACE = re.compile(f"{E}(?!{CONSONANT}|{RA})")


def mend_burmese(blocks):
    if problem(text_of(blocks)) == "zawgyi":
        return
    for block in blocks:
        joined = []
        for line in block.get("lines", []):
            last = joined[-1] if joined else None
            if last and follows(last, line):
                joined[-1] = rebuilt(last, letters(last) + letters(line))
            else:
                joined.append(line)
        if "lines" in block:
            block["lines"] = joined
    lines = [line for block in blocks for line in block.get("lines", []) if any(BURMESE.search(c["c"]) for c, _ in letters(line))]
    texts = ["".join(char["c"] for char, _ in letters(line)) for line in lines]
    # The text has an e only after its consonant. Where it stands before one, this page tells the order of the glyphs.
    drawn = sum(len(OUT_OF_PLACE.findall(text)) - len(IN_PLACE.findall(text)) for text in texts) > 0
    for block in blocks:
        for number, line in enumerate(block.get("lines", [])):
            chars = letters(line)
            if any(BURMESE.search(char["c"]) for char, _ in chars):
                line = rebuilt(line, burmese(chars, drawn))
                # Burmese has spaces between phrases, and none where a line happens to end
                block["lines"][number] = with_space_after(line) if letters(line)[-1][0]["c"] in "\u104a\u104b" else line


def follows(last, line):
    if not (is_level(last) and is_level(line)):
        return False
    size = size_of(line)
    # MuPDF often ends a line after the e sign, and leaves a gap there that is not on the page
    gap = 1.3 if letters(last)[-1][0]["c"] == E else 0.6
    if abs(base_of(last) - base_of(line)) > 0.1 * size or abs(line["bbox"][0] - last["bbox"][2]) > gap * size:
        return False
    return bool(BURMESE.search(letters(last)[-1][0]["c"]) or BURMESE.search(letters(line)[0][0]["c"]))


def burmese(chars, drawn):
    # One place in the text for each character
    chars = [({**char, "c": letter}, span) for char, span in chars for letter in char["c"]]
    text = "".join(char["c"] for char, _ in chars)
    if drawn:
        order = list(range(len(chars)))
        for found in DRAWN_FIRST.finditer(text):
            e, ra, stack, ya = (list(range(*found.span(part))) for part in (1, 2, 3, 4))
            if e or ra:
                after = found.end()
                medials = []
                while after < len(text) and text[after] in "\u103d\u103e":
                    medials.append(after)
                    after += 1
                order[found.start():after] = stack + ya + ra + medials + e
        chars = [chars[place] for place in order]
        text = "".join(char["c"] for char, _ in chars)
        while (at := text.find("\u1036\u102f")) >= 0:
            chars[at], chars[at + 1] = chars[at + 1], chars[at]
            text = "".join(char["c"] for char, _ in chars)
    while found := DOUBLED.search(text):
        # A glyph can stand for several letters, and a sign is then read twice
        start, end = found.start(), found.start() + len(found[1])
        chars, text = chars[:start] + chars[end:], text[:start] + text[end:]
    # A sign without a width can come from a font of its own, and pdf2docx leaves out what has no width
    for place in range(1, len(chars)):
        if re.match(MARKS, text[place]) and not chars[place - 1][0]["c"].isspace():
            chars[place] = (chars[place][0], chars[place - 1][1])
    return chars
