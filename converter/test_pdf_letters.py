"""A small PDF as x2t writes it, with a font of which only the tables that matter are there."""
import json
import re
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

import pdf_letters
from pdf_update import Pdf

# Number of the glyph in the font: what it stands for
GLYPHS = {3: " ", 10: "\u05d0", 11: "\u05d1", 12: "\u05d2", 20: "\u0644\u0627", 21: "\u062e", 22: "\u0644",
          30: "\u1000", 31: "\u1031", 32: "\u103c", 33: "\u102c", 34: "\u1036", 35: "\u102f"}
FIRST = {31, 32, 34, 35}


def font_file():
    head = struct.pack(">IIIIHH", 0x10000, 0x10000, 123, 0x5F0F3CF5, 0, 1000) + bytes(34)
    hhea = bytes(34) + struct.pack(">H", 1)
    tables = {b"head": head, b"hhea": hhea, b"hmtx": struct.pack(">Hh", 250, 0)}
    at, index, body = 12 + 16 * len(tables), b"", b""
    for name, content in tables.items():
        index += struct.pack(">4sIII", name, 0, at + len(body), len(content))
        body += content
    return struct.pack(">IHHHH", 0x10000, len(tables), 0, 0, 0) + index + body


def stream(content):
    packed = zlib.compress(content)
    return b"<<\n/Filter [ /FlateDecode ]\n/Length %d\n>>\nstream\r\n" % len(packed) + packed + b"\nendstream"


class PdfLettersTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "out.pdf"
        self.addCleanup(setattr, pdf_letters, "TABLES", pdf_letters.TABLES)
        self.addCleanup(setattr, pdf_letters, "DEBUG", False)
        self.addCleanup(pdf_letters.table_for.cache_clear)
        pdf_letters.table_for.cache_clear()
        pdf_letters.TABLES, pdf_letters.DEBUG = Path(folder.name), True
        (Path(folder.name) / f"{pdf_letters.font_key(font_file())}.json").write_text(
            json.dumps({"space": 3, "letters": {glyph: [text] for glyph, text in GLYPHS.items()}}))

    def pdf(self, glyphs, wrong, content):
        """Code n shows glyphs[n - 1], and the PDF says that it means wrong[n - 1]."""
        widths = [600] + [0 if glyph in FIRST else 500 for glyph in glyphs]
        rows = b"".join(b"<%04X> <%s>\n" % (n, text.encode("utf-16-be").hex().encode()) for n, text in enumerate(wrong, 1))
        objects = [b"<<\n/Type /Catalog\n>>", b"<<\n/Contents [ 3 0 R ]\n/Resources <<\n/Font <<\n/F1 4 0 R\n>>\n>>\n/Type /Page\n>>",
                   stream(content), b"<<\n/DescendantFonts [ 5 0 R ]\n/ToUnicode 6 0 R\n/Type /Font\n>>",
                   b"<<\n/CIDToGIDMap 8 0 R\n/FontDescriptor 7 0 R\n/W [ 0 [ %s ] ]\n>>" % " ".join(map(str, widths)).encode(),
                   stream(b"1 beginbfchar\n" + rows + b"endbfchar"), b"<<\n/FontFile2 9 0 R\n>>",
                   stream(b"".join(glyph.to_bytes(2, "big") for glyph in [0, *glyphs])), stream(font_file()), b"<<\n/Title (t)\n>>"]
        data, places = b"%PDF-2.0\n", [0]
        for number, text in enumerate(objects, 1):
            places.append(len(data))
            data += b"%d 0 obj\n" % number + text + b"\nendobj\n"
        table = zlib.compress(b"\0" * 6 + b"".join(b"\1" + place.to_bytes(3, "big") + b"\0\0" for place in places[1:]))
        start = len(data)
        data += (b"11 0 obj\n<<\n/Filter /FlateDecode\n/Index [ 0 11 ]\n/Info 10 0 R\n/Length %d\n/Root 1 0 R\n/Size 11\n/Type /XRef\n"
                 b"/W [ 1 3 2 ]\n>>\nstream\r\n") % len(table) + table + b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % start
        self.path.write_bytes(data)
        return pdf_letters.correct(self.path)

    def meanings(self):
        rows = re.findall(rb"<(....)> <(.+?)>", Pdf(self.path).stream(6).partition(b"beginbfchar")[2])
        return {int(code, 16): bytes.fromhex(text.decode()).decode("utf-16-be") for code, text in rows}

    def content(self):
        return Pdf(self.path).stream(3)

    def test_letters_in_the_wrong_order(self):
        self.assertTrue(self.pdf([12, 11, 10], "\u05d0\u05d1\u05d2", b"BT\n/F1 12 Tf\n9 9 Td\n<000100020003> Tj\nET"))
        self.assertEqual(self.meanings(), {0: "\0", 1: "\u05d2", 2: "\u05d1", 3: "\u05d0"})
        self.assertIn(b"<000100020003> Tj", self.content())
        self.assertIn(b"/PDFumiLetters (1)", Pdf(self.path).object(10))

    def test_other_languages_stay_as_they_are(self):
        self.assertFalse(self.pdf([10, 11], "ab", b"BT\n/F1 12 Tf\n[<0001>-278<0002>]TJ\nET"))
        self.assertFalse(self.path.read_bytes().count(b"startxref") > 1)

    def test_unknown_font_stays(self):
        (pdf_letters.TABLES / f"{pdf_letters.font_key(font_file())}.json").unlink()
        self.assertFalse(self.pdf([12, 11], "\u05d0\u05d1", b"BT\n/F1 12 Tf\n<00010002> Tj\nET"))

    def test_gaps_become_spaces_of_the_same_width(self):
        self.pdf([10, 11], "\u05d0\u05d1", b"BT\n/F1 10 Tf\n1 2 Td\n[<0001>-278<0002>]TJ\n15 0 Td\n<0001> Tj\nET")
        self.assertEqual(self.meanings()[3], " ")
        self.assertIn(b"/W [ 0 [ 600 500 500 250 ] ]", Pdf(self.path).object(5))
        # The second gap is 15 points less 1278 thousandths of 10 points
        self.assertIn(b"[<0001><0003>-28.000<0002><0003>] TJ\n15 0 Td\n<0001> Tj", self.content())

    def test_lam_alef_has_its_text_beside_it(self):
        self.pdf([20, 21], "\u062e\u0627", b"BT\n/F1 12 Tf\n<00010002> Tj\nET")
        self.assertIn(b"/Span <</ActualText <FEFF06440627>>> BDC\n[<0001>] TJ\nEMC\n[<0002>] TJ", self.content())

    def test_burmese_signs_in_the_order_of_typing(self):
        self.pdf([31, 32, 30, 33], "\u1000\u103c\u1031\u102c", b"BT\n/F1 12 Tf\n<0001000200030004> Tj\nET")
        self.assertIn(b"/Span <</ActualText <FEFF1000103C1031>>> BDC\n[<0001><0002><0003>] TJ\nEMC\n[<0004>] TJ", self.content())
        for glyphs, typed in (
            (["\u1031", "\u1000"], "\u1000\u1031"),
            (["\u1031", "\u1000", "\u1039\u1000"], "\u1000\u1039\u1000\u1031"),
            (["\u103c", "\u1000", "\u103d\u103e", "\u102f"], "\u1000\u103c\u103d\u103e\u102f"),
            (["\u1031", "\u1000", "\u103b\u103d", "\u1038"], "\u1000\u103b\u103d\u1031\u1038"),
            (["\u1002", "\u1004\u103a\u1039", "\u102b"], "\u1004\u103a\u1039\u1002\u102b"),
            (["\u1000", "\u1036", "\u102f", "\u1038"], "\u1000\u102f\u1036\u1038"),
        ):
            self.assertEqual(pdf_letters.typed_order(glyphs), typed)

    def test_unexpected_pdf_stays(self):
        pdf_letters.DEBUG = False
        self.path.write_bytes(b"%PDF")
        self.assertFalse(pdf_letters.correct(self.path))
        self.assertEqual(self.path.read_bytes(), b"%PDF")


if __name__ == "__main__":
    unittest.main()
