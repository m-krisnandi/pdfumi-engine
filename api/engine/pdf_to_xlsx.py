import argparse
import datetime
import io
import re
import subprocess
import time
import unicodedata
import zipfile
from bisect import bisect_right
from collections import Counter
from decimal import Decimal

import openpyxl
import pymupdf
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.pagebreak import Break
from openpyxl.worksheet.properties import PageSetupProperties

import formulas
import page_content
import scan_content
import table_layout
from cell_values import day_comes_first, decimal_separator, parse_date, parse_number
from table_layout import Table, Text, continues
from upright import make_upright
from user_error import UserError, run

# Characters that openpyxl refuses to write
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
SYMBOLS = {"\uf0b7": "•", "\uf0a7": "▪", "\uf0d8": "➢", "\uf0fc": "✓", "\uf076": "❖", "\u00ad": "-"}
WIDE = re.compile(r"[\u1100-\u11ff\u2e80-\ud7af\uf900-\ufaff\uff00-\uffef]")
ARABIC_FORMS = re.compile(r"[\ufb1d-\ufdff\ufe70-\ufefc]+")
RIGHT_TO_LEFT = re.compile(r"[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]")
PAPER = {(595, 842): 9, (612, 792): 1, (612, 1008): 5, (842, 1191): 8, (420, 595): 11}

MAX_ROW_HEIGHT = 409
MAX_CELL_TEXT = 32767
# Excel draws letters slightly wider than a PDF does
WIDTH_FACTOR = 1.05
LINE_HEIGHT = 1.18
WIDE_LINE_HEIGHT = 1.4  # Chinese, Japanese and Korean fonts
SAFE_WIDTH = 0.97  # The font in Excel may be a little wider than the one in the PDF
PADDING = 5  # In points, left and right together
PIXELS = 96 / 72
EMU = 12700

MAX_SCANNED = 10
SCAN_SECONDS = 60  # After this no further page is read, because the API stops the whole conversion later
MAX_NOTES = 1000
CHECK = "Teks dari scan, mohon diperiksa.\nRead from a scan, please check."


class Words:
    """Knows which words the document writes without a hyphen."""

    def __init__(self):
        self.known = set()

    def add(self, pieces):
        for piece in pieces:
            self.known.update(word.lower() for word in re.findall(r"[^\W\d_]{4,}", piece.text))

    def is_broken(self, start, end):
        """Whether informa- and tion are two halves of a word, unlike document- and library."""
        return (start + end).lower() in self.known


def compose(lines, left, right, words):
    """The characters of a cell as (text, style, width), with its lines joined where they only wrap."""
    result = []
    previous = None
    pitches = [two[0].base - one[0].base for one, two in zip(lines, lines[1:])]
    usual = min((p for p, line in zip(pitches, lines) if p > 0.8 * line[0].size), default=0)
    for line in lines:
        if sum(bool(RIGHT_TO_LEFT.search(piece.text)) for piece in line) > len(line) / 2:
            line = line[::-1]
        if previous is not None:
            before, after = result[-1][0], line[0].chars[0][2]
            size = max(previous[0].size, line[0].size)
            # Lines further apart than the others have empty ones between them
            pitch = usual if 0 < usual <= 1.7 * size else 1.25 * size
            empty = 0 if line[0].turn else max(round((line[0].base - previous[0].base) / pitch) - 1, 0)
            wraps = not empty and previous[-1].turn == 0 and continues(previous, line, left, right)
            hyphen = before in "-\u00ad\u2010" and len(result) > 1 and result[-2][0].isalpha() and after.isalpha()
            style = result[-1][1]
            if hyphen:
                start = re.search(r"[^\W\d_]*$", "".join(c[0] for c in result[-40:-1]))[0]
                end = re.match(r"[^\W\d_]*", line[0].text)[0]
                if before == "\u00ad" or words.is_broken(start, end):
                    result.pop()
            elif not wraps:
                result += [("\n", style, 0)] * (1 + min(empty, 20))
            elif not (WIDE.match(before) or WIDE.match(after)) or before == " ":
                result.append((" ", style, line[0].size * 0.28))
        last = None
        for piece in line:
            if last is not None:
                result.append((" ", last.chars[-1][3], last.size * 0.28))
            result += [(char[2], char[3], abs(char[1] - char[0])) for char in piece.chars]
            last = piece
        previous = line
    return [(SYMBOLS.get(c[0], c[0]), c[1], c[2]) for c in result]


def plain(chars):
    text = CONTROL_CHARS.sub("", "".join(char[0] for char in chars))
    text = ARABIC_FORMS.sub(lambda match: unicodedata.normalize("NFKC", match[0]), text)
    return re.sub(r" {2,}", " ", text)


def runs_of(chars):
    """Neighbouring characters of the same look."""
    runs = []
    for text, style, _ in chars:
        if runs and (runs[-1][1] == style or text.isspace()):
            runs[-1][0].append(text)
        else:
            runs.append(([text], style))
    result = [(plain([(t,) for t in text]), style) for text, style in runs]
    return [(text, style) for text, style in result if text]


