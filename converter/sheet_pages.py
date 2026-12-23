"""Prepares the pages of a spreadsheet, so that nothing is cut where a page ends. These steps only change the sheets
that need it, in the converter's own copy; everything else in the file stays as it is.

1. Someone who sets page breaks by hand means each part to be one page. When a part is slightly too high at the
   scale that fits all columns, the sheet is made smaller until it fits, and the columns fill the width again.
2. A sheet that must fit on a number of pages is made smaller until it does, which x2t does not do.
3. Like Excel, x2t moves a whole row to the next page, but a merged cell of several rows is drawn on both pages,
   and its text is cut where the first one ends. The page then ends above that cell, or, when the cell is large,
   it is divided at the end of the page. A row that is higher than a page is divided too (see tall_rows.py).
"""
import math
import re
import shutil
import sys
import zipfile
from xml.etree import ElementTree

import tall_rows

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RELATION = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
MAX_XML = 40 * 1024 * 1024

# Width and height in points
PAPER = {1: (612, 792), 3: (792, 1224), 5: (612, 1008), 8: (841.9, 1190.6), 9: (595.3, 841.9), 11: (419.5, 595.3),
         12: (728.5, 1031.8), 13: (515.9, 728.5)}
# Leaves room for the rounding of row heights
SAFE = 0.998
AIR = 0.97  # A sheet that is made smaller fills this much of the page, about as in Excel
KEPT_FREE = 17.1  # Points of the width (6 mm) that x2t does not use when it fits the columns to the page
DEBUG = False  # Tests that look for mistakes want them raised
# A page that would become emptier than this keeps its cut cell
MIN_FILLED = 0.4
# Parts that need a smaller scale than this were not meant for one page
MIN_SHRINK = 0.8
MAX_WIDENING = 1.2
MAX_ROUNDS = 40
# Elements that must come after <rowBreaks>
AFTER = ("colBreaks", "customProperties", "cellWatches", "ignoredErrors", "smartTags", "drawing", "legacyDrawing",
         "legacyDrawingHF", "drawingHF", "picture", "oleObjects", "controls", "webPublishItems", "tableParts", "extLst")


def column_number(letters):
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


def area(reference):
    """(first column, first row, last column, last row) of A1:C3 or $A$1:$C$3."""
    match = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)(?::\$?([A-Z]+)\$?(\d+))?", reference)
    if not match:
        return None
    left, top, right, bottom = match.groups()
    return column_number(left), int(top), column_number(right or left), int(bottom or top)


def digit_width(styles):
    """Width in pixels of a digit in the font that column widths are counted in."""
    font = styles.find(f"{MAIN}fonts/{MAIN}font")
    size = font.find(f"{MAIN}sz") if font is not None else None
    name = font.find(f"{MAIN}name") if font is not None else None
    em = 0.507 if name is None or name.get("val") in ("Calibri", "Aptos Narrow", "Carlito") else 0.556
    return max(round(float(size.get("val")) * 96 / 72 * em), 1) if size is not None else 7


def flag(element, name, default="0"):
    return element is not None and element.get(name, default) in ("1", "true")


def whole_pixels(points):
    """The height that x2t gives a row."""
    return math.floor(points * 4 / 3 + 0.001) * 0.75

