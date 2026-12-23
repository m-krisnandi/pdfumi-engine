"""Lets text run on over pages, in the converter's own copy of a spreadsheet.

Excel shows at most 409 points of a row, and x2t draws a row or merged cell that crosses the end of a page on both
pages, with a line of text cut in half and the rest lost. Here such a row becomes several rows with merged cells,
and a merged cell that crosses the end of a page becomes one cell on each page, with whole lines of its text and
with its border closed.
"""
import copy
import math
import re
from xml.etree import ElementTree

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
SPACE = "{http://www.w3.org/XML/1998/namespace}space"
MOST = 409  # Points of a row that Excel can show
MAX_PIECES = 600
WIDE = re.compile(r"[\u1100-\u11ff\u2e80-\ud7af\uf900-\ufaff\uff00-\uff60\uffe0-\uffef]")
BREAKS = re.compile(r"[\u1100-\u11ff\u2e80-\ud7af\uf900-\ufaff\uff00-\uff60]|\s+|[^\s\u1100-\u11ff\u2e80-\ud7af\uf900-\ufaff\uff00-\uff60]+")


def line_height(name, size):
    """Points between two lines as x2t draws them, measured in its PDFs. It rounds to whole pixels, up for small print."""
    part = 1.22
    if re.search(r"Meiryo|Malgun|YaHei|JhengHei|Leelawadee|Myanmar", name):
        part = 1.56
    elif re.search(r"Verdana|Georgia|Noto|DejaVu", name):
        part = 1.46
    elif re.search(r"Calibri|Cambria|Tahoma|Segoe", name):
        part = 1.27
    return (math.ceil(size * part * 96 / 72) + 1) * 0.75


def char_width(char, size):
    """A little more than the letter takes in the usual fonts, so that no line is forgotten."""
    if WIDE.match(char):
        return size
    if char in " .,:;|!'ijlI()[]/":
        return size * 0.33
    if char.isupper() or char in "mw@%":
        return size * 0.78 if char not in "MW@mw%" else size * 0.92
    return size * 0.58


class Styles:
    """Reads the look of cells, and makes variants of it."""

    def __init__(self, root):
        self.root = root
        self.fonts = [(f.find(MAIN + "name"), f.find(MAIN + "sz")) for f in root.findall(f"{MAIN}fonts/{MAIN}font")]
        self.formats = root.find(MAIN + "cellXfs")
        self.borders = root.find(MAIN + "borders")
        self.made = {}
        self.changed = False

    def of(self, cell):
        index = int(cell.get("s", 0))
        return index if index < len(self.formats) else 0

    def font(self, cell):
        index = int(self.formats[self.of(cell)].get("fontId", 0))
        name, size = self.fonts[index] if index < len(self.fonts) else (None, None)
        return name.get("val", "Calibri") if name is not None else "Calibri", float(size.get("val", 11)) if size is not None else 11

    def alignment(self, cell):
        found = self.formats[self.of(cell)].find(MAIN + "alignment")
        return found.attrib if found is not None else {}

    def side(self, cell, name):
        """The border element of one side, when it draws a line."""
        index = int(self.formats[self.of(cell)].get("borderId", 0))
        found = self.borders[index].find(MAIN + name) if index < len(self.borders) else None
        return found if found is not None and found.get("style", "none") != "none" else None

    def like(self, cell, other):
        """Give the cell the look of another one, but keep its own borders."""
        index, border = self.of(other), self.formats[self.of(cell)].get("borderId", "0")
        key = index, "border", border
        if key not in self.made:
            look = copy.deepcopy(self.formats[index])
            look.set("borderId", border)
            look.set("applyBorder", "1")
            self.formats.append(look)
            self.formats.set("count", str(len(self.formats)))
            self.made[key] = len(self.formats) - 1
            self.changed = True
        cell.set("s", str(self.made[key]))

    def variant(self, cell, vertical=None, **sides):
        """Give the cell its own look with these borders and this alignment."""
        index = self.of(cell)
        sides = {name: line for name, line in sides.items() if line is not None}
        key = index, vertical, tuple(sorted((n, ElementTree.tostring(e)) for n, e in sides.items()))
        if key not in self.made:
            look = copy.deepcopy(self.formats[index])
            if sides:
                border = copy.deepcopy(self.borders[int(look.get("borderId", 0))])
                for name, line in sides.items():
                    new = copy.deepcopy(line)
                    new.tag = MAIN + name
                    old = border.find(MAIN + name)
                    if old is not None:
                        border[list(border).index(old)] = new
                    else:
                        order = ["left", "right", "top", "bottom", "diagonal"]
                        before = sum(1 for e in border if e.tag[len(MAIN):] in order[:order.index(name)])
                        border.insert(before, new)
                self.borders.append(border)
                self.borders.set("count", str(len(self.borders)))
                look.set("borderId", str(len(self.borders) - 1))
                look.set("applyBorder", "1")
            if vertical:
                alignment = look.find(MAIN + "alignment")
                if alignment is None:
                    alignment = ElementTree.Element(MAIN + "alignment")
                    look.insert(0, alignment)
                alignment.set("vertical", vertical)
                look.set("applyAlignment", "1")
            self.formats.append(look)
            self.formats.set("count", str(len(self.formats)))
            self.made[key] = len(self.formats) - 1
            self.changed = True
        cell.set("s", str(self.made[key]))


