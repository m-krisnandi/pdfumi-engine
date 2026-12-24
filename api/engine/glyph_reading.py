"""
Finds the letters of fonts that no table knows by reading the page. Tesseract reads the picture, and every glyph gets the
letter that most of its places in the text agree on. The layout, sizes and positions stay those of the PDF.
"""
import os
import re
import statistics
import tempfile
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

import cv2
import pymupdf

import scan_content

MAX_ROWS = 150
TALL = 42  # Pixels for the size of the letters, which Tesseract reads best
EDGE = 12
CHECKED = 12  # Rows
TINY = 4  # Points. Nobody can read letters of this size, and neither can Tesseract
MIXED = 0.24  # Good files have up to 0.19, those with exchanged letters 0.29 and more
FAR = re.compile("[\u0621-\u064a\u066e-\u06d5\u3041-\u30ff\u4e00-\u9fff]")
ARABIC, ASIAN = re.compile("[\u0600-\u06ff]"), re.compile("[\u3041-\u30ff\u4e00-\u9fff]")
SURE = 40  # Percent
ENOUGH = 5  # Places in the text for one glyph
AGREE = 0.7
LATIN, JAPANESE = "eng+ind", "jpn+eng"
# How often letters appear in English and Indonesian text, in percent
USUAL = dict(zip("abcdefghijklmnopqrstuvwxyz", (14.3, 2.1, 1.8, 4.3, 10.4, 1.3, 2.9, 4.4, 7.4, .5, 2.9, 3.6, 3.2, 8.3, 5, 2.3, .1, 5.4, 5.4, 7.4, 3.8, .6, 1.3, .1, 1.7, .1)))
USUAL_ARABIC = dict(zip("\u0627\u0644\u064a\u0645\u0648\u0646\u0631\u062a\u0628\u0639\u062f\u0647\u0633\u0641\u0643\u0642\u062d\u062c\u0634\u0629\u0623\u0635\u062e\u0625\u0649\u0630\u0636\u0637\u0632\u062b\u0626\u0621\u063a\u0638",
                        (13, 12, 7, 6.2, 6, 6.4, 5.2, 4.4, 3.9, 3.7, 3.4, 4.5, 2.6, 2.9, 2.4, 2.6, 2, 1.4, 1, 2.2, 2, 1, 1, .9, 1, .9, .7, .8, .7, .6, .4, .4, .5, .2)))
# Persian and Urdu write some letters with numbers of their own
ALIKE = str.maketrans("\u06cc\u06a9\u06c1\u06be\u06d2", "\u064a\u0643\u0647\u0647\u064a")
USUAL_KANA = dict(zip("\u306e\u306b\u306f\u3092\u305f\u3067\u3057\u3044\u3066\u3068\u308b\u307e\u3059\u304c\u306a\u304b\u308a\u3063\u308c\u3053\u3055\u304f\u3089\u3042\u3093\u304d\u3082\u3046\u3064\u305b\u3060\u3088\u3051\u3048\u304a\u308f\u3069\u307f\u3081\u305d",
                      (7.5, 6, 5, 6, 4.2, 5, 5, 4.6, 4, 3, 3.6, 4.2, 4, 3, 2.7, 2.4, 2.2, 1.2, 1.8, 2, 2.2, 2, 1.5, 1.2, 1.6, 1.9, 1.3, 1.2, 1.1, .9, 1.3, .9, .8, .7, .9, .5, .5, .6, .6, .5)))
SIGNS = re.compile("[!-/:-@\\[-`{-~]")


def looks_wrong(text):
    """Whether the text of a font can hardly be writing. Only a reason to look at the page, which decides."""
    if mixture(text) > MIXED:
        return True
    text = re.sub(r"\s", "", text)
    if len(text) < 12:
        return False
    # Symbol fonts such as Wingdings have numbers of their own from U+E000 on, which is no fault
    odd = sum(c == "\ufffd" or ord(c) < 32 or "\x7f" <= c <= "\x9f" for c in text)
    if odd > 0.05 * len(text):
        return True
    signs = len(SIGNS.findall(re.sub(r"([-_.*=/])\1+", "", text)))
    if signs > 0.3 * len(text) and len(set(SIGNS.findall(text))) > 8:
        return True
    plain = unicodedata.normalize("NFKC", text.lower()).translate(ALIKE)
    return any(likeness(plain, usual, share) < least for usual, share, least in ((USUAL, 0.5, 0.72), (USUAL_ARABIC, 0.4, 0.6), (USUAL_KANA, 0.2, 0.6)))