class Sheet:
    def __init__(self, root, printed, titles, digit, strings=()):
        self.root = root
        self.strings = strings
        self.automatic = {}  # Heights of rows for which the file has none, once `tall_rows` has measured them
        self.format = root.find(MAIN + "sheetFormatPr")
        self.rows = {int(row.get("r")): row for row in root.iter(MAIN + "row") if row.get("r")}
        self.merged = [m for m in (area(c.get("ref", "")) for c in root.iter(MAIN + "mergeCell")) if m]
        # The place of each cell as (column, row, column, row), and the cells by (row, column)
        self.places = {id(c): place for row in self.rows.values() for c in row if (place := area(c.get("r", "")))}
        self.cells = {(self.places[id(c)][1], self.places[id(c)][0]): c
                      for row in self.rows.values() for c in row if id(c) in self.places}
        self.filled = {place: cell for place, cell in self.cells.items() if len(cell)}
        used = [self.places[id(c)] for c in self.filled.values()] + [m for m in self.merged if (m[1], m[0]) in self.filled]
        self.printed = printed or (used and (1, 1, max(u[2] for u in used), max(u[3] for u in used))) or None
        self.titles = titles
        self.digit = digit

    def has_long_text(self, merged):
        """Whether the text of a merged cell surely takes several lines."""
        cell = self.filled.get((merged[1], merged[0]))
        if cell is None:
            return False
        text = self.text(cell)
        return "\n" in text.strip() or len(text) * 0.7 > self.width(merged[0], merged[2]) / 5.25

    def text(self, cell):
        value = cell.find(MAIN + "v")
        if cell.get("t") == "s":
            index = int(value.text) if value is not None else -1
            return self.strings[index] if 0 <= index < len(self.strings) else ""
        holder = cell.find(MAIN + "is")
        return "".join(t for t, _ in tall_rows.runs_of(holder)) if holder is not None else ""

    def spills_over(self):
        """Whether text runs on past the last column, which makes the printed area wider than its columns."""
        last = self.printed[2]
        room = self.width(last, last)
        return any(place[1] == last and len(self.text(cell)) * 4 > room for place, cell in self.filled.items())

    def height(self, number):
        row = self.rows.get(number)
        if flag(row, "hidden"):
            return 0
        if row is not None and row.get("ht"):
            return whole_pixels(float(row.get("ht")))
        if self.format is None or flag(self.format, "zeroHeight"):
            return max(15, self.automatic.get(number, 0)) if self.format is None else 0
        return max(whole_pixels(float(self.format.get("defaultRowHeight", 15))), self.automatic.get(number, 0))

    def width(self, first=None, last=None):
        """Width of columns in points, or else of all that are printed."""
        if first is None:
            first, _, last, _ = self.printed
        usual = 9.14
        if self.format is not None:
            usual = float(self.format.get("defaultColWidth") or float(self.format.get("baseColWidth", 8)) + 5 / self.digit)
        widths = dict.fromkeys(range(first, last + 1), usual)
        for column in self.root.iter(MAIN + "col"):
            for number in range(max(first, int(column.get("min"))), min(last, int(column.get("max"))) + 1):
                widths[number] = 0 if flag(column, "hidden") else float(column.get("width", usual))
        return sum(int((256 * w + int(128 / self.digit)) / 256 * self.digit) for w in widths.values()) * 0.75

    def measure_page(self):
        """Set the size of a page and the scale of the sheet; False when these cannot be known."""
        setup, margins = self.root.find(MAIN + "pageSetup"), self.root.find(MAIN + "pageMargins")
        fit = flag(self.root.find(f"{MAIN}sheetPr/{MAIN}pageSetUpPr"), "fitToPage")
        code = int(setup.get("paperSize", 1)) if setup is not None else 9
        if code not in PAPER:
            return False
        # How many pages high the sheet may be at most; 0 for any number
        self.most_pages = int(setup.get("fitToHeight", 1) if setup is not None else 1) if fit else 0
        wide, high = PAPER[code]
        if setup is not None and setup.get("orientation") == "landscape":
            wide, high = high, wide
        side = {name: float(margins.get(name, 0.75)) * 72 if margins is not None else 54
                for name in ("left", "right", "top", "bottom")}
        width = self.width()
        if not width:
            return False
        self.margins = side | {name: float(margins.get(name, 0.3)) * 72 if margins is not None else 21.6
                               for name in ("header", "footer")}
        self.page_width, self.page_height = wide - side["left"] - side["right"], (high - side["top"] - side["bottom"]) * SAFE
        # The scale that x2t takes, and the smaller one that the file may ask for
        self.scale = math.floor(min(1, (self.page_width - KEPT_FREE) / width) * 100) / 100
        self.wanted = min(self.scale, int(setup.get("scale", 100)) / 100 if setup is not None and not fit else 1)
        return self.scale >= 0.1

    def manual_breaks(self):
        return {int(brk.get("id", 0)) for brk in self.root.findall(f"{MAIN}rowBreaks/{MAIN}brk")}


def plan_scale(sheet):
    """A smaller scale at which every part between two page breaks fits on a page, or None."""
    _, first, _, last = sheet.printed
    if sheet.most_pages:
        height = sum(sheet.height(row) for row in range(first, last + 1))
        scale = math.floor(sheet.page_height * AIR * sheet.most_pages / height * 100) / 100 if height else 1
        return max(scale, 0.1) if scale < sheet.scale else None
    smaller = sheet.wanted if sheet.wanted < sheet.scale and not sheet.spills_over() else None
    ends = sorted(row for row in sheet.manual_breaks() if first <= row < last)
    if not ends:
        return smaller
    parts = [sum(sheet.height(row) for row in range(start, end + 1))
             for start, end in zip([first] + [row + 1 for row in ends], ends + [last])]
    if sheet.titles:
        title = sum(sheet.height(row) for row in range(sheet.titles[0], sheet.titles[1] + 1))
        parts = parts[:1] + [part + title for part in parts[1:]]
    scale = math.floor(sheet.page_height * AIR / max(parts) * 100) / 100 if max(parts) else 1
    return scale if MIN_SHRINK * sheet.wanted <= scale < sheet.wanted else smaller


