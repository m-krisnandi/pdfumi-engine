import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import sheet_pages

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def workbook(path, rows, merges, breaks=(), setup="", extra="", head="", text="teks panjang " * 20):
    """A sheet of A4 pages with one wide column B, whose rows have these heights."""
    cells = "".join(f'<row r="{n}" ht="{h}" customHeight="1"><c r="A{n}"><v>{n}</v></c>'
                    f'<c r="B{n}" s="1" t="inlineStr"><is><t>{text}</t></is></c></row>'
                    for n, h in enumerate(rows, start=1))
    parts = {
        "xl/workbook.xml": f'<workbook {NS} xmlns:r="{REL}"><sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                      '<Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/styles.xml": f'<styleSheet {NS}><fonts><font><sz val="11"/><name val="Calibri"/></font></fonts>'
                         '<borders><border/><border><left/><right/><top style="thin"/><bottom style="thin"/><diagonal/></border></borders>'
                         '<cellXfs count="2"><xf borderId="0" fontId="0"/><xf borderId="1" fontId="0" applyAlignment="1">'
                         '<alignment wrapText="1" vertical="center"/></xf></cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml":
            f'<worksheet {NS}>{head}<cols><col min="1" max="1" width="5" customWidth="1"/><col min="2" max="2" width="70" '
            f'customWidth="1"/></cols><sheetData>{cells}</sheetData><mergeCells>'
            + "".join(f'<mergeCell ref="{m}"/>' for m in merges) + "</mergeCells>"
            '<pageMargins left="0.5" right="0.5" top="0.5" bottom="0.5" header="0" footer="0"/>' + setup
            + (f'<rowBreaks count="{len(breaks)}">' + "".join(f'<brk id="{b}" man="1"/>' for b in breaks)
               + "</rowBreaks>" if breaks else "") + extra + "</worksheet>",
        "xl/media/image1.png": "gambar",
    }
    with zipfile.ZipFile(path, "w") as book:
        for name, text in parts.items():
            book.writestr(name, text)


class SheetPagesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "source.xlsx"
        sheet_pages.DEBUG = True
        self.addCleanup(setattr, sheet_pages, "DEBUG", False)

    def scale(self, sheet):
        """The scale at which the columns are as wide as the page, which is what x2t takes."""
        widths = [float(w) * 7 * 0.75 for w in re.findall(r'<col [^>]*width="([\d.]+)"', sheet)]
        sides = sum(float(re.search(name + r'="([\d.]+)"', sheet)[1]) for name in ("left", "right")) * 72
        return min((595.3 - sides - sheet_pages.KEPT_FREE) / sum(widths), 1)

    def prepare(self, *args, **more):
        workbook(self.file, *args, **more)
        before = self.file.read_bytes()
        sheet_pages.prepare(self.file)
        with zipfile.ZipFile(self.file) as book:
            self.assertEqual(b"gambar", book.read("xl/media/image1.png"))
            sheet = book.read("xl/worksheets/sheet1.xml").decode()
        breaks = [int(n) for n in re.findall(r'<brk id="(\d+)"', sheet)]
        return self.scale(sheet), breaks, sheet, self.file.read_bytes() != before

    def test_a_page_ends_above_a_merged_cell_that_would_be_cut(self):
        _, breaks, sheet, _ = self.prepare([100] * 12, ["B7:B9"])
        self.assertEqual(6, breaks[0])
        self.assertLess(sheet.index("<pageMargins"), sheet.index("<rowBreaks"))

    def test_a_sheet_without_a_cut_cell_is_not_touched(self):
        self.assertFalse(self.prepare([100] * 12, ["B1:B2"])[3])
        self.assertFalse(self.prepare([100] * 12, [])[3])

    def texts(self, sheet):
        """{cell: text} of the sheet."""
        return {c.get("r"): "".join(c.itertext()) for c in ElementTree.fromstring(sheet).iter(sheet_pages.MAIN + "c")}

    def test_a_label_beside_many_rows_gets_a_cell_on_each_page(self):
        _, breaks, sheet, _ = self.prepare([100] * 12, ["B1:B12"], text="Bagian A")
        self.assertEqual([7], breaks)
        self.assertEqual(["B1:B7", "B8:B12"], re.findall(r'<mergeCell ref="([^"]+)"', sheet))
        self.assertEqual("Bagian A", self.texts(sheet)["B1"])

    def test_a_long_text_in_a_merged_cell_continues_on_the_next_page(self):
        lines = [f"baris {n}" for n in range(1, 71)]
        _, breaks, sheet, _ = self.prepare([100] * 12, ["B1:B12"], text="\n".join(lines))
        texts = self.texts(sheet)
        self.assertEqual(lines, [t for c in ("B1", f"B{breaks[0] + 1}") for t in texts[c].strip().split("\n")])

    def test_a_row_higher_than_a_page_becomes_several_rows(self):
        lines = [f"baris {n}" for n in range(1, 151)]
        _, breaks, sheet, _ = self.prepare([409], [], text="\n".join(lines))
        parts = [t for c, t in self.texts(sheet).items() if c.startswith("B") and t.strip()]
        self.assertEqual(lines, [line for part in parts for line in part.strip().split("\n")])
        self.assertEqual(len(parts), len(breaks) + 1)
        heights = {int(r): float(h) for r, h in re.findall(r'<row r="(\d+)"[^>]*? ht="([\d.]+)"', sheet)}
        for start, end in zip([1] + [b + 1 for b in breaks], breaks + [max(heights)]):
            self.assertLess(sum(heights[r] for r in range(start, end + 1)), 841.9 - 72 + 1)

    def test_rows_that_fit_are_not_divided(self):
        self.assertFalse(self.prepare([409, 300], [], text="pendek")[3])

    def test_the_part_before_a_manual_break_gets_one_page(self):
        before = self.prepare([100] * 12, [])[0]
        scale, breaks, sheet, _ = self.prepare([100] * 12, [], breaks=(8,), setup='<pageSetup paperSize="9"/>')
        self.assertEqual([8], breaks)
        self.assertLess(scale, before)
        self.assertLessEqual(800 * int(scale * 100) / 100, 841.9 - 72)
        self.assertGreater(float(re.search(r'min="2" max="2" width="([\d.]+)"', sheet)[1]), 70)

    def test_columns_keep_their_width_when_there_is_a_drawing(self):
        scale, _, sheet, _ = self.prepare([100] * 12, [], breaks=(8,), extra='<drawing r:id="d" xmlns:r="x"/>')
        self.assertLessEqual(800 * int(scale * 100) / 100, 841.9 - 72)
        self.assertIn('width="70"', sheet)

    def test_a_part_much_higher_than_a_page_keeps_its_scale(self):
        self.assertFalse(self.prepare([100] * 24, [], breaks=(12,))[3])

    def test_a_sheet_that_must_fit_on_one_page_is_made_smaller(self):
        setup = '<pageSetup paperSize="9" fitToHeight="1"/>'
        self.assertFalse(self.prepare([100] * 12, [], setup=setup)[3])
        scale, _, sheet, _ = self.prepare([100] * 12, [], setup=setup, head='<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>')
        self.assertLessEqual(1200 * int(scale * 100) / 100, 841.9 - 72)
        self.assertIn('width="70"', sheet)

    def test_the_scale_of_the_file_is_kept(self):
        self.assertEqual(50, int(self.prepare([100] * 3, [], setup='<pageSetup paperSize="9" scale="50"/>', text="A")[0] * 100))

    def test_a_strange_file_stays_as_it_is(self):
        sheet_pages.DEBUG = False
        self.file.write_bytes(b"bukan zip")
        self.assertFalse(sheet_pages.prepare(self.file))
        self.assertEqual(b"bukan zip", self.file.read_bytes())


if __name__ == "__main__":
    unittest.main()
