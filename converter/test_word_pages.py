import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import word_pages
from word_pages import W

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
STYLES = f"""<w:styles {NS}><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:asciiTheme="minorHAnsi" w:eastAsiaTheme="minorEastAsia"/>
<w:sz w:val="21"/></w:rPr></w:rPrDefault></w:docDefaults><w:style w:type="paragraph" w:default="1" w:styleId="a"/>
<w:style w:type="paragraph" w:styleId="big"><w:basedOn w:val="a"/><w:rPr><w:sz w:val="48"/></w:rPr></w:style></w:styles>"""
THEME = """<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:themeElements><a:fontScheme><a:minorFont>
<a:latin typeface="游明朝"/><a:ea typeface=""/><a:font script="Jpan" typeface="游明朝"/></a:minorFont></a:fontScheme></a:themeElements></a:theme>"""
GRID = '<w:docGrid w:type="lines" w:linePitch="360"/>'
PAGE = '<w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="100" w:right="200" w:bottom="300" w:left="400"/>'


def paragraph(text, settings="", letters=""):
    return f"<w:p><w:pPr>{settings}</w:pPr><w:r><w:rPr>{letters}</w:rPr><w:t>{text}</w:t></w:r></w:p>"


class WordPagesTest(unittest.TestCase):
    def setUp(self):
        word_pages.DEBUG = True
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "source.docx"

    def prepare(self, body, section=GRID, settings=""):
        with zipfile.ZipFile(self.path, "w") as package:
            package.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}<w:sectPr>{PAGE}{section}</w:sectPr></w:body></w:document>")
            package.writestr("word/styles.xml", STYLES)
            package.writestr("word/theme/theme1.xml", THEME)
            package.writestr("word/settings.xml", f"<w:settings {NS}>{settings}</w:settings>")
        self.turned = word_pages.prepare(self.path)
        with zipfile.ZipFile(self.path) as package:
            self.theme = package.read("word/theme/theme1.xml").decode()
            return ElementTree.fromstring(package.read("word/document.xml"))

    def lines(self, root):
        return [(s.get(W + "line"), s.get(W + "lineRule")) if (s := p.find(f"{W}pPr/{W}spacing")) is not None else None
                for p in root.iter(W + "p")]

    def test_lines_follow_the_grid(self):
        root = self.prepare(paragraph("日本語") + paragraph("大きい", '<w:pStyle w:val="big"/>') + paragraph("広い", '<w:spacing w:line="480"/>')
                            + paragraph("自由", '<w:snapToGrid w:val="0"/>') + paragraph("固定", '<w:spacing w:line="300" w:lineRule="exact"/>'))
        self.assertEqual(self.lines(root), [("360", "atLeast"), ("720", "atLeast"), ("720", "atLeast"), None, ("300", "exact")])

    def test_no_grid_leaves_lines_alone(self):
        self.assertEqual(self.lines(self.prepare(paragraph("日本語"), '<w:docGrid w:linePitch="360"/>')), [None])

    def test_tables_follow_the_grid_only_when_the_document_says_so(self):
        table = f"<w:tbl><w:tr><w:tc>{paragraph('表')}</w:tc></w:tr></w:tbl>"
        self.assertEqual(self.lines(self.prepare(table)), [None])
        self.assertEqual(self.lines(self.prepare(table, settings="<w:compat><w:adjustLineHeightInTable/></w:compat>")), [("360", "atLeast")])

    def test_words_fonts_get_their_stand_ins(self):
        root = self.prepare(paragraph("日", letters='<w:rFonts w:eastAsia="ＭＳ 明朝" w:ascii="Arial"/>'))
        fonts = next(root.iter(W + "rFonts"))
        self.assertEqual((fonts.get(W + "eastAsia"), fonts.get(W + "ascii")), ("PDFumi MS Mincho", "Arial"))
        self.assertNotIn("游明朝", self.theme)

    def test_a_gap_stands_between_japanese_and_digits(self):
        root = self.prepare(paragraph("4月、ABCと") + paragraph("4月", '<w:autoSpaceDN w:val="0"/>'))
        runs = [(r.find(W + "t").text, r.find(f"{W}rPr/{W}spacing") is not None) for r in root.iter(W + "r")]
        self.assertEqual(runs, [("4", True), ("月、AB", False), ("C", True), ("と", False), ("4月", False)])

    def test_a_document_without_japanese_stays_as_it_is(self):
        with zipfile.ZipFile(self.path, "w") as package:
            package.writestr("word/document.xml", f"<w:document {NS}><w:body>{paragraph('Plain 123')}<w:sectPr>{PAGE}</w:sectPr></w:body></w:document>")
            package.writestr("word/theme/theme1.xml", THEME)
            package.writestr("word/fontTable.xml", f'<w:fonts {NS}><w:font w:name="MS Mincho"/></w:fonts>')
        before = self.path.read_bytes()
        self.assertEqual(word_pages.prepare(self.path), [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_vertical_page_lies_down(self):
        root = self.prepare(paragraph("縦書き"), '<w:textDirection w:val="tbRl"/>')
        size, margins = next(root.iter(W + "pgSz")), next(root.iter(W + "pgMar"))
        self.assertEqual((size.get(W + "w"), size.get(W + "h")), ("16838", "11906"))
        self.assertEqual([margins.get(W + side) for side in ("top", "right", "bottom", "left")], ["200", "300", "400", "100"])
        self.assertEqual(next(root.iter(W + "rFonts")).get(W + "eastAsia"), "PDFumi Mincho Vertical")
        self.assertEqual(self.turned, [(841.9, 595.3)])

    def test_only_the_lying_pages_of_the_pdf_are_turned(self):
        page = "\n%d 0 obj\n<<\n/Type /Page\n/MediaBox [ 0 0 %s ]\n>>\nendobj"
        before = ("%PDF-1.7" + page % (3, "595.3 841.9") + page % (4, "841.9 595.3") + "\n5 0 obj\n<<\n/Type /XRef\n/Size 6\n"
                  "/Root 1 0 R\n>>\nstream\n\nendstream\nendobj\nstartxref\n150\n%%EOF\n").encode()
        self.path.write_bytes(before)
        word_pages.finish(self.path, [(841.9, 595.3)])
        after = self.path.read_bytes()
        self.assertTrue(after.startswith(before))
        added = after[len(before):]
        self.assertEqual(re.findall(rb"(\d+) 0 obj", added), [b"4", b"6"])
        self.assertEqual(added.count(b"/Rotate 90"), 1)
        self.assertIn(b"/Prev 150", added)
        self.assertEqual(after[int(re.findall(rb"startxref\n(\d+)", after)[-1]):][:7], b"6 0 obj")

    def test_a_damaged_document_is_left_to_x2t(self):
        word_pages.DEBUG = False
        self.path.write_bytes(b"no zip")
        self.assertEqual(word_pages.prepare(self.path), [])


if __name__ == "__main__":
    unittest.main()