def plan_breaks(sheet):
    """The rows after which a page ends, and whether that differs from what x2t would do or cuts a merged cell."""
    room = sheet.page_height / sheet.scale
    _, first, _, last = sheet.printed
    title = sum(sheet.height(row) for row in range(sheet.titles[0], sheet.titles[1] + 1)) if sheet.titles else 0
    manual = sheet.manual_breaks()
    texts = [(m[1], m[3]) for m in sheet.merged if m[3] > m[1] and sheet.has_long_text(m)]
    # Such as a label beside a whole block of rows; it may run over the page
    texts = [t for t in texts if sum(sheet.height(row) for row in range(t[0], t[1] + 1)) <= room / 2]

    breaks, moved = [], False
    start, used, row = first, 0, first
    while row <= last:
        height = sheet.height(row)
        if row > start and used + height > room:
            begin = row
            while cut := [top for top, bottom in texts if top < begin <= bottom]:
                begin = min(cut)
            if begin < row and begin > start and sum(sheet.height(r) for r in range(start, begin)) >= MIN_FILLED * room:
                moved = True
                row = begin
            breaks.append(row - 1)
            start, used = row, title
            continue
        used += height
        if row in manual:
            start, used = row + 1, title
        row += 1
    ends = sorted(manual | set(breaks))
    cut = any(m[1] <= end < m[3] and (m[1], m[0]) in sheet.filled for m in sheet.merged for end in ends)
    return ends, moved or cut


def with_breaks(xml, breaks):
    """The sheet with these page breaks instead of its own."""
    prefix = re.search(rb"<((?:\w+:)?)worksheet[\s>]", xml)[1]
    items = b"".join(b'<%sbrk id="%d" max="16383" man="1"/>' % (prefix, row) for row in breaks)
    element = b'<%srowBreaks count="%d" manualBreakCount="%d">%s</%srowBreaks>' % (
        prefix, len(breaks), len(breaks), items, prefix)
    old = re.compile(rb"<%srowBreaks\b(?:[^>]*/>|.*?</%srowBreaks>)" % (prefix, prefix), re.DOTALL)
    if old.search(xml):
        return old.sub(lambda _: element, xml, count=1)
    data_end = xml.rfind(b"sheetData")
    following = re.compile(rb"<%s(?:%s)\b|</%sworksheet>" % (prefix, "|".join(AFTER).encode(), prefix))
    place = following.search(xml, data_end).start()
    return xml[:place] + element + xml[place:]


def with_scale(xml, sheet, scale):
    """
    The sheet with columns and margins that make it as small as this scale. x2t always fits the columns to the width
    of the page, so wider columns make everything smaller, and wider margins do the same where columns cannot grow.
    """
    prefix = re.search(rb"<((?:\w+:)?)worksheet[\s>]", xml)[1]
    # A drawing would be stretched with the columns, and a sheet for one page is often a form
    usable = sheet.page_width - KEPT_FREE
    fixed = b"<drawing" in xml or sheet.most_pages or sheet.wanted < sheet.scale
    widening = 1 if fixed else min(max(usable / (sheet.width() * (scale + 0.004)), 1), MAX_WIDENING)
    if widening > 1:
        xml = re.sub(rb'(<%scol\b[^>]*?\bwidth=")([\d.]+)' % prefix,
                     lambda m: m[1] + b"%.4f" % (float(m[2]) * widening), xml)
    spare = usable - sheet.width() * widening * (scale + 0.004)
    if spare > 1:
        side = dict(sheet.margins)
        middle = b'horizontalCentered="1"' in xml
        side["left"] += spare / 2 if middle else 0
        side["right"] += spare / 2 if middle else spare
        margins = b"<%spageMargins %s/>" % (
            prefix, b" ".join(b'%s="%.4f"' % (name.encode(), value / 72) for name, value in side.items()))
        old = re.compile(rb"<%spageMargins\b[^>]*/>" % prefix)
        if old.search(xml):
            return old.sub(margins, xml, count=1)
        following = re.compile(rb"<%s(?:%s)\b|</%sworksheet>" % (
            prefix, "|".join(("pageSetup", "headerFooter", "rowBreaks") + AFTER).encode(), prefix))
        place = following.search(xml, xml.rfind(b"sheetData")).start()
        xml = xml[:place] + margins + xml[place:]
    return xml