def count_lines(chars, width):
    """How many lines the text takes in a cell of this width."""
    lines, used, word = 1, 0, 0
    for text, _, wide in chars:
        if text == "\n":
            lines, used, word = lines + 1, 0, 0
        elif text == " ":
            used, word = used + word + wide, 0
        else:
            word += wide
            if used + word > width:
                if used > 0:
                    lines, used = lines + 1, 0
                if word > width:
                    lines, word = lines + 1, wide
            if WIDE.match(text):
                used, word = used + word, 0
    return lines


def text_box(cell):
    pieces = [piece for line in cell.lines for piece in line]
    return min(p.x0 for p in pieces), min(p.y0 for p in pieces), max(p.x1 for p in pieces), max(p.y1 for p in pieces)


def spread(values):
    values = sorted(values)
    cut = len(values) // 6
    values = values[cut:len(values) - cut]
    return values[-1] - values[0]


def align_cells(table):
    """{cell: (horizontal, vertical, indent)} from where the text stands in its cell."""
    boxes = {id(cell): text_box(cell) for cell in table.cells if cell.lines}
    columns, numbers = {}, Counter()
    for cell in table.cells:
        if cell.lines and cell.cols == 1 and not cell.lines[0][0].turn:
            x0, _, x1, _ = boxes[id(cell)]
            columns.setdefault(cell.col, []).append((x0 - cell.x0, cell.x1 - x1))
            numbers[cell.col] += bool(table_layout.VALUE.match(cell.lines[0][0].text.strip()))
    kinds = {}
    for column, gaps in columns.items():
        if len(gaps) < 3:
            continue
        body = gaps[1:]
        spreads = {"left": spread([g[0] for g in body]), "right": spread([g[1] for g in body]),
                   "center": spread([g[0] - g[1] for g in body]) / 2 + 0.2}
        kind = min(spreads, key=spreads.get)
        if abs(spreads["left"] - spreads["right"]) < 1.5 and kind != "center":
            # Values of the same length line up on both sides. In a table without lines, numbers stand right.
            before, after = (sorted(g[i] for g in body)[len(body) // 2] for i in (0, 1))
            if table.ruled and abs(before - after) <= 3:
                kind = "center" if before > 8 else "left"
            elif table.ruled:
                kind = "left" if before < after else "right"
            else:
                kind = "right" if column and numbers[column] > len(gaps) / 2 else "left"
        usual = {"left": sorted(g[0] for g in body), "right": sorted(g[1] for g in body), "center": [0]}[kind]
        # Indented lines stand to the right of the others
        kinds[column] = kind, usual[0] if kind == "left" else usual[len(usual) // 2]

    result, votes = {}, Counter()
    for cell in table.cells:
        if not cell.lines:
            continue
        x0, y0, x1, y1 = boxes[id(cell)]
        before, after = x0 - cell.x0, cell.x1 - x1
        above, below = y0 - cell.y0, cell.y1 - y1
        kind, usual = kinds.get(cell.col, (None, 0)) if cell.cols == 1 else (None, 0)
        indent = 0
        if kind == "left" and before >= usual - 2 and (before < usual + 40):
            horizontal = "left"
            if before > usual + 5 and not (table.ruled and abs(before - after) < 3):
                indent = round((before - usual) / 6.75)
            elif table.ruled and abs(before - after) < 3 and before > usual + 5:
                horizontal = "center"
        elif kind == "right" and abs(after - usual) <= 3:
            horizontal = "right"
        elif kind == "center" and abs(before - after) <= 6:
            horizontal = "center"
        elif not table.ruled:
            horizontal = "right" if kind == "right" or (cell.col > 0 and after < 4 and before > 8) else "left"
        elif abs(before - after) <= 3 and before > 4 or abs(before - after) <= 0.08 * (cell.x1 - cell.x0) and before > 12:
            horizontal = "center"
        else:
            horizontal = "right" if after < 10 and before > after + 6 else "left"
        vertical = None
        # In a high cell the lines of text are rarely exactly in the middle
        middle = min(above, below) > max(5, 0.5 * max(above, below))
        if abs(above - below) > 3 and not middle and table.ruled:
            vertical = "top" if above < below else "bottom"
            votes[vertical] += 1
        elif min(above, below) > 5:
            vertical = "center"
            votes[vertical] += 1
        result[id(cell)] = [horizontal, vertical, min(indent, 15), above, below, cell]
    usual = votes.most_common(1)[0][0] if votes else "center"
    rows = {}
    for entry in result.values():
        rows.setdefault(entry[5].row, []).append(entry)
    for entries in rows.values():
        clear = [e for e in entries if e[1]]
        for entry in entries:
            if entry[1] is None:
                # The highest cell of a row fills it, so its neighbours show how the row is aligned
                like = [e[1] for e in clear if e[1] == "top" and abs(e[3] - entry[3]) < 3
                        or e[1] == "bottom" and abs(e[4] - entry[4]) < 3]
                entry[1] = like[0] if like else (usual if not clear else "center")
    return {key: tuple(entry[:3]) for key, entry in result.items()}


# ---------------------------------------------------------------- pages that belong together

def same_columns(one, two):
    if len(one.xs) != len(two.xs) or one.ruled != two.ruled:
        return False
    slack = 4 if one.ruled else 25
    shift = one.xs[0] - two.xs[0]
    return abs(shift) < 40 and all(abs(a - b - shift) <= slack for a, b in zip(one.xs, two.xs))


def joined_columns(one, two):
    """The columns of two tables, when one has all the edges of the other and some more; otherwise None."""
    if not one.ruled or not two.ruled or abs(one.xs[0] - two.xs[0]) > 4 or abs(one.xs[-1] - two.xs[-1]) > 4:
        return None
    few, many = sorted((one.xs, two.xs), key=len)
    if len(few) < 6 or not all(table_layout.near(x, many) for x in few):
        return None
    return many


def use_columns(table, xs):
    """Give the table these columns, which include its own."""
    places = [min(range(len(xs)), key=lambda i: abs(xs[i] - x)) for x in table.xs]
    for cell in table.cells:
        end = places[cell.col + cell.cols]
        cell.col = places[cell.col]
        cell.cols = max(end - cell.col, 1)
    table.xs = list(xs)


def row_texts(table, row):
    return [(c.col, c.cols, "".join(p.text for line in c.lines for p in line)) for c in table.cells if c.row == row]


def running_key(element, height):
    """Identifies a page header or footer, such as Page 3 of 9, which repeats with other numbers."""
    if not isinstance(element, Text) or 0.12 * height < element.top and element.bottom < 0.88 * height:
        return None
    text = " ".join(p.text for line in element.lines for p in line)
    return re.sub(r"\d+", "#", text), round(element.top / 8)


class Page:
    def __init__(self, elements, pictures, rect, zoom=1):
        self.elements, self.pictures, self.rect, self.zoom = elements, pictures, rect, zoom


def take_page_numbers(pages):
    """Page numbers become the footer of the sheet, so that they stay right when it is printed. Returns that footer."""
    found = []
    for number, page in enumerate(pages, start=1):
        for element in page.elements:
            if not isinstance(element, Text) or element.top < 0.88 * page.rect.height or len(element.lines) > 1:
                continue
            text = " ".join(p.text for p in element.lines[0])
            match = [m for m in re.finditer(r"\d+", text) if int(m[0]) == number]
            if match and len(text) < 60:
                digits = match[0][0]
                zeros = digits[:len(digits) - len(str(number))]
                rest = text[match[0].end():].replace("&", "&&")
                rest = re.sub(rf"(?<!\d){len(pages)}(?!\d)", "&N", rest) if len(pages) > 1 else rest
                middle = (element.lines[0][0].x0 + element.lines[0][-1].x1) / 2 / page.rect.width
                side = "left" if middle < 0.35 else "right" if middle > 0.65 else "center"
                found.append((page, element, text[:match[0].start()].replace("&", "&&") + zeros, rest, side))
                break
    if len(pages) < 2 or len(found) < len(pages) - 1 or len({f[2].rstrip("0") + "|" + f[3] for f in found}) > 1:
        return None
    for page, element, *_ in found:
        page.elements.remove(element)
    return found[0][4], found[0][2] + "&P" + found[0][3]


def group_pages(pages):
    """Lists of pages for one sheet: a table that runs on is one table, and pages of only text stay together."""
    counts = Counter()
    for page in pages:
        page.keys = {id(e): running_key(e, page.rect.height) for e in page.elements}
        counts.update(set(filter(None, page.keys.values())))

    def body(page):
        return [e for e in page.elements if counts[page.keys[id(e)]] < 2 or page.keys[id(e)] is None]

    sheets = []
    for page in pages:
        if sheets:
            above, own = sheets[-1], body(page)
            last = next((e for p in reversed(above) for e in reversed(body(p))), None)
            first = own[0] if own else None
            joined = isinstance(last, Table) and isinstance(first, Table)
            if joined and not same_columns(last, first):
                columns = joined_columns(last, first)
                joined = columns is not None
                for table in (last, first) if joined else ():
                    use_columns(table, columns)
            only_text = not any(isinstance(e, Table) for p in above[-1:] + [page] for e in body(p))
            if joined or (only_text and own and above[-1].elements):
                page.elements = own
                # The page numbers between the parts of a table are not part of it
                if joined:
                    for earlier in above:
                        earlier.elements = [e for e in earlier.elements if counts[earlier.keys[id(e)]] < 2
                                            or earlier.keys[id(e)] is None or (earlier is above[0] and e.top < last.top)]
                    append_table(last, first)
                    page.elements = [e for e in own if e is not first]
                    page.continues = True
                above.append(page)
                continue
        sheets.append([page])
    return sheets


def append_table(table, more):
    skip = 0
    rows = len(more.ys) - 1
    while skip < min(3, rows - 1, len(table.ys) - 1) and row_texts(table, skip) == row_texts(more, skip) \
            and any(text for _, _, text in row_texts(more, skip)):
        skip += 1
    if skip and any(c.row < skip < c.row + c.rows for c in more.cells):
        skip = 0
    offset = len(table.ys) - 1 - skip
    table.breaks = getattr(table, "breaks", []) + [len(table.ys) - 1]
    for cell in more.cells:
        if cell.row >= skip:
            cell.row += offset
            table.cells.append(cell)
    end = table.ys[-1]
    table.ys += [end + y - more.ys[skip] for y in more.ys[skip + 1:]]
    table.header = max(getattr(table, "header", 0), skip)


# ---------------------------------------------------------------- writing

class SheetWriter:
    def __init__(self, sheet, values):
        self.sheet, self.values = sheet, values
        self.fonts, self.fills, self.sides = values.fonts, values.fills, values.sides
        self.taken, self.heights = set(), {}
        self.next_row = 1
        self.places, self.breaks = [], []
        self.numbers, self.words, self.dates = {}, {}, set()
        self.formulas = {}

    def write(self, pages, first=1, footer=None):
        tables = [e for p in pages for e in p.elements if isinstance(e, Table)]
        texts = [e for p in pages for e in p.elements if isinstance(e, Text)]
        self.make_columns(tables, texts, pages[0].rect)
        for number, page in enumerate(pages):
            self.places = []
            self.write_page(page, bool(number))
        for index, (left, right) in enumerate(zip(self.edges, self.edges[1:]), start=1):
            width = (right - left) * WIDTH_FACTOR * PIXELS / 7
            self.sheet.column_dimensions[get_column_letter(index)].width = min(max(width, 0.6), 255)
        for row, height in self.heights.items():
            self.sheet.row_dimensions[row].height = min(max(height, 3), MAX_ROW_HEIGHT)
        self.set_up_page(pages, tables)
        if footer:
            getattr(self.sheet.oddFooter, footer[0]).text = footer[1]
            self.sheet.page_setup.firstPageNumber, self.sheet.page_setup.useFirstPageNumber = first, True

    def make_columns(self, tables, texts, rect):
        """One set of columns for the whole sheet. The largest table decides, and the others follow it."""
        if not tables:
            left = min((t.left for t in texts), default=0)
            self.edges = [left, max((t.right for t in texts), default=rect.width) + PADDING + 2]
            return
        tables = sorted(tables, key=lambda t: len(t.cells) * (3 if t.ruled else 1), reverse=True)
        self.edges = list(tables[0].xs)
        for table in tables[1:]:
            beside = any(o is not table and o.top < table.bottom - 2 and table.top < o.bottom - 2 for o in tables)
            self.snap(table.xs, add=True, strict=beside)

    def snap(self, xs, add=False, strict=False):
        """The columns of the sheet at which these edges fall."""
        found, last = [], -1
        for x in xs:
            index = min(range(len(self.edges)), key=lambda i: abs(self.edges[i] - x))
            near = [abs(self.edges[i] - self.edges[index]) for i in (index - 1, index + 1) if 0 <= i < len(self.edges)]
            slack = 5 if strict else min(40, max(5, 0.45 * min(near, default=0)))
            if not self.edges[0] - 1 <= x <= self.edges[-1] + 1:
                slack = 8
            if add and (index <= last or abs(self.edges[index] - x) > slack):
                index = bisect_right(self.edges, x)
                if not (index and abs(self.edges[index - 1] - x) < 0.5 and index - 1 > last):
                    self.edges.insert(index, x)
                else:
                    index -= 1
            index = max(index, last + 1) if add else index
            found.append(index)
            last = index
        return found

    def columns_of(self, left, right):
        start = min(range(len(self.edges) - 1), key=lambda i: abs(self.edges[i] - left))
        stop = min(range(1, len(self.edges)), key=lambda i: abs(self.edges[i] - right))
        return start, max(stop, start + 1)

    def write_page(self, page, following):
        items = [(e.top, e.bottom, e) for e in page.elements if not getattr(e, "written", False)]
        items += [(p.y0, p.y1, p) for p in page.pictures]
        bands = []
        for top, bottom, item in sorted(items, key=lambda i: i[0]):
            if bands and top < bands[-1][1] - 2:
                bands[-1][1] = max(bands[-1][1], bottom)
                bands[-1][2].append(item)
            else:
                bands.append([top, bottom, [item]])
        previous = None
        if following and self.next_row > 1 and bands and not getattr(page, "continues", False):
            previous = bands[0][0] - 12, None
        for top, bottom, band in bands:
            ruled = any(isinstance(e, Table) and e.ruled for e in band)
            if previous:
                gap = top - previous[0]
                if gap > 7 or gap > 3 and (ruled or previous[1]):
                    self.heights[self.next_row] = min(max(gap, 4), 40)
                    self.next_row += 1
            self.write_band(top, bottom, band)
            previous = bottom, ruled

    def write_band(self, top, bottom, band):
        start = self.next_row
        end = start
        elements = [e for e in band if not isinstance(e, page_content.Picture)]
        lanes = []
        for element in sorted(elements, key=lambda e: (e.top, e.left)):
            # What stands beside each other starts on the same row
            row = start
            for left, right, used in lanes:
                if element.left < right - 3 and left < element.right - 3 or len(elements) > 1 and self.meets(
                        element, left, right):
                    row = max(row, used)
            alone = len(elements) == 1
            after = self.write_table(element, row) if isinstance(element, Table) else self.write_text(element, row, alone)
            lanes.append((element.left, element.right, after))
            end = max(end, after)
        pictures = [e for e in band if isinstance(e, page_content.Picture)]
        if pictures:
            if end == start:
                self.heights[start] = bottom - top
                end += 1
            else:
                room = sum(self.heights.get(r, 15) for r in range(start, end))
                needed = max(p.y1 for p in pictures) - top
                if needed > room:
                    self.heights[end - 1] = self.heights.get(end - 1, 15) + needed - room
            for picture in pictures:
                self.write_picture(picture, start, picture.y0 - top)
        self.next_row = end

    def meets(self, element, left, right):
        one, two = self.columns_of(element.left, element.right), self.columns_of(left, right)
        return one[0] < two[1] and two[0] < one[1]

    def write_table(self, table, start):
        table.written = True
        self.numbers, self.words, self.dates = {}, {}, set()
        columns = self.snap(table.xs)
        for index in range(1, len(columns)):
            columns[index] = max(columns[index], columns[index - 1] + 1)
        looks = align_cells(table)
        rows = len(table.ys) - 1
        heights = [table.ys[i + 1] - table.ys[i] for i in range(rows)]
        for cell in table.cells:
            chars = []
            if cell.lines:
                x0, _, x1, _ = text_box(cell)
                pad = min(max(min(x0 - cell.x0, cell.x1 - x1), 1), 9)
                chars = compose(cell.lines, cell.x0 + pad, cell.x1 - pad, self.values.words)
            look = looks.get(id(cell), ("left", "center", 0))
            row, column = start + cell.row, columns[cell.col]
            stop = columns[cell.col + cell.cols]
            needed = self.put(chars, row, column, row + cell.rows - 1, stop - 1, look, cell, True)
            missing = needed - sum(heights[cell.row:cell.row + cell.rows])
            if missing > 0:
                heights[cell.row + cell.rows - 1] += missing
        self.add_formulas()
        for index, height in enumerate(heights):
            self.heights[start + index] = max(self.heights.get(start + index, 0), height)
        self.breaks += [start + row - 1 for row in getattr(table, "breaks", [])]
        if getattr(table, "header", 0):
            self.sheet.print_title_rows = f"{start}:{start + table.header - 1}"
        return start + rows

    def write_text(self, text, row, alone):
        first, last = text.lines[0][0], text.lines[0][-1]
        column, stop = (0, len(self.edges) - 1) if alone else self.columns_of(first.x0, max(
            line[-1].x1 for line in text.lines))
        before, after = first.x0 - text.left, text.right - last.x1
        if alone and first.turn == 0 and before < 1 and text.right - text.left < 0.85 * (self.edges[-1] - self.edges[0]):
            # A title in the middle above a table
            sides = first.x0 - self.edges[0], self.edges[-1] - last.x1
            if min(sides) > 15 and abs(sides[0] - sides[1]) < 8:
                before, after = sides
        look = "left"
        if first.turn == 0 and alone and before > 15:
            wide = max(text.right - text.left, before + after)
            far = min(line[0].x0 for line in text.lines) - text.left
            look = "center" if abs(before - after) < 8 else "right" if after < 4 and far > 0.35 * wide else "left"
        elif alone and RIGHT_TO_LEFT.search(first.text) and after < 4:
            look = "right"
        indent = round(before / 6.75) if look == "left" and before > 5 and alone else 0
        # Excel shows at most 409 points of a row
        size = max(p.size for line in text.lines for p in line)
        most = max(int(MAX_ROW_HEIGHT / (size * WIDE_LINE_HEIGHT + 2) * 0.9), 1)
        for index in range(0, len(text.lines), most):
            lines = text.lines[index:index + most]
            chars = compose(lines, text.left, text.right, self.values.words)
            height = self.put(chars, row, column, row, stop - 1, (look, "center", min(indent, 15)), None, False)
            self.heights[row] = max(self.heights.get(row, 0), height)
            row += 1
        return row

    def put(self, chars, row, column, last_row, last_column, look, cell, in_table):
        """Write one cell and return the height that its text needs."""
        doubt = any(char[1].doubt for char in chars)
        if doubt:
            chars = [(char[0], char[1]._replace(doubt=False), char[2]) for char in chars]
        sheet = self.sheet
        area = {(r, c) for r in range(row, last_row + 1) for c in range(column, last_column + 1)}
        if area & self.taken:
            last_row, last_column = row, column
            area = {(row, column)}
            while area & self.taken:
                row, last_row = row + 1, row + 1
                area = {(row, column)}
        self.taken |= area
        target = sheet.cell(row=row, column=column + 1)
        fill = cell.fill if cell else None
        self.border(row, column, last_row, last_column, cell)
        if fill:
            for r, c in area:
                sheet.cell(row=r, column=c + 1).fill = self.fill(fill)
        if len(area) > 1:
            sheet.merge_cells(start_row=row, start_column=column + 1, end_row=last_row, end_column=last_column + 1)
        if not chars:
            return 0

        text = plain(chars)[:MAX_CELL_TEXT]
        runs = runs_of(chars)
        horizontal, vertical, indent = look
        turn = cell.lines[0][0].turn if cell and cell.lines else 0
        parsed = None
        if in_table and "\n" not in text:
            parsed = parse_number(text, self.values.separator) or parse_date(text, self.values.day_first)
        base = Counter()
        for run_text, style in runs:
            base[style] += len(run_text)
        style = base.most_common(1)[0][0]
        target.font = self.font(style, fill)
        if parsed:
            target.value, target.number_format = parsed
            self.remember(row, column + 1, parsed, style.bold)
        elif len(runs) > 1 and len(text) < MAX_CELL_TEXT:
            target.value = CellRichText([TextBlock(self.inline(s, fill), t) for t, s in runs])
        else:
            target.value = text
            if in_table and len(text) < 200:
                self.words[row, column + 1] = text
            target.data_type = "s"  # Text from a PDF is never a formula
        if doubt:
            self.values.note(target)
        if not parsed and text[0] in "=+-@":
            target.quotePrefix = True  # Nor after someone edits the cell
        width = (self.edges[last_column + 1] - self.edges[column]) * WIDTH_FACTOR - PADDING - indent * 6.75
        size = max(s.size for _, s in runs)
        lines = 1 if parsed or turn else count_lines(chars, max(width * SAFE_WIDTH, size))
        target.alignment = self.values.alignment(horizontal, vertical, indent, turn, not parsed)
        if turn:
            return sum(c[2] for c in chars) if turn else 0
        return lines * (size * (WIDE_LINE_HEIGHT if WIDE.search(text) else LINE_HEIGHT) + 2)

    def remember(self, row, column, parsed, bold):
        """Keep a number exactly as the document shows it, to look for formulas."""
        value, pattern = parsed
        if isinstance(value, datetime.date):
            self.dates.add((row, column))
            return
        percent = "%" in pattern
        places = len((re.search(r"\.(0+)", pattern) or ["", ""])[1]) + 2 * percent
        year = pattern == "General" and 1900 <= value <= 2100
        self.numbers[row, column] = formulas.Number(
            formulas.rounded(Decimal(str(value)), places), places, bold, percent, year)

    def add_formulas(self):
        """Replace results by formulas where the numbers prove them."""
        found = formulas.find_formulas(self.numbers, self.words, self.dates)
        for (row, column), formula in formulas.checked(found, self.numbers, self.dates).items():
            cell = self.sheet.cell(row=row, column=column)
            self.formulas[cell.coordinate] = cell.value
            cell.value = "=" + formula

    def border(self, row, column, last_row, last_column, cell):
        if not cell or not cell.borders:
            return
        sides = {name: self.side(line) for name, line in cell.borders.items()}
        for r in range(row, last_row + 1):
            for c in range(column, last_column + 1):
                own = {"top": r == row, "bottom": r == last_row, "left": c == column, "right": c == last_column}
                own = tuple((name, sides[name]) for name in sides if own[name])
                if own:
                    self.sheet.cell(row=r, column=c + 1).border = Border(**dict(own))

    def side(self, line):
        key = line.color, line.width, line.dashed
        if key not in self.sides:
            style = "hair" if line.width < 0.3 else "thin" if line.width < 1.2 else "medium" if line.width < 2 else "thick"
            if line.dashed:
                style = line.dashed if line.width < 1.2 else "mediumDashed"
            self.sides[key] = Side(style=style, color=hex_color(line.color))
        return self.sides[key]

    def fill(self, color):
        if color not in self.fills:
            self.fills[color] = PatternFill("solid", start_color=hex_color(color), end_color=hex_color(color))
        return self.fills[color]

    def font(self, style, fill):
        key = style, bool(fill)
        if key not in self.fonts:
            self.fonts[key] = Font(
                name=style.family, size=style.size, bold=style.bold, italic=style.italic, color=text_color(style, fill),
                underline="single" if style.underline else None, strike=style.strike or None)
        return self.fonts[key]

    def inline(self, style, fill):
        return InlineFont(
            rFont=style.family, sz=style.size, b=style.bold or None, i=style.italic or None, color=text_color(style, fill),
            u="single" if style.underline else None, strike=style.strike or None,
            vertAlign="superscript" if style.script else None)

    def write_picture(self, picture, row, down):
        while down > self.heights.get(row, 15) and down > 0:
            down -= self.heights.get(row, 15)
            row += 1
        column = min(max(bisect_right(self.edges, picture.x0) - 1, 0), len(self.edges) - 2)
        right = max(picture.x0 - self.edges[column], 0) * WIDTH_FACTOR
        image = Image(io.BytesIO(picture.data))
        size = XDRPositiveSize2D(int((picture.x1 - picture.x0) * EMU), int((picture.y1 - picture.y0) * EMU))
        marker = AnchorMarker(col=column, colOff=int(right * EMU), row=row - 1, rowOff=int(max(down, 0) * EMU))
        image.anchor = OneCellAnchor(_from=marker, ext=size)
        self.sheet.add_image(image)

    def set_up_page(self, pages, tables):
        sheet, rect = self.sheet, pages[0].rect / pages[0].zoom
        zoom = pages[0].zoom
        sheet.sheet_view.showGridLines = not any(t.ruled for t in tables)
        setup = sheet.page_setup
        setup.orientation = "landscape" if rect.width > rect.height else "portrait"
        setup.paperSize = PAPER.get(tuple(sorted((round(rect.width), round(rect.height)))), 9)
        setup.fitToWidth, setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        side = min(max(self.edges[0] / zoom / 72, 0.2), 1.2)
        margins = sheet.page_margins
        margins.left = margins.right = side
        contents = [e for p in pages for e in p.elements]
        top = min((e.top for e in contents), default=36) / zoom
        margins.top, margins.bottom = min(max(top / 72, 0.3), 1.2), 0.5
        self.end_pages(pages, rect.height - (margins.top + margins.bottom) * 72, rect.width - side * 144)
        if self.next_row > 1:
            sheet.print_area = f"A1:{get_column_letter(len(self.edges) - 1)}{self.next_row - 1}"

    def end_pages(self, pages, high, wide):
        """Print the rows of each page of the PDF on a page of their own, when they fit there."""
        width = sum(self.sheet.column_dimensions[get_column_letter(i)].width for i in range(1, len(self.edges))) * 7 / PIXELS
        scale = min(wide / width, 1)
        starts = [1] + [row + 1 for row in self.breaks]
        parts = [sum(self.heights.get(r, 15) for r in range(start, end + 1)) * scale
                 for start, end in zip(starts, self.breaks + [self.next_row - 1])]
        if len(pages) == 1 and high < parts[0] <= 1.25 * high:
            self.sheet.page_setup.fitToHeight = 1  # A little too high for the page that it came from
        if self.breaks and len(self.breaks) < 1000 and max(parts) <= high:
            for row in self.breaks:
                self.sheet.row_breaks.append(Break(id=row))


def hex_color(color):
    return "FF%02X%02X%02X" % tuple(color)


def text_color(style, fill):
    color = style.color
    # White text would be lost where its dark background could not be kept
    if not fill and all(part > 235 for part in color.to_bytes(3, "big")):
        color = 0
    return "FF%06X" % color


class Values:
    """What all sheets share: how the document writes numbers and dates, its words, and the styles."""

    def __init__(self, words, pages):
        self.words, self.doubts = words, 0
        self.fonts, self.fills, self.sides, self.alignments = {}, {}, {}, {}
        texts = [" ".join(p.text for line in c.lines for p in line).strip()
                 for page in pages for e in page.elements if isinstance(e, Table) for c in e.cells if c.lines]
        self.separator = decimal_separator(texts)
        self.day_first = day_comes_first(texts)

    def note(self, cell):
        """A small mark in the corner of a cell whose text may have been read wrongly."""
        self.doubts += 1
        if self.doubts <= MAX_NOTES:
            cell.comment = Comment(CHECK, "PDFumi", height=48, width=230)

    def alignment(self, *key):
        if key not in self.alignments:
            horizontal, vertical, indent, turn, wrap = key
            self.alignments[key] = Alignment(
                horizontal=horizontal, vertical=vertical, indent=indent if horizontal != "center" else 0,
                text_rotation=turn, wrap_text=wrap)
        return self.alignments[key]


def read_page(page, words, zoom):
    pieces = page_content.read_text(page, zoom)
    words.add(pieces)
    across, down, fills, dots = page_content.read_drawings(page, zoom)
    page_content.add_bullets(pieces, dots)
    across = page_content.underline(pieces, across)
    pictures = page_content.read_pictures(page, zoom) if pieces else []
    return Page(table_layout.page_layout(pieces, across, down, fills), pictures, page.rect * zoom, zoom)


def read_scans(doc):
    """
    {page number: what was read, or None for a picture that cannot be read} for the scanned pages of the document.
    """
    numbers = [number for number, page in enumerate(doc) if scan_content.is_scan(page)]
    if len(numbers) > MAX_SCANNED:
        raise UserError(
            f"PDF ini punya {len(numbers)} halaman hasil scan. Sekali konversi bisa membaca paling banyak {MAX_SCANNED} "
            "halaman scan, jadi pisahkan dulu PDF-nya.")
    scans, end = {}, time.monotonic() + SCAN_SECONDS
    for number in numbers:
        if time.monotonic() > end:
            raise UserError(
                f"Membaca halaman scan di PDF ini terlalu lama. Pisahkan dulu PDF-nya, misalnya per {max(len(scans) // 2, 1)} "
                "halaman, lalu konversi per bagian.")
        try:
            scans[number] = scan_content.read_page(doc[number])
        except (scan_content.Unreadable, subprocess.TimeoutExpired):
            scans[number] = None
    return scans

def scan_enlargement(scans):
    """Like `page_content.enlargement`, for scans of sheets that were printed very small."""
    sizes = sorted(p.size for scan in scans.values() if scan for p in scan.pieces for _ in p.chars)
    size = sizes[len(sizes) // 2] if sizes else 10
    return min(10 / size, 2.5) if size < page_content.SMALL_PRINT else 1

def scan_page(page, scan, words, zoom):
    if scan is None:
        # Shown as it is, so that nothing of the document gets lost
        rect = page.rect * zoom
        edge = 0.04 * rect.width
        picture = page_content.Picture(
            edge, edge, rect.width - edge, rect.height - edge, page.get_pixmap(dpi=110).tobytes("png"))
        return Page([], [picture], rect, zoom)
    scan = scan.enlarged(zoom)
    words.add(scan.pieces)
    across = page_content.underline(scan.pieces, scan.across)
    return Page(table_layout.page_layout(scan.pieces, across, scan.down, scan.fills), [], scan.rect, zoom)

def save(wb, path, results):
    """
    Write the workbook, with the number of the PDF as the known result of every formula. openpyxl leaves these out,
    and then a preview on a phone or in a mail shows an empty cell.
    """
    if not any(results):
        wb.save(path)
        return
    draft = io.BytesIO()
    wb.save(draft)
    empty = re.compile(rb'(<c r="([A-Z]+\d+)"[^>]*><f>[^<]*</f>)<v\s*(?:/>|></v>)')
    with zipfile.ZipFile(draft) as book, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as copy:
        for item in book.infolist():
            data = book.read(item)
            match = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", item.filename)
            if match and results[int(match[1]) - 1]:
                known = results[int(match[1]) - 1]
                data = empty.sub(lambda m: m[1] + b"<v>%s</v>" % repr(known[m[2].decode()]).encode(), data)
            copy.writestr(item, data)


def convert_pdf_to_xlsx(input_path, output_path):
    words, pages = Words(), []
    with pymupdf.open(input_path) as doc:
        make_upright(doc)
        scans = read_scans(doc)
        zoom = page_content.enlargement(doc) if len(scans) < len(doc) else scan_enlargement(scans)
        for number, page in enumerate(doc):
            pages.append(scan_page(page, scans[number], words, zoom) if number in scans else read_page(page, words, zoom))
            if number % 20 == 19:
                pymupdf.TOOLS.store_shrink(100)
    if not any(page.elements for page in pages):
        if scans:
            raise UserError(
                "Tulisan di hasil scan ini tidak terbaca. Pindai ulang dengan 300 dpi, tegak dan cukup terang, lalu coba lagi.")
        raise UserError("PDF ini hanya berisi gambar, jadi tidak ada teks yang bisa dipindahkan ke Excel.")
    values = Values(words, pages)
    footer = take_page_numbers(pages)
    first = 1
    wb, results = openpyxl.Workbook(), []
    wb.remove(wb.active)
    for group in group_pages(pages):
        last = first + len(group) - 1
        name = "PDF" if len(group) == len(pages) else f"Page {first}" if first == last else f"Page {first}-{last}"
        writer = SheetWriter(wb.create_sheet(title=name), values)
        writer.write(group, first, footer)
        results.append(writer.formulas)
        first = last + 1
    save(wb, output_path, results)
    if scans:
        unread = sum(scan is None for scan in scans.values())
        print(f"NOTICE: scanned={len(scans)} unread={unread} doubtful={values.doubts}")


def main():
    parser = argparse.ArgumentParser(description="PDF to Excel (.xlsx)")
    parser.add_argument("input", help="Path to input PDF")
    parser.add_argument("output", help="Path to output XLSX")
    args = parser.parse_args()
    convert_pdf_to_xlsx(args.input, args.output)
    print("SUCCESS")


if __name__ == "__main__":
    run(main)
