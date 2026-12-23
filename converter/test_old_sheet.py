import tempfile
import unittest
import zipfile
from pathlib import Path

import old_sheet
import server

DATA = Path(__file__).parent / "testdata"


class OldSheetTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_reads_what_a_sheet_holds(self):
        book, (sheet,) = old_sheet.read(DATA / "long-merged-text.xls")
        self.assertEqual((80, 1, 1, "portrait"), sheet.setup)
        self.assertEqual((1, 2, 0, 0, False), (sheet.breaks, sheet.merged, sheet.charts, sheet.pictures, sheet.fit))

    def test_puts_the_scale_and_the_number_of_pages_back(self):
        sheet = old_sheet.Counted()
        sheet.setup, sheet.fit = (100, 1, 3, "landscape"), True
        xml = old_sheet.with_setup(b'<worksheet><sheetPr/><pageSetup paperSize="9" scale="90" fitToHeight="1" orientation="portrait"/></worksheet>', sheet)
        self.assertIn(b'<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>', xml)
        for part in (b'scale="100"', b'fitToHeight="3"', b'orientation="landscape"', b'paperSize="9"'):
            self.assertEqual(1, xml.count(part))

    def test_a_file_that_loses_a_chart_is_not_used(self):
        book, sheets = old_sheet.read(DATA / "long-merged-text.xls")

        def written(charts):
            file = self.folder / "a.xlsx"
            with zipfile.ZipFile(file, "w") as xlsx:
                xlsx.writestr("xl/workbook.xml", "<workbook/>")
                xlsx.writestr("xl/worksheets/sheet1.xml", '<brk id="1"/><mergeCell ref="A1:A2"/><mergeCell ref="B1:B2"/>')
                for number in range(charts):
                    xlsx.writestr(f"xl/charts/chart{number + 1}.xml", "")
            return zipfile.ZipFile(file)

        self.assertTrue(old_sheet.keeps_all(book, sheets, written(0)))
        sheets[0].charts = 1
        self.assertFalse(old_sheet.keeps_all(book, sheets, written(0)))
        self.assertTrue(old_sheet.keeps_all(book, sheets, written(1)))

    @unittest.skipUnless(Path(server.X2T).exists(), "needs x2t")
    def test_long_text_continues_on_the_next_page(self):
        source, temp = self.folder / "source.xls", self.folder / "tmp"
        source.write_bytes((DATA / "long-merged-text.xls").read_bytes())
        temp.mkdir()
        made = old_sheet.to_xlsx(source, lambda target: server.run_x2t(source, target, temp, self.folder, kind=server.XLSX))
        with zipfile.ZipFile(made) as xlsx:
            sheet = xlsx.read("xl/worksheets/sheet1.xml").decode()
        self.assertGreater(sheet.count("<mergeCell "), 2)
        self.assertIn("Baris 90 catatan", sheet)

    def test_a_damaged_file_is_left_to_x2t(self):
        source = self.folder / "source.xls"
        source.write_bytes((DATA / "long-merged-text.xls").read_bytes()[:3000])
        self.assertIsNone(old_sheet.to_xlsx(source, lambda target: 0))


if __name__ == "__main__":
    unittest.main()
