"""Gives an old .xls the page handling of an .xlsx.

x2t turns the .xls into an .xlsx, which `sheet_pages` can then prepare. Some page settings get lost on the way, so
they are read from the .xls and put back. A file that would lose anything else is not used, and the .xls itself is
printed as before. Names of records are from Microsoft's [MS-XLS].
"""
import re
import shutil
import struct
import sys
import zipfile
from pathlib import Path

import olefile

import sheet_pages

BOF, EOF, BOUND_SHEET, SETUP, WS_BOOL = 0x809, 0x0A, 0x85, 0xA1, 0x81
ROW_BREAKS, COLUMN_BREAKS, MERGED, OBJECT, NAME = 0x1B, 0x1A, 0xE5, 0x5D, 0x18
CHART, PICTURE = 5, 8
CHART_PART = 0x20
PRINT_AREA, PRINT_TITLES = 6, 7
MAX_SIZE = 20 * 1024 * 1024


class Counted:
    """What one worksheet, or the workbook, holds."""

    def __init__(self):
        self.setup = None
        self.fit = False
        self.breaks = self.merged = self.charts = self.pictures = self.areas = 0


def read(file: Path):
    """(the workbook, its worksheets in order), or None for a file with sheets that are no worksheets."""
    with olefile.OleFileIO(str(file)) as container:
        if not container.exists("Workbook"):
            return None
        data = container.openstream("Workbook").read()
    records, places, book = {}, [], Counted()
    place, start, depth = 0, 0, 0
    while place + 4 <= len(data):
        kind, size = struct.unpack_from("<HH", data, place)
        body = data[place + 4:place + 4 + size]
        if kind == BOF:
            if depth == 0:
                start = place
                records[start] = Counted()
            depth += 1
        elif kind == EOF:
            depth -= 1
        elif depth == 1:
            count(kind, body, records[start], book, places)
        place += 4 + size
    if any(sort != 0 for _, sort in places):
        return None
    return book, [records[position] for position, _ in places]


def count(kind, body, sheet, book, places):
    if kind == BOUND_SHEET:
        places.append((struct.unpack_from("<I", body)[0], body[5]))
    elif kind == SETUP:
        _, scale, _, wide, high, flags = struct.unpack_from("<6H", body)
        if not flags & 4:  # These values were never set
            sheet.setup = scale, wide, high, "portrait" if flags & 2 else "landscape"
    elif kind == WS_BOOL:
        sheet.fit = bool(struct.unpack_from("<H", body)[0] & 0x100)
    elif kind in (ROW_BREAKS, COLUMN_BREAKS):
        sheet.breaks += struct.unpack_from("<H", body)[0]
    elif kind == MERGED:
        sheet.merged += struct.unpack_from("<H", body)[0]
    elif kind == OBJECT and len(body) > 6:
        sort = struct.unpack_from("<H", body, 4)[0]
        sheet.charts += sort == CHART
        sheet.pictures += sort == PICTURE
    elif kind == NAME and struct.unpack_from("<H", body)[0] & 0x20 and len(body) > 15:
        book.areas += body[15] in (PRINT_AREA, PRINT_TITLES)


def keeps_all(book, sheets, xlsx):
    """Whether the .xlsx holds everything that was counted in the .xls."""
    names = xlsx.namelist()
    drawings = b"".join(xlsx.read(n) for n in names if n.startswith("xl/drawings/") and n.endswith(".xml"))
    worksheets = [xlsx.read(n) for n in names if re.fullmatch(r"xl/worksheets/[^/]+\.xml", n)]
    return (len(worksheets) == len(sheets)
            and sum(1 for n in names if re.fullmatch(r"xl/charts/chart\d+\.xml", n)) >= sum(s.charts for s in sheets)
            and len(re.findall(rb"<xdr:pic\b", drawings)) >= sum(s.pictures for s in sheets)
            and sum(x.count(b"<brk ") for x in worksheets) >= sum(s.breaks for s in sheets)
            and sum(x.count(b"<mergeCell ") for x in worksheets) >= sum(s.merged for s in sheets)
            and xlsx.read("xl/workbook.xml").count(b"_xlnm.Print_") >= book.areas)


def with_setup(xml, sheet):
    """The worksheet with the scale of the .xls."""
    if not sheet.setup:
        return re.sub(rb'(<pageSetup\b[^>]*?) scale="\d+"', rb"\1", xml)
    scale, wide, high, orientation = sheet.setup
    values = {b"scale": scale if 10 <= scale <= 400 else 100, b"fitToWidth": wide, b"fitToHeight": high,
              b"orientation": orientation}

    def setup(match):
        element = match[0]
        for name, value in values.items():
            element = re.sub(rb'\s%s="[^"]*"' % name, b"", element)
            element = element.replace(b"<pageSetup", b'<pageSetup %s="%s"' % (name, str(value).encode()), 1)
        return element
    xml = re.sub(rb"<pageSetup\b[^>]*>", setup, xml, count=1)
    if sheet.fit and b"fitToPage=" not in xml:
        fit = b'<pageSetUpPr fitToPage="1"/>'
        xml = re.sub(rb"<sheetPr\b([^>]*)/>", rb"<sheetPr\1>" + fit + b"</sheetPr>", xml, count=1) \
            if re.search(rb"<sheetPr\b[^>]*/>", xml) else xml.replace(b"</sheetPr>", fit + b"</sheetPr>", 1)
    return xml


def to_xlsx(source: Path, run):
    """
    An .xlsx whose pages are prepared, or None when the .xls should be printed itself.
    `run(target)` lets x2t write the .xlsx.
    """
    target = source.with_name("sheet.xlsx")
    if source.stat().st_size > MAX_SIZE:
        return None
    try:
        counted = read(source)
        if not counted or run(target) != 0 or not target.is_file():
            return None
        book, sheets = counted
        changed = target.with_suffix(".setup")
        with zipfile.ZipFile(target) as xlsx:
            if not keeps_all(book, sheets, xlsx):
                print("the .xls keeps more than its .xlsx", flush=True)
                return None
            parts = {part: sheets[number] for number, part in sheet_pages.visible_sheets(xlsx)}
            with zipfile.ZipFile(changed, "w", zipfile.ZIP_DEFLATED) as copy:
                for item in xlsx.infolist():
                    if item.filename in parts:
                        copy.writestr(item, with_setup(xlsx.read(item), parts[item.filename]))
                    else:
                        with xlsx.open(item) as original, copy.open(item, "w") as place:
                            shutil.copyfileobj(original, place)
        changed.replace(target)
        return target if sheet_pages.prepare(target) else None
    except Exception as problem:
        # Never the message, which may hold text of the document
        print(f"old sheet not prepared: {type(problem).__name__}", file=sys.stderr, flush=True)
        return None
