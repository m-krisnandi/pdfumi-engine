import unittest
from xml.etree import ElementTree

import rtl_tables
from rtl_tables import A, W

NS = f'xmlns:w="{W[1:-1]}" xmlns:a="{A[1:-1]}"'


def names(row, tag=W + "tc"):
    return ["".join(cell.itertext()) for cell in row.iter(tag)]


class RtlTablesTest(unittest.TestCase):
    def word(self, settings, rows, grid="100 200 300"):
        root = ElementTree.fromstring(f"<w:body {NS}><w:tbl><w:tblPr>{settings}</w:tblPr><w:tblGrid>" + "".join(
            f'<w:gridCol w:w="{width}"/>' for width in grid.split()) + f"</w:tblGrid>{rows}</w:tbl></w:body>")
        return root, rtl_tables.turn_word_tables(root)

    def test_first_column_goes_to_the_right(self):
        cell = '<w:tc><w:tcPr><w:tcBorders><w:left w:val="double"/></w:tcBorders></w:tcPr><w:p><w:r><w:t>%s</w:t></w:r></w:p></w:tc>'
        root, changed = self.word("<w:bidiVisual/>", "<w:tr>" + "".join(cell % c for c in "abc") + "</w:tr>")
        self.assertTrue(changed)
        self.assertEqual(names(root), ["c", "b", "a"])
        self.assertEqual([c.get(W + "w") for c in root.iter(W + "gridCol")], ["300", "200", "100"])
        self.assertEqual([b.tag for b in root.iter(W + "tcBorders") for b in b], [W + "right"] * 3)
        self.assertEqual(root.find(f".//{W}tblPr/{W}jc").get(W + "val"), "right")
        self.assertIsNone(root.find(f".//{W}bidiVisual"))

    def test_other_tables_stay(self):
        for settings in ("", '<w:bidiVisual w:val="0"/>'):
            root, changed = self.word(settings, "<w:tr><w:tc>a</w:tc><w:tc>b</w:tc></w:tr>")
            self.assertFalse(changed)
            self.assertEqual(names(root), ["a", "b"])

    def test_short_rows_stay_at_the_right(self):
        root, _ = self.word("<w:bidiVisual/>", '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>a</w:tc></w:tr>'
                            '<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr><w:tc>b</w:tc><w:tc>c</w:tc></w:tr>')
        first, second = root.iter(W + "tr")
        self.assertEqual(first.find(f"{W}trPr/{W}gridBefore").get(W + "val"), "1")
        self.assertIsNone(second.find(f"{W}trPr/{W}gridBefore"))
        self.assertEqual(second.find(f"{W}trPr/{W}gridAfter").get(W + "val"), "1")

    def test_style_for_the_first_column_follows_it(self):
        styles = ElementTree.fromstring(f'<w:styles {NS}><w:style w:type="table" w:styleId="t"><w:name w:val="t"/>'
                                        '<w:tblStylePr w:type="firstCol"/></w:style></w:styles>')
        root = ElementTree.fromstring(f'<w:body {NS}><w:tbl><w:tblPr><w:tblStyle w:val="t"/><w:bidiVisual/>'
                                      '<w:tblLook w:val="0480" w:firstColumn="1" w:lastColumn="0"/></w:tblPr></w:tbl></w:body>')
        self.assertTrue(rtl_tables.turn_word_tables(root, styles))
        look = root.find(f".//{W}tblLook")
        self.assertEqual((look.get(W + "firstColumn"), look.get(W + "lastColumn")), ("0", "1"))
        made = next(s for s in styles if s.get(W + "styleId") == root.find(f".//{W}tblStyle").get(W + "val"))
        self.assertEqual(made.find(W + "tblStylePr").get(W + "type"), "lastCol")
        self.assertEqual(styles[0].find(W + "tblStylePr").get(W + "type"), "firstCol")

    def test_slides_keep_wide_cells_together(self):
        root = ElementTree.fromstring(f'<p {NS}><a:tbl><a:tblPr rtl="1" firstCol="1"/><a:tblGrid><a:gridCol w="1"/><a:gridCol w="2"/>'
                                      '<a:gridCol w="3"/></a:tblGrid><a:tr><a:tc gridSpan="2">a</a:tc><a:tc hMerge="1"/><a:tc>b</a:tc>'
                                      "</a:tr></a:tbl></p>")
        self.assertTrue(rtl_tables.turn_slide_tables(root))
        self.assertEqual(names(root, A + "tc"), ["b", "a", ""])
        self.assertEqual([c.get("w") for c in root.iter(A + "gridCol")], ["3", "2", "1"])
        self.assertEqual(root.find(f".//{A}tblPr").attrib, {"lastCol": "1"})
        self.assertFalse(rtl_tables.turn_slide_tables(root))


if __name__ == "__main__":
    unittest.main()