def defined_areas(workbook):
    """The print area and repeated rows of each sheet, by its number."""
    printed, titles = {}, {}
    for name in workbook.iter(MAIN + "definedName"):
        sheet, text = name.get("localSheetId"), name.text or ""
        if sheet is None:
            continue
        if name.get("name") == "_xlnm.Print_Area":
            printed[int(sheet)] = area(text.rsplit("!", 1)[-1])  # None for several areas
        elif name.get("name") == "_xlnm.Print_Titles":
            rows = re.search(r"!\$(\d+):\$(\d+)$", text)
            if rows:
                titles[int(sheet)] = int(rows[1]), int(rows[2])
    return printed, titles


def visible_sheets(book):
    """(number, part name) of each sheet that is printed."""
    workbook = ElementTree.fromstring(book.read("xl/workbook.xml"))
    relations = {r.get("Id"): r.get("Target") for r in ElementTree.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
    for number, entry in enumerate(workbook.iter(MAIN + "sheet")):
        target = relations.get(entry.get(RELATION), "")
        part = target.lstrip("/") if target.startswith("/") else "xl/" + target
        if entry.get("state", "visible") == "visible" and part in book.namelist() and "worksheets/" in part:
            yield number, part


def shared_strings(book):
    if "xl/sharedStrings.xml" not in book.namelist() or book.getinfo("xl/sharedStrings.xml").file_size > MAX_XML:
        return []
    root = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
    return list(root)


def changed_parts(book):
    """{part name: new content} for the parts of the file that need it."""
    styles_root = ElementTree.fromstring(book.read("xl/styles.xml"))
    digit, styles = digit_width(styles_root), tall_rows.Styles(styles_root)
    printed, titles = defined_areas(ElementTree.fromstring(book.read("xl/workbook.xml")))
    items = shared_strings(book)
    strings = ["".join(text for text, _ in tall_rows.runs_of(item)) for item in items]
    long_text = any(len(text) > 300 or text.count("\n") > 15 for text in strings)
    result, moved = {}, {}
    for number, part in visible_sheets(book):
        if number in printed and printed[number] is None or book.getinfo(part).file_size > MAX_XML:
            continue
        xml = book.read(part)
        may_be_tall = long_text or b"inlineStr" in xml or re.search(rb'\bht="[2-9]\d\d', xml)
        if not may_be_tall and not any(name in xml for name in (b"mergeCell", b"rowBreaks", b"fitToPage", b" scale=")):
            continue
        own = printed.get(number), titles.get(number)
        def make(root):
            made = Sheet(root, *own, digit, strings)
            tall_rows.Flow(made, styles, items).measure_automatic()
            return made
        sheet = make(ElementTree.fromstring(xml))
        if not sheet.printed or sheet.printed[3] - sheet.printed[1] > 20000 or not sheet.measure_page():
            continue
        scale = plan_scale(sheet)
        if scale:
            result[part] = xml = with_scale(xml, sheet, scale)
            sheet = make(ElementTree.fromstring(xml))
            sheet.measure_page()
            sheet.scale = scale
        if sheet.most_pages == 1:
            continue
        flow = tall_rows.Flow(sheet, styles, items)
        room = sheet.page_height / sheet.scale - sum(
            sheet.height(r) for r in range(sheet.titles[0], sheet.titles[1] + 1)) if sheet.titles else (
            sheet.page_height / sheet.scale)
        tall = flow.find_tall_rows(room) if may_be_tall and room > 60 else {}
        pieces = sum(height for height, _ in tall.values()) / room * 30
        if tall and pieces < tall_rows.MAX_PIECES and all(
                tall_rows.has_results(book.read(p)) for _, p in visible_sheets(book)):
            flow.split_rows(tall, room)
            flow.move_references()
            moved[number] = part, flow
            scale, own = sheet.scale, [
                sheet.printed and (sheet.printed[0], flow.moved(sheet.printed[1]), sheet.printed[2], flow.moved_end(sheet.printed[3])),
                sheet.titles and (flow.moved(sheet.titles[0]), flow.moved_end(sheet.titles[1]))]
            sheet = flow.sheet = make(flow.root)
            sheet.measure_page()
            sheet.scale = scale
        breaks, needed = plan_breaks(sheet)
        divided = False
        for _ in range(MAX_ROUNDS):
            if not flow.divide(breaks):
                break
            # The last part of a text may have become higher, which moves what comes after it
            divided = needed = True
            scale = sheet.scale
            sheet = flow.sheet = make(flow.root)
            sheet.measure_page()
            sheet.scale = scale
            breaks, _ = plan_breaks(sheet)
        if divided or flow.shifts:
            xml, needed = tall_rows.to_xml(flow.root), True
        if needed:
            result[part] = with_breaks(xml, breaks) if breaks else xml
    if styles.changed:
        result["xl/styles.xml"] = tall_rows.to_xml(styles_root)
    if moved:
        move_the_rest(book, result, moved)
    return result

def move_the_rest(book, result, moved):
    """Other parts of the file that name rows which have moved: print areas, charts, drawings and tables."""
    workbook = book.read("xl/workbook.xml")
    names = [entry.get("name") for entry in ElementTree.fromstring(workbook).iter(MAIN + "sheet")]
    for _, part in visible_sheets(book):
        result[part] = tall_rows.drop_formulas(result.get(part) or book.read(part))

    def moved_name(match):
        sheet = re.search(rb'localSheetId="(\d+)"', match[0])
        if not sheet or int(sheet[1]) not in moved or b"_xlnm.Print" not in match[1]:
            return match[0]
        flow = moved[int(sheet[1])][1]
        rows = re.sub(r"\$(\d+):\$(\d+)$", lambda m: f"${flow.moved(int(m[1]))}:${flow.moved_end(int(m[2]))}", match[2].decode())
        return match[1] + (rows if rows != match[2].decode() else flow.move_text(rows)).encode() + match[3]
    result["xl/workbook.xml"] = re.sub(
        rb"(<(?:\w+:)?definedName\b[^>]*>)([^<]*)(</(?:\w+:)?definedName>)", moved_name, workbook)

    for number, (part, flow) in moved.items():
        folder, file = part.rsplit("/", 1)
        relations = f"{folder}/_rels/{file}.rels"
        targets = re.findall(r'Target="(?:\.\.|/xl)/((?:drawings|tables)/[^"]+\.xml)"', book.read(relations).decode()) \
            if relations in book.namelist() else []
        for target in ("xl/" + t for t in targets):
            text = (result.get(target) or book.read(target)).decode()
            if "/drawings/" in target:
                # Drawings count rows from 0
                text = re.sub(r"(<(?:\w+:)?row>)(\d+)(</(?:\w+:)?row>)", lambda m: f"{m[1]}{flow.moved(int(m[2]) + 1) - 1}{m[3]}", text)
            else:
                text = re.sub(r'(\bref=")([^"]+)(")', lambda m: m[1] + flow.move_text(m[2]) + m[3], text)
            result[target] = text.encode()
        own = re.escape(names[number].replace("'", "''"))
        for chart in [n for n in book.namelist() if re.fullmatch(r"xl/charts/chart\d+\.xml", n)]:
            text = (result.get(chart) or book.read(chart)).decode()
            result[chart] = re.sub(rf"(<(?:\w+:)?f>(?:'{own}'|{own})!)([^<]+)(</(?:\w+:)?f>)",
                                   lambda m: m[1] + flow.move_text(m[2]) + m[3], text).encode()

def prepare(source):
    """
    Change the file in place, and return whether anything was changed.
    A file that this code does not understand stays as it is.
    """
    temporary = source.with_suffix(".pages")
    try:
        with zipfile.ZipFile(source) as book:
            sheets = changed_parts(book)
            if not sheets:
                return False
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as copy:
                for item in book.infolist():
                    if item.filename in sheets:
                        copy.writestr(item, sheets[item.filename])
                    else:
                        with book.open(item) as original, copy.open(item, "w") as target:
                            shutil.copyfileobj(original, target)
        temporary.replace(source)
        return True
    except Exception as problem:
        if DEBUG:
            raise
        # Never the message, which may hold text of the document
        print(f"pages not prepared: {type(problem).__name__}", file=sys.stderr, flush=True)
        temporary.unlink(missing_ok=True)
        return False