def mixture(text):
    """How often letters of two scripts, or letters and numbers, touch in Arabic or Japanese text, as a share of its letters."""
    kinds = ["l" if c.isascii() and c.isalnum() else "o" if FAR.match(c) else " " for c in unicodedata.normalize("NFKC", text)]
    if kinds.count("o") < 60:
        return 0
    return sum({a, b} == {"l", "o"} for a, b in zip(kinds, kinds[1:])) / (len(kinds) - kinds.count(" "))


def likeness(text, usual, share):
    """How much the letters of a text occur as often as they usually do, up to 1, which also stands for a text that does not tell."""
    letters = Counter(c for c in text if c in usual)
    total = sum(letters.values())
    if total < 60 or total < share * len(text):
        return 1
    return sum(letters[c] * usual[c] for c in usual) / (sum(n * n for n in letters.values()) * sum(n * n for n in usual.values())) ** 0.5


def rows_of(page, fonts, drawn=False):
    """The level rows of the page that hold glyphs of these fonts, each as [(left, right, base, size, [(font, glyph)])]."""
    chars = []
    for span in page.get_texttrace():
        if abs(span["dir"][1]) < 0.01 and span["dir"][0] > 0 and (drawn or span["type"] != 3):
            for code, glyph, origin, box in span["chars"]:
                chars.append((origin[1], box[0], box[2], span["size"], span["font"], glyph, origin[0]))
    rows = defaultdict(list)
    for char in chars:
        rows[round(char[0])].append(char)
    result = []
    for row in rows.values():
        row.sort(key=lambda char: char[6])
        words, word = [], []
        for char in row + [None]:
            if word and (not char or char[1] - word[-1][2] > 0.13 * char[3] or fonts.is_space(char[4], char[5])):
                words.append((word[0][1], word[-1][2], word[0][0], max(c[3] for c in word), [(c[4], c[5]) for c in word]))
                word = []
            if char and not fonts.is_space(char[4], char[5]):
                word.append(char)
        # Columns side by side are rows of their own
        part = []
        for word in words + [None]:
            if part and (not word or word[0] - part[-1][1] > 2 * word[3]):
                if any(glyph[0] in fonts.names for w in part for glyph in w[4]):
                    result.append(part)
                part = []
            if word:
                part.append(word)
    return result