def runs_of(item):
    """[(text, look of the run)] of a shared or inline string, without the readings above Japanese words."""
    runs = []
    for part in item:
        if part.tag == MAIN + "t":
            runs.append((part.text or "", None))
        elif part.tag == MAIN + "r":
            text = part.find(MAIN + "t")
            runs.append((text.text or "" if text is not None else "", part.find(MAIN + "rPr")))
    return runs


def lines_of(runs, width, size):
    """
    The lines that a text takes at this width, as ([(text, look)], whether a new line was typed after it).
    """
    lines, line, used = [], [], 0

    def end(typed):
        nonlocal line, used
        lines.append((line, typed))
        line, used = [], 0

    for text, look in runs:
        own = look.find(MAIN + "sz") if look is not None else None
        letter = float(own.get("val")) if own is not None else size
        for number, paragraph in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
            if number:
                end(True)
            for word in BREAKS.findall(paragraph):
                wide = sum(char_width(c, letter) for c in word)
                if used + wide > width and not word.isspace():
                    if used:
                        end(False)
                    while wide > width and len(word) > 1:
                        # A word longer than the line is broken
                        count = max(int(len(word) * width / wide), 1)
                        line.append((word[:count], look))
                        end(False)
                        word = word[count:]
                        wide = sum(char_width(c, letter) for c in word)
                line.append((word, look))
                used += wide
    end(False)
    return lines


def write_lines(cell, lines):
    """Put these lines in the cell as its text."""
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop("t", None)
    runs = []
    for index, (line, typed) in enumerate(lines):
        for text, look in line + ([("\n", line[-1][1] if line else None)] if typed and index < len(lines) - 1 else []):
            if runs and runs[-1][1] is look:
                runs[-1][0].append(text)
            else:
                runs.append(([text], look))
    if not any("".join(text).strip() for text, _ in runs):
        return
    cell.set("t", "inlineStr")
    holder = ElementTree.SubElement(cell, MAIN + "is")
    for text, look in runs:
        parent = holder
        if len(runs) > 1 or look is not None:
            parent = ElementTree.SubElement(holder, MAIN + "r")
            if look is not None:
                parent.append(copy.deepcopy(look))
        element = ElementTree.SubElement(parent, MAIN + "t", {SPACE: "preserve"})
        element.text = "".join(text)