def page_disagrees(doc, names):
    """Whether the picture of the pages shows other letters than the text of these fonts, from a few rows of it."""
    fonts, stored, chosen = Fonts(dict.fromkeys(names, ())), {}, []
    text = ""
    for page in doc:
        for span in page.get_texttrace():
            if span["font"] in fonts.names:
                for code, glyph, *_ in span["chars"]:
                    stored[span["font"], glyph] = chr(code) if code > 0 else "\ufffd"
                    text += stored[span["font"], glyph]
        rows = [row for row in rows_of(page, fonts, True) if max(word[3] for word in row) > TINY
                and sum(glyph[0] in fonts.names for word in row for glyph in word[4]) > 5]
        chosen += [(page, row) for row in sorted(rows, key=lambda row: -len(row))[:max(4, CHECKED // len(doc))]]
        if len(chosen) >= CHECKED:
            break
    if not chosen:
        return False
    plain = unicodedata.normalize("NFKC", text).translate(ALIKE)
    if len(ARABIC.findall(plain)) > 0.3 * len(plain):
        # Tesseract has no data for this script here, so the letters alone have to tell
        return mixture(text) > MIXED or likeness(plain, USUAL_ARABIC, 0.4) < 0.6 or text.count("\ufffd") > 0.05 * len(text)
    with tempfile.TemporaryDirectory() as folder:
        pairs = read_rows(chosen[:CHECKED], JAPANESE if ASIAN.search(text) else LATIN, folder)
    right = total = 0
    seen = []
    for glyphs, read in pairs:
        if not all(glyph in stored for glyph in glyphs):
            continue
        ours = unicodedata.normalize("NFKC", "".join(stored[glyph] for glyph in glyphs)).lower()
        right += 2 * sum(part.size for part in SequenceMatcher(None, ours, read.lower(), False).get_matching_blocks())
        total += len(ours) + len(read)
        seen.append(read)
    if total < 20 or looks_wrong(" ".join(seen)):
        # Tesseract cannot read the picture either, for example because it is very small or in another script
        return mixture(text) > MIXED or text.count("\ufffd") > 0.05 * len(text)
    return right < 0.5 * total


class Fonts:
    """The names of the fonts to read, and which of their glyphs are blank."""

    def __init__(self, blanks):
        self.names, self.blanks = set(blanks), blanks

    def is_space(self, name, glyph):
        return glyph in self.blanks.get(name, ())


def read_rows(chosen, languages, folder):
    """[(glyphs, text)] for the words of these [(page, row)] that Tesseract found in the same places."""
    names, places = [], []
    for page in {page.number: page for page, _ in chosen}.values():
        pixels, scale = scan_content.render(page)
        gray = cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY)
        for row in (row for other, row in chosen if other.number == page.number):
            size, base = max(word[3] for word in row), row[0][2]
            box = pymupdf.Rect(row[0][0] - size / 2, base - 1.15 * size, row[-1][1] + size / 2, base + 0.4 * size)
            box = pymupdf.Rect((box * page.rotation_matrix if page.rotation else box)) & page.rect
            left, top, right, bottom = (int(v / scale) for v in box)
            part = gray[top:bottom, left:right]
            if part.size == 0:
                continue
            if part.mean() < 110:
                part = 255 - part
            by = max(min(TALL / (size / scale), 3), 0.3)
            part = cv2.resize(part, None, fx=by, fy=by, interpolation=cv2.INTER_CUBIC if by > 1 else cv2.INTER_AREA)
            part = cv2.copyMakeBorder(part, EDGE, EDGE, EDGE, EDGE, cv2.BORDER_CONSTANT, value=int(statistics.median(part[0].tolist())))
            names.append(f"{len(names)}.png")
            cv2.imwrite(os.path.join(folder, names[-1]), part)
            places.append((row, box.x0, scale / by))
    half = (len(names) + 1) // 2
    with ThreadPoolExecutor(2) as readers:
        parts = readers.map(lambda some: scan_content.run_list(some, languages, "7", folder, list_name=f"list{some[0]}.txt") if some else [],
                            (names[:half], names[half:]))
        lines = [found for part in parts for found in part]
    pairs = []
    for (row, left, scale), found in zip(places, lines):
        read = sorted((left + (w[0] - EDGE) * scale, left + (w[1] - EDGE) * scale, w[4], w[5]) for line in found for w in line[6])
        for x0, x1, _, size, glyphs in row:
            inside = [r for r in read if min(x1, r[1]) - max(x0, r[0]) > 0.5 * (r[1] - r[0])]
            if inside and min(r[3] for r in inside) > SURE and inside[0][0] > x0 - 0.3 * size and inside[-1][1] < x1 + 0.3 * size:
                pairs.append((glyphs, "".join(r[2] for r in inside)))
    return pairs


def letters_for(doc, blanks, wide):
    """
    {(font, glyph): (text, whether it is sure)} for the fonts in `blanks`, {font name: its glyphs without a shape}. Every
    font needs a name of its own in this document.
    """
    fonts, votes = Fonts(blanks), defaultdict(Counter)
    rows, places = [], Counter()
    for page in doc:
        for row in rows_of(page, fonts):
            own = Counter(glyph for word in row for glyph in word[4] if glyph[0] in fonts.names)
            rows.append((page, row, own))
            places.update(own)
    chosen, seen = [], Counter()
    # A row for the rarest glyph first, because it brings common ones along
    by_glyph = defaultdict(list)
    for number, (_, _, own) in enumerate(rows):
        for glyph in own:
            by_glyph[glyph].append(number)
    taken = set()
    for glyph, _ in sorted(places.items(), key=lambda item: item[1]):
        for number in sorted(by_glyph[glyph], key=lambda n: -len(rows[n][2])):
            if seen[glyph] >= ENOUGH or len(taken) >= MAX_ROWS:
                break
            if number not in taken:
                taken.add(number)
                chosen.append(rows[number][:2])
                seen.update(rows[number][2])
    with tempfile.TemporaryDirectory() as folder:
        pairs = read_rows(chosen, JAPANESE if wide else LATIN, folder)
    for glyphs, text in pairs:
        if len(glyphs) == len(text):
            for glyph, letter in zip(glyphs, text):
                votes[glyph][letter] += 1
    known = {glyph: count.most_common(1)[0][0] for glyph, count in votes.items() if count.most_common(1)[0][1] >= AGREE * count.total()}
    # A glyph such as fi stands for several letters. The known ones around it tell which.
    for glyphs, text in pairs:
        unknown = [n for n, glyph in enumerate(glyphs) if glyph not in known]
        if len(unknown) == 1 and len(glyphs) != len(text):
            before = "".join(known[g] for g in glyphs[:unknown[0]])
            after = "".join(known[g] for g in glyphs[unknown[0] + 1:])
            rest = text[len(before):len(text) - len(after)]
            if text.startswith(before) and text.endswith(after) and 0 < len(rest) < 4:
                votes[glyphs[unknown[0]]][rest] += 1
    result = {}
    for glyph, count in votes.items():
        if glyph[0] in fonts.names:
            (text, most), total = count.most_common(1)[0], count.total()
            result[glyph] = (text, most >= 2 and most >= AGREE * total)
    return result