class Flow:
    """The rows of one sheet, with the measures of `sheet_pages.Sheet`."""

    def __init__(self, sheet, styles, items):
        self.sheet, self.styles, self.items = sheet, styles, items
        self.root = sheet.root
        self.shifts = []  # (row, how many rows were put after it)

    def runs(self, cell):
        if cell.get("t") == "s":
            value = cell.find(MAIN + "v")
            index = int(value.text) if value is not None else -1
            return runs_of(self.items[index]) if 0 <= index < len(self.items) else []
        if cell.get("t") == "inlineStr":
            return runs_of(cell.find(MAIN + "is"))
        return []

    def lines(self, cell, first, last):
        """(lines, height of a line) of the text in these columns; no lines when it does not wrap or is turned."""
        alignment = self.styles.alignment(cell)
        wraps = alignment.get("wrapText") in ("1", "true") or alignment.get("vertical") in ("justify", "distributed")
        if not wraps or alignment.get("textRotation", "0") != "0":
            return [], 0
        runs = self.runs(cell)
        if not runs:
            return [], 0
        name, size = self.styles.font(cell)
        sizes = [float(s.get("val")) for _, look in runs if look is not None for s in look.findall(MAIN + "sz")]
        width = max((self.sheet.width(first, last) - 5) * 0.97, size)
        return lines_of(runs, width, size), line_height(name, max(sizes + [size]))

    def measure_automatic(self):
        """Excel writes the height of a row that has a large font or several lines, but other programs may not."""
        merged = {(row, column) for m in self.sheet.merged for row in range(m[1], min(m[3], m[1] + 2000) + 1)
                  for column in range(m[0], min(m[2], m[0] + 200) + 1)}
        for number, row in self.sheet.rows.items():
            if row.get("ht"):
                continue
            heights = [0]
            for cell in row:
                place = self.sheet.places.get(id(cell))
                if not place or not len(cell):
                    continue
                name, size = self.styles.font(cell)
                heights.append(line_height(name, size) if size > 11 else 0)
                if (number, place[0]) not in merged:
                    lines, high = self.lines(cell, place[0], place[0])
                    heights.append(len(lines) * high if len(lines) > 1 else 0)
            self.sheet.automatic[number] = min(max(heights), MOST)

    # ------------------------------------------------------------ rows that are too high

    def find_tall_rows(self, room):
        """{row: (its height with all text, height of a line)} for rows that a page or Excel cannot show whole."""
        sheet, found = self.sheet, {}
        beside = {(m[1], m[0]): m for m in sheet.merged}
        _, first, _, last = sheet.printed
        for number, row in sheet.rows.items():
            if not first <= number <= last or sheet.titles and sheet.titles[0] <= number <= sheet.titles[1]:
                continue
            height = sheet.height(number)
            if not height:
                continue
            automatic = row.get("ht") is None
            if not automatic and height < MOST * 0.95 and height <= room:
                continue
            needed, step = 0, 15
            for cell in row:
                place = sheet.places.get(id(cell))
                if not place:
                    continue
                merged = beside.get((number, place[0]))
                if merged and merged[3] > merged[1]:
                    continue
                lines, high = self.lines(cell, place[0], merged[2] if merged else place[0])
                if lines and len(lines) * high + 3 > needed:
                    needed, step = len(lines) * high + 3, high
            if needed > MOST or max(needed, height) > room:
                found[number] = max(needed, height), step
        return found

    def split_rows(self, tall, room):
        """Make several rows of each tall one. All its cells become merged cells over these rows."""
        data = self.root.find(MAIN + "sheetData")
        merged = {(m[1], m[0]): list(m) for m in self.sheet.merged}
        inside = {(r, c) for m in self.sheet.merged if m[3] > m[1] or m[2] > m[0]
                  for r in range(m[1], min(m[3], m[1] + 5000) + 1) if r in tall for c in range(m[0], m[2] + 1)}
        extra = []
        for number in sorted(tall):
            height, step = tall[number]
            pieces = max(2, math.ceil(height / max(step * 2, room / 30)))
            row = self.sheet.rows[number]
            row.set("ht", f"{height / pieces:.3f}")
            row.set("customHeight", "1")
            copies = []
            for _ in range(pieces - 1):
                new = ElementTree.Element(row.tag, dict(row.attrib))
                for cell in row:
                    if cell.tag == MAIN + "c":
                        ElementTree.SubElement(new, cell.tag, {k: v for k, v in cell.attrib.items() if k in ("r", "s")})
                copies.append(new)
            place = list(data).index(row) + 1
            for offset, new in enumerate(copies):
                data.insert(place + offset, new)
            for cell in row:
                column = self.sheet.places.get(id(cell), (None,))[0]
                if column and (number, column) not in inside:
                    extra.append([column, number, column, number])
            self.shifts.append((number, pieces - 1))
        # Number the rows again. The copies of a row still carry its old number.
        last_old, offset = None, 0
        for row in data:
            old = int(row.get("r"))
            offset = offset + 1 if old == last_old else 0
            new = self.moved(old) + offset
            row.set("r", str(new))
            for cell in row:
                if cell.get("r"):
                    cell.set("r", re.sub(r"\d+$", str(new), cell.get("r")))
            last_old = old
        areas = [[m[0], self.moved(m[1]), m[2], self.moved_end(m[3])] for m in list(merged.values()) + extra]
        self.write_merged(areas)

    def moved(self, row):
        return row + sum(count for number, count in self.shifts if number < row)

    def moved_end(self, row):
        return row + sum(count for number, count in self.shifts if number <= row)

    def write_merged(self, areas):
        old = self.root.find(MAIN + "mergeCells")
        if old is None:
            old = ElementTree.Element(MAIN + "mergeCells")
            followers = {MAIN + n for n in (
                "phoneticPr", "conditionalFormatting", "dataValidations", "hyperlinks", "printOptions", "pageMargins",
                "pageSetup", "headerFooter", "rowBreaks", "colBreaks", "customProperties", "cellWatches", "ignoredErrors",
                "smartTags", "drawing", "legacyDrawing", "legacyDrawingHF", "drawingHF", "picture", "oleObjects",
                "controls", "webPublishItems", "tableParts", "extLst")}
            place = next((i for i, e in enumerate(self.root) if e.tag in followers), len(self.root))
            self.root.insert(place, old)
        for child in list(old):
            old.remove(child)
        for left, top, right, bottom in areas:
            if (left, top) != (right, bottom):
                ElementTree.SubElement(old, MAIN + "mergeCell", ref=f"{letters(left)}{top}:{letters(right)}{bottom}")
        old.set("count", str(len(old)))

    def move_references(self):
        """The areas that this sheet names itself."""
        for tag in ("conditionalFormatting", "dimension", "autoFilter", "hyperlinks"):
            for element in self.root.iter(MAIN + tag):
                for own in element.iter():
                    for name in ("sqref", "ref"):
                        if own.get(name):
                            own.set(name, self.move_text(own.get(name)))
        for brk in self.root.findall(f"{MAIN}rowBreaks/{MAIN}brk"):
            brk.set("id", str(self.moved_end(int(brk.get("id", 0)))))

    def move_text(self, text):
        """A reference such as A1:C9 or $B$4 with the new row numbers."""
        def one(match):
            start = f"{match[1]}{self.moved(int(match[2]))}"
            return f"{start}:{match[3]}{self.moved_end(int(match[4]))}" if match[3] else start
        return re.sub(r"(\$?[A-Z]{1,3}\$?)(\d+)(?::(\$?[A-Z]{1,3}\$?)(\d+))?", one, text)

    # ------------------------------------------------------------ merged cells over the end of a page

    def divide(self, breaks):
        """Make one cell on each page of every merged cell that crosses one of these breaks. True when there were any."""
        areas, changed = [], False
        for merged in self.sheet.merged:
            left, top, right, bottom = merged
            ends = [b for b in breaks if top <= b < bottom]
            if not ends:
                areas.append(list(merged))
                continue
            changed = True
            parts = list(zip([top] + [b + 1 for b in ends], ends + [bottom]))
            areas += [[left, start, right, end] for start, end in parts]
            self.divide_text(merged, parts)
            self.close_borders(merged, parts)
        if changed:
            self.write_merged(areas)
        return changed

    def divide_text(self, merged, parts):
        left, top, right, _ = merged
        cell = self.sheet.filled.get((top, left))
        if cell is None:
            return
        heights = [sum(self.sheet.height(r) for r in range(start, end + 1)) for start, end in parts]
        lines, high = self.lines(cell, left, right)
        if len(lines) * high + 3 <= max(heights) or not lines:
            # It fits on one of the pages
            target = self.cell_at(parts[heights.index(max(heights))][0], left)
            if target is not cell:
                for child in list(cell):
                    cell.remove(child)
                    target.append(child)
                if "t" in cell.attrib:
                    target.set("t", cell.attrib.pop("t"))
                self.styles.like(target, cell)
            return
        given = 0
        for index, ((start, _), height) in enumerate(zip(parts, heights)):
            count = max(int((height - 3) / high), 0)
            if index == len(parts) - 1:
                count = len(lines) - given
                self.grow(parts[-1], count * high + 3 - height)
            else:
                count = self.whole_paragraphs(lines, given, count)
            own = lines[given:given + count]
            given += count
            target = self.cell_at(start, left)
            write_lines(target, own)
            if target is not cell:
                self.styles.like(target, cell)
            self.styles.variant(target, vertical="top")

    @staticmethod
    def whole_paragraphs(lines, start, count):
        """Fewer lines when that keeps a short paragraph together on the next page."""
        end = start + count
        if not 0 < end < len(lines):
            return count
        for back in range(4):
            if end - back <= start + count / 2:
                return count
            if lines[end - back - 1][1]:
                return count - back
        return count

    def grow(self, part, missing):
        """Make the rows of the last part higher, because the pages before it could not be filled to the last point."""
        if missing <= 0:
            return
        rows = [number for number in range(part[0], part[1] + 1) if self.sheet.height(number)]
        for number in rows:
            height = self.sheet.height(number) + missing / len(rows)
            self.cell_at(number, 1)  # Makes the row when the file has none
            self.sheet.rows[number].set("ht", f"{height:.3f}")
            self.sheet.rows[number].set("customHeight", "1")

    def close_borders(self, merged, parts):
        left, top, right, bottom = merged
        for column in range(left, right + 1):
            above = self.sheet.cells.get((top, column))
            below = self.sheet.cells.get((bottom, column))
            line = above is not None and self.styles.side(above, "top")
            line = line if line is not None and line is not False else below is not None and self.styles.side(below, "bottom")
            if line is None or line is False:
                continue
            for start, end in parts:
                if start != top:
                    self.styles.variant(self.cell_at(start, column), top=line)
                if end != bottom:
                    self.styles.variant(self.cell_at(end, column), bottom=line)

    def cell_at(self, number, column):
        """The cell at this place, made when the file has none."""
        cell = self.sheet.cells.get((number, column))
        if cell is not None:
            return cell
        data = self.root.find(MAIN + "sheetData")
        row = self.sheet.rows.get(number)
        if row is None:
            row = ElementTree.Element(MAIN + "row", r=str(number))
            data.insert(next((i for i, r in enumerate(data) if int(r.get("r", 0)) > number), len(data)), row)
            self.sheet.rows[number] = row
        cell = ElementTree.Element(MAIN + "c", r=f"{letters(column)}{number}")
        places = [self.sheet.places.get(id(c), (0,))[0] for c in row]
        row.insert(next((i for i, c in enumerate(places) if c > column), len(row)), cell)
        self.sheet.cells[number, column] = cell
        self.sheet.places[id(cell)] = column, number, column, number
        return cell


def letters(column):
    text = ""
    while column:
        column, rest = divmod(column - 1, 26)
        text = chr(65 + rest) + text
    return text


def has_results(xml):
    """Whether every formula has its result in the file, so the formula itself is not needed for printing."""
    cells = re.findall(rb"<(?:\w+:)?c\b[^>]*>(?:(?!</(?:\w+:)?c>).)*?<(?:\w+:)?f\b.*?</(?:\w+:)?c>", xml, re.DOTALL)
    return all(re.search(rb"<(?:\w+:)?v>[^<]", cell) or b't="str"' in cell for cell in cells)


def drop_formulas(xml):
    return re.sub(rb"<((?:\w+:)?)f\b(?:[^>]*/>|[^>]*>.*?</\1f>)", b"", xml, flags=re.DOTALL)


def to_xml(root):
    # Names that an attribute refers to are gone after writing, and x2t does not need them
    root.attrib.pop("{http://schemas.openxmlformats.org/markup-compatibility/2006}Ignorable", None)
    ElementTree.register_namespace("", MAIN[1:-1])
    ElementTree.register_namespace("r", "http://schemas.openxmlformats.org/officeDocument/2006/relationships")
    return ElementTree.tostring(root, encoding="UTF-8", xml_declaration=True)
