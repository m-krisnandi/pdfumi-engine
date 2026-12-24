"""
Unit tests for the Smallpdf-grade native engine scripts:
- compress_pdf.py
- pdf_to_docx.py
- pdf_to_xlsx.py
- image_ops.py
- pdf_to_images.py
- ocr_pdf.py
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
import unittest.mock
from decimal import Decimal

# Ensure current engine directory is on sys.path
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

import fitz  # PyMuPDF
import pymupdf
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
import docx
from docx.oxml.ns import qn
import openpyxl
import zipfile

import compress_pdf
import fit_pdf
import fixed_page
import glyph_text
import formulas
import pdf_to_docx
import pdf_to_xlsx
import image_ops
import pdf_to_images
import ocr_pdf
import rtl_page
import scan_content
import writing_order
import marks
import zawgyi
from user_error import UserError

class TestNativeEngine(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_sample_pdf(self, path, text="Sample text for testing"):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text(fitz.Point(72, 72), text, fontsize=12)
        doc.save(path)
        doc.close()

    def test_compress_pdf_basic_and_strong(self):
        src_pdf = os.path.join(self.temp_dir.name, "source.pdf")
        self._create_sample_pdf(src_pdf, "High quality vector & text stream for compression testing")

        out_basic = os.path.join(self.temp_dir.name, "compressed_basic.pdf")
        compress_pdf.compress_pdf(src_pdf, out_basic, level="basic")
        self.assertTrue(os.path.exists(out_basic))
        self.assertGreater(os.path.getsize(out_basic), 0)

        out_strong = os.path.join(self.temp_dir.name, "compressed_strong.pdf")
        compress_pdf.compress_pdf(src_pdf, out_strong, level="strong")
        self.assertTrue(os.path.exists(out_strong))
        self.assertGreater(os.path.getsize(out_strong), 0)

    def test_compress_pdf_shrinks_an_ordinary_office_scan(self):
        src_pdf = os.path.join(self.temp_dir.name, "office.pdf")
        page_image = Image.new("L", (1654, 2339), 250)  # A4 at 200 dpi, as most scanners save it
        draw = ImageDraw.Draw(page_image)
        for row in range(55):
            draw.text((140, 100 + row * 40), f"Line {row}: the quick brown fox jumps over the lazy dog", fill=20, font_size=28)
        picture = io.BytesIO()
        page_image.save(picture, "JPEG", quality=92)
        with fitz.open() as doc:
            page = doc.new_page(width=595, height=842)
            page.insert_image(page.rect, stream=picture.getvalue())
            doc.save(src_pdf)
        sizes = []
        for level in ("basic", "strong"):
            out_pdf = os.path.join(self.temp_dir.name, f"office_{level}.pdf")
            compress_pdf.compress_pdf(src_pdf, out_pdf, level=level)
            sizes.append(os.path.getsize(out_pdf))
        self.assertLess(sizes[0], os.path.getsize(src_pdf) * 0.8)
        self.assertLess(sizes[1], sizes[0])

    def test_compress_both_ways_gives_two_whole_files(self):
        src_pdf = os.path.join(self.temp_dir.name, "photo.pdf")
        with fitz.open() as doc:
            picture = io.BytesIO()
            Image.effect_noise((1800, 1800), 60).convert("RGB").save(picture, "JPEG", quality=95)
            doc.new_page().insert_image((50, 50, 550, 550), stream=picture.getvalue())
            doc.save(src_pdf)
        out = os.path.join(self.temp_dir.name, "both.bin")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            compress_pdf.compress_both_ways(src_pdf, out)
        start = int(said.getvalue().split("basic=")[1])
        with open(out, "rb") as file:
            data = file.read()
        self.assertLess(len(data) - start, start)
        for part in (data[:start], data[start:]):
            with fitz.open("pdf", part) as doc:
                self.assertEqual(1, len(doc))

    def test_compress_to_target_goes_only_as_far_as_needed(self):
        src_pdf = os.path.join(self.temp_dir.name, "scan.pdf")
        page_image = Image.new("RGB", (2480, 3508), "white")
        draw = ImageDraw.Draw(page_image)
        for row in range(60):
            draw.text((200, 150 + row * 54), f"Line {row}: the quick brown fox jumps over the lazy dog", fill="black", font_size=40)
        page_image.paste(Image.effect_noise((900, 700), 60).convert("RGB"), (1400, 2600))
        picture = io.BytesIO()
        page_image.save(picture, "JPEG", quality=95)
        with fitz.open() as doc:
            for _ in range(2):
                page = doc.new_page(width=595, height=842)
                page.insert_image(page.rect, stream=picture.getvalue() + bytes([len(doc)]))
            doc.save(src_pdf)

        sizes = []
        for target_kb in (100000, 250, 1):
            out_pdf = os.path.join(self.temp_dir.name, f"target_{target_kb}.pdf")
            compress_pdf.compress_to_target(src_pdf, out_pdf, target_kb)
            sizes.append(os.path.getsize(out_pdf))
            with fitz.open(out_pdf) as doc:
                self.assertEqual(2, len(doc))
        self.assertLessEqual(sizes[1], 250_000)
        self.assertGreater(sizes[0], sizes[1])
        self.assertGreater(sizes[2], 1024, "an impossible target gives the smallest file, not an error")

    def _fit(self, doc, target_kb):
        src_pdf, out = (os.path.join(self.temp_dir.name, name) for name in ("in.pdf", "out.bin"))
        doc.save(src_pdf)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            compress_pdf.compress_to_target(src_pdf, out, target_kb, with_sharper=True)
        notice = dict(part.split("=") for part in said.getvalue().split()[1:])
        with open(out, "rb") as file:
            data = file.read()
        start, end = int(notice["sharper"]), len(data) - int(notice["sharpest"])
        self.sharpest = data[end:]
        return notice, data[start:end], data[:start]

    def test_slides_full_of_photos_fit_and_keep_their_text(self):
        for with_field in (False, True):
            with self.subTest(with_field=with_field), fitz.open() as doc:
                for number in range(8):
                    page = doc.new_page(width=960, height=540)
                    small = Image.effect_noise((60, 34), 90).convert("RGB")
                    photo, alpha = io.BytesIO(), io.BytesIO()
                    small.resize((1920, 1080), Image.BICUBIC).save(photo, "JPEG", quality=95)
                    page.insert_image(page.rect, stream=photo.getvalue())
                    cut = Image.effect_noise((30, 30), 90).convert("RGB").resize((500, 500), Image.BICUBIC)
                    cut.putalpha(Image.radial_gradient("L").resize((500, 500)))
                    cut.save(alpha, "PNG")
                    page.insert_image(fitz.Rect(600, 100, 850, 350), stream=alpha.getvalue())
                    page.insert_text((60, 100), f"Slide {number} heading", fontsize=30)
                if with_field:
                    field = fitz.Widget()
                    field.field_name, field.field_type, field.rect = "name", fitz.PDF_WIDGET_TYPE_TEXT, fitz.Rect(60, 200, 300, 230)
                    doc[0].add_widget(field)
                notice, small_file, sharper = self._fit(doc, 100)
                self.assertEqual("softer", notice["fit"])
                self.assertLessEqual(len(small_file), 100_000)
                self.assertGreater(len(sharper), len(small_file))
                for data in (small_file, sharper):
                    with fitz.open("pdf", data) as result:
                        self.assertEqual([f"Slide {n} heading" for n in range(8)], [p.get_text().strip() for p in result])
                        self.assertEqual(with_field, bool(result.is_form_pdf))
                        self.assertTrue(any(image[1] for image in result[0].get_images()), "the soft edge is kept")

    def test_a_long_scan_becomes_black_and_white_before_it_becomes_unreadable(self):
        with fitz.open() as doc:
            for number in range(5):
                paper = Image.new("RGB", (1654, 2339), (250, 248, 240))
                draw = ImageDraw.Draw(paper)
                for row in range(40):
                    draw.text((150, 150 + row * 50), f"{number} {row}: the quick brown fox jumps over the lazy dog", fill=(20, 20, 60), font_size=30)
                grain = Image.effect_noise(paper.size, 12).convert("RGB")
                picture = io.BytesIO()
                Image.blend(paper, grain, 0.1).save(picture, "JPEG", quality=95)
                page = doc.new_page()
                page.insert_image(page.rect, stream=picture.getvalue())
            notice, small_file, sharper = self._fit(doc, 150)
        self.assertEqual("mono", notice["fit"])
        self.assertLessEqual(len(small_file), 150_000)
        self.assertGreater(len(sharper), len(small_file))
        with fitz.open("pdf", small_file) as result:
            self.assertEqual(5, len({page.get_images()[0][0] for page in result}), "every page has a picture of its own")
            for page in result:
                self.assertEqual([round(v) for v in page.rect], [round(v) for v in page.get_image_info()[0]["bbox"]])
            shade = result[0].get_pixmap(colorspace=fitz.csGRAY).samples
            self.assertGreater(sum(shade) / len(shade), 200, "ink stays dark on white paper")

    def test_only_paper_becomes_black_and_white(self):
        for colour, is_paper in (((250, 248, 240), True), ((225, 205, 175), False), ((120, 170, 240), False)):
            with self.subTest(colour=colour), fitz.open() as doc:
                page = doc.new_page()
                page.draw_rect(page.rect, fill=[part / 255 for part in colour], color=None)
                page.draw_circle((450, 700), 50, color=(0.6, 0.1, 0.2), width=4)
                self.assertEqual(is_paper, bool(compress_pdf.fit_pdf.is_paper(page)))
                page.draw_rect((60, 60, 260, 300), fill=(0.3, 0.3, 0.3), color=None)
                self.assertFalse(compress_pdf.fit_pdf.is_paper(page), "a dark picture is lost in black and white")

    def test_drawings_that_are_too_big_become_pictures(self):
        with fitz.open() as doc:
            page = doc.new_page()
            shape = page.new_shape()
            for n in range(40000):
                shape.draw_line((50 + n * 7919 % 500, 100 + n * 104729 % 600), (50 + n * 1299709 % 500, 100 + n * 15485863 % 600))
            shape.finish(width=0.1)
            shape.commit()
            notice, small_file, sharper = self._fit(doc, 60)
        self.assertLessEqual(len(small_file), 60_000)
        self.assertNotEqual("over", notice["fit"])
        self.assertGreater(len(sharper), 150_000, "the drawing itself can still be had")

    @staticmethod
    def _dots(page, count, box, colour):
        """One shape of many round dots, the way design programs export a pattern."""
        path = []
        for n in range(count):
            x, y, r = box.x0 + n * 7919 % 9973 / 9973 * box.width, box.y0 + n * 104729 % 9967 / 9967 * box.height, 0.8 + n % 5 / 10
            path.append(f"{x + r:.4f} {y:.4f} m {x + r:.4f} {y + r * .55:.4f} {x + r * .55:.4f} {y + r:.4f} {x:.4f} {y + r:.4f} c "
                        f"{x - r:.4f} {y + r:.4f} {x - r:.4f} {y - r:.4f} {x:.4f} {y - r:.4f} c h")
        return f"q {colour} rg {' '.join(path)} f Q"

    def _design_deck(self):
        """Wide slides with real text, photos, and on some of them a dense pattern between a box and the text."""
        doc = fitz.open()
        for number in range(6):
            page = doc.new_page(width=1440, height=810)
            photo = io.BytesIO()
            Image.effect_noise((90, 60), 90).convert("RGB").resize((1800, 1200), Image.BICUBIC).save(photo, "JPEG", quality=95)
            page.insert_image(fitz.Rect(900, 200, 1400, 533), stream=photo.getvalue())
            if number % 2 == 0:
                xref = doc.get_new_xref()
                doc.update_object(xref, "<<>>")
                doc.update_stream(xref, ("q 0.9 0.9 1 rg 40 40 600 300 re f Q " + self._dots(page, 6000, fitz.Rect(20, 20, 700, 500), "0.1 0.3 0.2")
                                         + " q 1 0 0 rg 60 60 200 80 re f Q").encode())
                doc.xref_set_key(page.xref, "Contents", f"[{' '.join(f'{x} 0 R' for x in page.get_contents())} {xref} 0 R]")
            page.insert_text((80, 740), f"Slide {number}: 1,250 units (12.5%)", fontsize=22)
        return doc

    def test_a_dense_pattern_becomes_a_picture_and_the_text_stays(self):
        with self._design_deck() as doc:
            words = [page.get_text().split() for page in doc]
            whole = doc[0].get_pixmap(dpi=36)
            notice, small_file, sharper = self._fit(doc, 100)
        self.assertEqual("softer", notice["fit"])
        self.assertLessEqual(len(small_file), 100_000)
        for data in (small_file, sharper, self.sharpest):
            with fitz.open("pdf", data) as result:
                self.assertEqual(words, [page.get_text().split() for page in result])
        with fitz.open("pdf", sharper) as result:
            drawn = result[0].get_pixmap(dpi=36)
            self.assertLess(sum(abs(a - b) for a, b in zip(whole.samples, drawn.samples)) / len(whole.samples), 5)
            x, y = 160 // 2, drawn.height - 100 // 2
            self.assertEqual((255, 0, 0), drawn.pixel(x, y), "what lies over the pattern stays over it")

    def test_only_the_heavy_shape_is_drawn_as_a_picture(self):
        with self._design_deck() as doc:
            before = doc[0].read_contents()
            self.assertEqual([0, 2, 4], fit_pdf.drawings.flatten(doc, lambda page: 100))
            after = doc[0].read_contents()
            self.assertLess(len(after), len(before) / 50)
            for box in (b"40 40 600 300 re", b"60 60 200 80 re"):
                self.assertIn(box, after)
            self.assertEqual(1, len({name for page in (doc[0], doc[2], doc[4]) for name in fit_pdf.drawings.re.findall(rb"PDFumiDrawing\d+", page.read_contents())}),
                             "the same pattern is stored once")

    def test_page_parts_are_read_with_strings_and_pictures_inside(self):
        data = b"q 1 0 0 1 5 5 cm (a \\) f (b) Q) Tj BI /W 1 ID \x00Q f\nEI Q /P <</MCID 0>> BDC 0 0 5 5 re W n 1 1 2 2 re f EMC"
        names = [name for name, _, _ in fit_pdf.drawings.operators(data)]
        self.assertEqual([b"q", b"cm", b"Tj", b"BI", b"Q", b"BDC", b"re", b"W", b"n", b"re", b"f", b"EMC"], names)
        with self.assertRaises(ValueError):
            list(fit_pdf.drawings.operators(b"(never closed"))

    def test_equal_letter_shapes_are_stored_once(self):
        with fitz.open() as doc:
            for text in ("Budget for paint and brushes", "Brushes and paint in the budget", "Another budget, another brush"):
                with fitz.open() as part:
                    page = part.new_page()
                    page.insert_font(fontname="F0", fontfile="/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf")
                    page.insert_text((60, 80), text, fontname="F0", fontsize=14)
                    part.subset_fonts()
                    doc.insert_pdf(part)
            source = doc.tobytes(garbage=3, deflate=True)
        result = fit_pdf.shared_fonts.share(source)
        self.assertLess(len(result), len(source))
        with fitz.open("pdf", source) as before, fitz.open("pdf", result) as after:
            for old, new in zip(before, after):
                self.assertEqual(old.get_text(), new.get_text())
                self.assertEqual(old.get_pixmap(dpi=150).samples, new.get_pixmap(dpi=150).samples)

    def test_the_limit_is_safe_for_both_ways_of_counting(self):
        self.assertEqual([200_000, 1_000_000, 5_000_000], [compress_pdf.fit_pdf.limit_of(kb) for kb in (200, 1024, 5120)])

    def test_compress_pdf_keeps_page_orientation(self):
        for upright in (True, False):
            src_pdf = os.path.join(self.temp_dir.name, "rotated.pdf")
            self._create_rotated_pdf(src_pdf, upright)
            # Without something to compress, the original file is returned as is
            with fitz.open(src_pdf) as doc:
                noise = Image.effect_noise((600, 600), 80).convert("RGB")
                pixmap = fitz.Pixmap(fitz.csRGB, 600, 600, noise.tobytes(), False)
                doc[0].insert_image(fitz.Rect(50, 300, 250, 500), pixmap=pixmap)
                doc.saveIncr()
            for level in ("basic", "strong"):
                with self.subTest(upright=upright, level=level):
                    out_pdf = os.path.join(self.temp_dir.name, f"rotated_{level}.pdf")
                    compress_pdf.compress_pdf(src_pdf, out_pdf, level=level)
                    self.assertLess(os.path.getsize(out_pdf), os.path.getsize(src_pdf))
                    with fitz.open(src_pdf) as before, fitz.open(out_pdf) as after:
                        for a, b in zip(before, after):
                            self.assertEqual([round(v) for v in a.rect], [round(v) for v in b.rect])
                            found_a = a.search_for("Heading")[0] * a.rotation_matrix
                            found_b = b.search_for("Heading")[0] * b.rotation_matrix
                            self.assertLess(abs(found_a.x0 - found_b.x0) + abs(found_a.y0 - found_b.y0), 6)

    def test_compress_pdf_keeps_form_fields(self):
        src_pdf = os.path.join(self.temp_dir.name, "form.pdf")
        with fitz.open() as doc:
            page = doc.new_page()
            noise = Image.effect_noise((1500, 1500), 80).convert("RGB")
            page.insert_image((50, 300, 250, 500), pixmap=fitz.Pixmap(fitz.csRGB, 1500, 1500, noise.tobytes(), False))
            widget = fitz.Widget()
            widget.field_name, widget.field_value = "nama", "Siti"
            widget.field_type, widget.rect = fitz.PDF_WIDGET_TYPE_TEXT, fitz.Rect(50, 50, 250, 80)
            page.add_widget(widget)
            doc.save(src_pdf)
        for level in ("basic", "strong"):
            out_pdf = os.path.join(self.temp_dir.name, "form_small.pdf")
            compress_pdf.compress_pdf(src_pdf, out_pdf, level=level)
            self.assertLess(os.path.getsize(out_pdf), os.path.getsize(src_pdf) / 2)
            with fitz.open(out_pdf) as doc:
                self.assertEqual([(w.field_name, w.field_value) for w in doc[0].widgets()], [("nama", "Siti")])

    def test_pdf_to_docx_layout_reconstruction(self):
        src_pdf = os.path.join(self.temp_dir.name, "layout.pdf")
        self._create_sample_pdf(src_pdf, "Reconstructed paragraph in DOCX")

        out_docx = os.path.join(self.temp_dir.name, "output.docx")
        pdf_to_docx.convert_pdf_to_docx(src_pdf, out_docx)
        self.assertTrue(os.path.exists(out_docx))

        doc = docx.Document(out_docx)
        all_text = " ".join([p.text for p in doc.paragraphs] + [c.text for t in doc.tables for r in t.rows for c in r.cells])
        self.assertIn("Reconstructed paragraph", all_text)

    def _create_rotated_pdf(self, path, upright):
        """One page per rotation, with text that is shown upright or turned along with the page."""
        doc = fitz.open()
        for rotation in (0, 90, 180, 270):
            page = doc.new_page(width=400, height=600)
            page.set_rotation(rotation)
            if upright:
                page.insert_text(fitz.Point(50, 60) * page.derotation_matrix, f"Heading {rotation}", rotate=rotation)
                page.draw_rect(fitz.Rect(50, 100, 200, 140) * page.derotation_matrix, fill=(1, 0.8, 0.2))
            else:
                page.insert_text(fitz.Point(50, 60), f"Heading {rotation}")
                page.draw_rect(fitz.Rect(50, 100, 200, 140), fill=(1, 0.8, 0.2))
        doc.save(path)
        doc.close()

    def test_pdf_to_docx_keeps_content_of_rotated_pages(self):
        for upright in (True, False):
            with self.subTest(upright=upright):
                src_pdf = os.path.join(self.temp_dir.name, "rotated.pdf")
                self._create_rotated_pdf(src_pdf, upright)
                out_docx = os.path.join(self.temp_dir.name, "rotated.docx")
                pdf_to_docx.convert_pdf_to_docx(src_pdf, out_docx)

                doc = docx.Document(out_docx)
                text = " ".join(t.text or "" for t in doc.element.body.iter(docx.oxml.ns.qn("w:t")))
                for rotation in (0, 90, 180, 270):
                    self.assertIn(f"Heading {rotation}", text)
                fills = [s.get(docx.oxml.ns.qn("w:fill")) for s in doc.element.body.iter(docx.oxml.ns.qn("w:shd"))]
                self.assertEqual(len(fills), 2, fills)
                # The pages that lie down are laid out like slides, with the box in the picture of the page
                pictures = {rel.target_part.partname: rel.target_part.blob for rel in doc.part.rels.values() if "image" in rel.reltype}
                yellow = [
                    (np.abs(np.asarray(Image.open(io.BytesIO(blob)).convert("RGB"), int) - (255, 204, 51)).max(axis=2) < 12).mean()
                    for blob in pictures.values()
                ]
                self.assertTrue(yellow and all(share > 0.02 for share in yellow), yellow)

    def test_pdf_to_docx_keeps_spaces_taken_from_another_font(self):
        space = {"c": " "}
        look = {"size": 12, "flags": 0, "color": 0, "alpha": 255, "char_flags": 16, "bbox": (0, 0, 9, 9)}
        line = {"spans": [
            {**look, "font": "NotoSansMyanmar", "chars": [{"c": c} for c in "အရ\u1031\u102c\u102c"]},
            {**look, "font": "Helvetica", "chars": [space]},
            {**look, "font": "NotoSansMyanmar", "chars": [{"c": "ခ"}]},
        ]}
        pdf_to_docx.join_words(line)
        self.assertEqual("အရ\u1031\u102c ခ", "".join(c["c"] for span in line["spans"] for c in span["chars"]))
        self.assertTrue(all("".join(c["c"] for c in span["chars"]).strip() for span in line["spans"]))

    def test_pdf_to_docx_keeps_spaces_that_only_exist_as_gaps(self):
        doc = fitz.open()
        page = doc.new_page()
        font = fitz.Font("helv")
        writer = fitz.TextWriter(page.rect)
        x = 72
        for word in "Laporan ini merangkum kegiatan selama satu tahun".split():
            _, end = writer.append((x, 100), word, font=font, fontsize=11)
            x = end.x + 5
        writer.write_text(page)
        text = self.convert_to_docx(doc)[0]
        self.assertIn("Laporan ini merangkum kegiatan selama satu tahun", text)

    def test_pdf_to_docx_keeps_pictures_drawn_as_patterns(self):
        picture = Image.new("RGB", (60, 40), (200, 30, 30))
        data = io.BytesIO()
        picture.save(data, "PNG")
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 60), "Laporan dengan foto")
        page.insert_image(fitz.Rect(72, 100, 192, 180), stream=data.getvalue())
        xref = page.get_images()[0][0]
        pattern = doc.get_new_xref()
        doc.update_object(pattern, "<</Type/Pattern/PatternType 1/PaintType 1/TilingType 1/BBox[0 0 120 80]"
                          f"/XStep 120/YStep 80/Matrix[1 0 0 1 72 662]/Resources<</XObject<</I {xref} 0 R>>>>>>")
        doc.update_stream(pattern, b"q 120 0 0 80 0 0 cm /I Do Q")
        page.clean_contents()
        doc.xref_set_key(page.xref, "Resources/XObject", "null")
        doc.xref_set_key(page.xref, "Resources/Pattern", f"<</P1 {pattern} 0 R>>")
        doc.update_stream(page.get_contents()[0], b"/Pattern cs /P1 scn 72 662 120 80 re f")
        page = doc.reload_page(page)
        page.insert_text((72, 60), "Laporan dengan foto")
        self.assertEqual(page.get_images(), [])
        self.assertEqual(self.convert_to_docx(doc)[1], 1)

    def test_pdf_to_docx_keeps_light_text_readable(self):
        pdf = fitz.open()
        page = pdf.new_page()
        page.draw_rect(fitz.Rect(40, 40, 200, 500), color=None, fill=(0, 0.2, 0.4))
        page.insert_text((55, 200), "Kontak", color=(1, 1, 1))
        page.insert_text((300, 200), "Pengalaman")
        fills = pdf_to_docx.light_texts(pdf)
        self.assertEqual(fills, {"Kontak": "003366"})

        document = docx.Document()
        for text, color in (("Kontak", (255, 255, 255)), ("Pengalaman", (0, 0, 0))):
            document.add_paragraph().add_run(text).font.color.rgb = docx.shared.RGBColor(*color)
        pdf_to_docx.shade_light_texts(document, fills)
        shades = [[s.get(docx.oxml.ns.qn("w:fill")) for s in p._p.iter(docx.oxml.ns.qn("w:shd"))] for p in document.paragraphs]
        self.assertEqual(shades, [["003366"], []])

    def test_pdf_to_docx_table_rows_can_grow(self):
        doc = fitz.open()
        page = doc.new_page()
        for i in range(5):
            page.draw_line((72, 100 + 30 * i), (400, 100 + 30 * i))
            page.draw_line((72 + 82 * i, 100), (72 + 82 * i, 220))
            for j in range(4):
                if i < 4:
                    page.insert_text((76 + 82 * j, 118 + 30 * i), f"Isi {i}{j}")
        path = os.path.join(self.temp_dir.name, "tabel.docx")
        self.convert_to_docx(doc, path)
        rules = [h.get(docx.oxml.ns.qn("w:hRule")) for h in docx.Document(path).element.body.iter(docx.oxml.ns.qn("w:trHeight"))]
        self.assertTrue(rules)
        self.assertNotIn("exact", rules)

    def test_pdf_to_docx_never_leaves_a_page_out(self):
        import long_docx
        doc = fitz.open()
        for number in range(1, 4):
            doc.new_page().insert_text((72, 72), f"Halaman {number}")
        original = long_docx.write_page

        def broken(converter, number, document, settings):
            if number == 1:
                document.add_paragraph("setengah jadi")
                raise ValueError("tidak bisa dibaca")
            original(converter, number, document, settings)

        with unittest.mock.patch.object(long_docx, "write_page", broken):
            text, pictures = self.convert_to_docx(doc)
        self.assertIn("Halaman 1", text)
        self.assertNotIn("setengah jadi", text)
        self.assertIn("Halaman 3", text)
        self.assertEqual(1, pictures)

    def test_compress_long_pdf_keeps_every_page(self):
        doc = fitz.open()
        for number in range(1, 1102):
            doc.new_page(width=100 + number)
        source, target = os.path.join(self.temp_dir.name, "long.pdf"), os.path.join(self.temp_dir.name, "small.pdf")
        doc.save(source)
        compress_pdf.compress_pdf(source, target)
        with fitz.open(target) as result:
            self.assertEqual([100 + n for n in range(1, 1102)], [round(p.rect.width) for p in result])

    def convert_to_docx(self, doc, path=None):
        source = os.path.join(self.temp_dir.name, "sumber.pdf")
        path = path or os.path.join(self.temp_dir.name, "hasil.docx")
        doc.save(source)
        doc.close()
        pdf_to_docx.convert_pdf_to_docx(source, path)
        text = "\n".join(p.text for p in docx.Document(path).paragraphs)
        with zipfile.ZipFile(path) as archive:
            return text, sum(name.startswith("word/media/") for name in archive.namelist())

    def convert_to_document(self, doc):
        path = os.path.join(self.temp_dir.name, "hasil.docx")
        self.convert_to_docx(doc, path)
        return docx.Document(path)

    @staticmethod
    def boxes(document):
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        return [
            ["".join(text.text or "" for text in line.iter(w + "t")) for line in box.iter(w + "p")]
            for box in document.element.body.iter(w + "txbxContent")
        ]

    def test_pdf_to_docx_slides_keep_their_place(self):
        doc = fitz.open()
        for number in range(3):
            page = doc.new_page(width=960, height=540)
            page.draw_circle((700, 270), 120, color=None, fill=(0.2, 0.4, 0.8))
            page.insert_text((60, 80), f"Slide {number + 1}", fontsize=36)
            page.insert_text((60, 160), "Open two shops", fontsize=20)
            page.insert_text((60, 186), "Train the staff of both", fontsize=20)
            page.insert_text((400, 500), "Sideways", fontsize=14, rotate=90)
        document = self.convert_to_document(doc)
        self.assertEqual([(round(s.page_width.pt), round(s.page_height.pt)) for s in document.sections], [(960, 540)] * 3)
        self.assertEqual(self.boxes(document)[:3], [["Slide 1"], ["Open two shops", "Train the staff of both"], ["Sideways"]])
        pictures = [rel for rel in document.part.rels.values() if "image" in rel.reltype]
        self.assertTrue(pictures)
        # The picture of the page has the shape, and not the text a second time
        picture = np.asarray(Image.open(io.BytesIO(pictures[0].target_part.blob)).convert("L"))
        self.assertLess(picture[picture.shape[0] // 2, picture.shape[1] * 700 // 960], 150)
        self.assertGreater(picture[:, :picture.shape[1] // 2].min(), 240)

    def test_pdf_to_docx_leaves_out_text_under_a_photo(self):
        doc = fitz.open()
        page = doc.new_page(width=960, height=540)
        page.insert_text((200, 200), "Hidden words", fontsize=20)
        page.draw_rect((150, 150, 500, 300), color=None, fill=(0.8, 0.3, 0.1))
        page.insert_text((60, 60), "Seen", fontsize=20)
        self.assertEqual(self.boxes(self.convert_to_document(doc)), [["Seen"]])

    def test_pdf_to_docx_cv_with_a_coloured_side(self):
        doc = fitz.open()
        page = doc.new_page()
        page.draw_rect((0, 0, 190, 842), color=None, fill=(0.1, 0.2, 0.4))
        for row in range(5):
            page.insert_text((20, 100 + row * 150), f"Side {row}", fontsize=12, color=(1, 1, 1))
            page.insert_text((220, 90 + row * 150), f"Main {row}", fontsize=12)
        texts = [line for box in self.boxes(self.convert_to_document(doc)) for line in box]
        self.assertEqual(texts, [f"Side {row}" for row in range(5)] + [f"Main {row}" for row in range(5)])

    def test_pdf_to_docx_two_columns_share_a_section(self):
        doc = fitz.open()
        page = doc.new_page()
        words = "The new shop opened early and people came from every part of town. " * 12
        page.insert_textbox((50, 60, 280, 700), words, fontsize=11)
        page.insert_textbox((315, 60, 545, 700), words, fontsize=11)
        document = self.convert_to_document(doc)
        self.assertEqual(self.boxes(document), [])
        xml = document.element.xml
        self.assertNotIn('w:val="nextColumn"', xml)
        self.assertIn('w:type="column"', xml)

    def test_pdf_to_docx_font_names(self):
        self.assertEqual(fixed_page.family("AAAAAB+MeiryoUI-Bold"), "Meiryo UI")
        self.assertEqual(fixed_page.family("AAAAAB+MS-PGothic"), "MS PGothic")
        self.assertEqual(fixed_page.family("MS-Mincho"), "MS Mincho")
        self.assertEqual(pdf_to_docx.Fonts._normalized_font_name("AAAAAC+MS-PGothic"), "MSPGothic")
        self.assertEqual(pdf_to_docx.Fonts._normalized_font_name("AAAAAC+Calibri-Bold"), "Calibri")
        self.assertEqual(fixed_page.family("TimesNewRomanPSMT"), "Times New Roman")
        self.assertEqual(fixed_page.family("Carlito"), "Calibri")
        self.assertEqual(fixed_page.family("Type3 (11 0 R)", asian=True), "Yu Gothic")

    def test_pdf_to_docx_keeps_the_text_of_links(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "Visit example.com for more about the shop", fontsize=12)
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(100, 88, 165, 104), "uri": "https://example.com"})
        document = self.convert_to_document(doc)
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        self.assertTrue(all(link.getparent().tag == w + "p" for link in document.element.body.iter(w + "hyperlink")))
        self.assertIn("example.com", "".join(t.text or "" for t in document.element.body.iter(w + "t")))

    def test_pdf_to_xlsx_table_extraction(self):
        src_pdf = os.path.join(self.temp_dir.name, "table.pdf")
        self._create_sample_pdf(src_pdf, "Revenue\t1000\nCost\t400")

        out_xlsx = os.path.join(self.temp_dir.name, "output.xlsx")
        pdf_to_xlsx.convert_pdf_to_xlsx(src_pdf, out_xlsx)
        self.assertTrue(os.path.exists(out_xlsx))

        wb = openpyxl.load_workbook(out_xlsx)
        self.assertGreaterEqual(len(wb.sheetnames), 1)

    def _xlsx_rows(self, draw, rotation=0):
        """Cells of the workbook made from one page that `draw` fills."""
        src_pdf = os.path.join(self.temp_dir.name, "cells.pdf")
        out_xlsx = os.path.join(self.temp_dir.name, "cells.xlsx")
        with fitz.open() as doc:
            page = doc.new_page()
            draw(page)
            page.set_rotation(rotation)
            doc.save(src_pdf)
        pdf_to_xlsx.convert_pdf_to_xlsx(src_pdf, out_xlsx)
        sheet = openpyxl.load_workbook(out_xlsx).worksheets[0]
        return [[c for c in row] for row in sheet.iter_rows()]

    def test_pdf_to_xlsx_writes_numbers(self):
        def draw(page):
            for y, (name, amount) in enumerate([("Barang", "Harga"), ("Meja", "Rp1.250.000"), ("Kursi", "Rp12.500")]):
                page.insert_text((72, 100 + 20 * y), name)
                page.insert_text((300, 100 + 20 * y), amount)

        rows = self._xlsx_rows(draw)
        self.assertEqual([row[1].value for row in rows], ["Harga", 1250000, 12500])
        self.assertEqual(rows[1][1].number_format, '"Rp"#,##0')

    def test_pdf_to_xlsx_keeps_columns_when_a_cell_is_empty(self):
        def draw(page):
            for y, row in enumerate([("Nama", "Kota", "Umur"), ("Siti", "", "31"), ("Budi", "Bogor", "28")]):
                for x, text in zip((72, 220, 380), row):
                    page.insert_text((x, 100 + 20 * y), text)

        rows = self._xlsx_rows(draw)
        self.assertEqual([cell.value for cell in rows[1]], ["Siti", None, 31])

    def _shaded_table(self, page):
        """A table as Word makes it: a merged header, and every other row without column lines."""
        page.insert_text((72, 74), "Judul")
        page.insert_text((180, 95), "Penjualan per kuartal")
        for number, row in enumerate((("Kota", "Q1", "Q2"), ("Bandung", "11", "12"), ("Medan", "21", "22"))):
            for column, text in enumerate(row):
                page.insert_text((78 + column * 100, 115 + number * 20), text)
        page.draw_rect((72, 80, 372, 160))
        page.draw_line((72, 100), (372, 100))
        page.draw_line((72, 120), (372, 120))
        page.draw_line((72, 140), (372, 140))
        page.draw_line((172, 80), (172, 160))
        page.draw_line((272, 100), (272, 140))

    def test_pdf_to_xlsx_keeps_merged_cells_and_columns(self):
        rows = [tuple(cell.value for cell in row) for row in self._xlsx_rows(self._shaded_table)]
        self.assertEqual(rows[0][0], "Judul")
        self.assertEqual(rows[-4:], [
            (None, "Penjualan per kuartal", None), ("Kota", "Q1", "Q2"), ("Bandung", 11, 12), ("Medan", 21, 22),
        ])

    def test_pdf_to_xlsx_reads_turned_pages(self):
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                rows = self._xlsx_rows(lambda page: page.insert_text((72, 100), "Baris satu"), rotation)
                self.assertEqual(rows[0][0].value, "Baris satu")

    def test_pdf_to_xlsx_only_converts_certain_numbers(self):
        parse = pdf_to_xlsx.parse_number
        for text, separator, value in [
            ("1.250.000,50", ",", 1250000.5), ("1,250.50", ".", 1250.5), ("(1.000)", ",", -1000),
            ("-5", None, -5), ("12,5%", ",", 0.125), ("Rp 7.500", ",", 7500), ("0,125", ",", 0.125),
        ]:
            self.assertEqual(parse(text, separator)[0], value, text)
        for text in ["081234567890", "3171234567890123", "12.12.2026", "1.2.3", "INV-001", "10 kg", "1.250,"]:
            self.assertIsNone(parse(text, ","), text)
        # Could be 1250 or 1.25
        self.assertIsNone(parse("1.250", None))
        self.assertEqual(pdf_to_xlsx.decimal_separator(["Rp12.500", "x"]), ",")
        self.assertEqual(pdf_to_xlsx.decimal_separator(["1,250.00", "3.5"]), ".")
        self.assertIsNone(pdf_to_xlsx.decimal_separator(["1.250", "2026"]))
        self.assertEqual(pdf_to_xlsx.decimal_separator(["ノート", "1,250"]), ".")
        self.assertIsNone(pdf_to_xlsx.decimal_separator(["ノート", "1.250"]))

    def test_pdf_to_xlsx_refuses_scans(self):
        with self.assertRaises(UserError):
            self._xlsx_rows(lambda page: page.draw_rect((50, 50, 90, 90), fill=(0, 0, 0)))

    def _styled_table(self, page):
        """A title, a table with a merged header, colours and wrapped text, and a list below it."""
        xs, ys = (50, 130, 200, 340, 420), (80, 98, 116, 156, 176)
        fills = [((50, 80, 420, 98), (0.85, 0.85, 0.85)), ((130, 116, 200, 156), (0.85, 0.92, 0.83)),
                 ((130, 156, 200, 176), (0.96, 0.8, 0.8))]
        for box, color in fills:
            page.draw_rect(box, color=None, fill=color)
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y), color=(0.6, 0.6, 0.6), width=0.5)
        for x in xs:
            page.draw_line((x, 98 if x in (200, 340) else 80), (x, ys[-1]), color=(0.6, 0.6, 0.6), width=0.5)
        page.insert_text((50, 70), "Rencana kerja", fontsize=16, fontname="hebo")
        page.insert_text((245, 92), "Alat Satu", fontsize=9, fontname="hebo")
        for x, text in zip(xs, ("Bagian", "Status", "Yang kurang", "Kode")):
            page.insert_text((x + 4, 110), text, fontsize=9, fontname="hebo")
        page.insert_text((54, 128), "Kotak surat", fontsize=9, fontname="hebo")
        page.insert_text((134, 128), "Penuh", fontsize=9, fontname="hebo")
        for y, text in ((128, "Folder dan izin kalender yang"), (139, "dipakai bersama di document-"), (150, "library")):
            page.insert_text((204, y), text, fontsize=9)
        page.insert_text((344, 128), "007", fontsize=9)
        for x, text in ((54, "Berkas"), (134, "Batal"), (204, "=1+1"), (344, "+62")):
            page.insert_text((x, 168), text, fontsize=9)
        page.insert_text((55, 200), "\u00b7", fontsize=10)
        page.insert_text((70, 200), "Kedua alat:", fontsize=10, fontname="hebo")
        page.insert_text((128, 200), "pindahkan grup dengan tangan.", fontsize=10)

    def test_pdf_to_xlsx_keeps_the_look_of_a_table(self):
        rows = self._xlsx_rows(self._styled_table)
        sheet = rows[0][0].parent
        cells = {str(cell.value).split("\n")[0]: cell for row in rows for cell in row if cell.value is not None}
        self.assertIn(f"B{cells['Alat Satu'].row}:D{cells['Alat Satu'].row}", map(str, sheet.merged_cells.ranges))
        self.assertEqual("center", cells["Alat Satu"].alignment.horizontal)
        self.assertEqual("FFD9EBD4", cells["Penuh"].fill.start_color.rgb)
        self.assertEqual("FFF5CCCC", cells["Batal"].fill.start_color.rgb)
        self.assertIsNone(cells["Berkas"].fill.fill_type)
        self.assertTrue(cells["Kotak surat"].font.b)
        self.assertFalse(cells["Berkas"].font.b)
        self.assertEqual("Arial", cells["Berkas"].font.name)
        self.assertEqual("FF000000", cells["Rencana kerja"].font.color.rgb)
        self.assertEqual("FF999999", cells["Berkas"].border.left.color.rgb)
        text = cells["Folder dan izin kalender yang dipakai bersama di document-library"]
        self.assertTrue(text.alignment.wrap_text)
        self.assertEqual("top", text.alignment.vertical)
        self.assertGreaterEqual(sheet.row_dimensions[text.row].height, 36)
        self.assertIn("\u00b7 Kedua alat: pindahkan grup dengan tangan.", cells)
        self.assertEqual("007", cells["007"].value)

    def test_pdf_to_xlsx_never_writes_formulas(self):
        cells = [cell for row in self._xlsx_rows(self._styled_table) for cell in row if cell.value in ("=1+1", "+62")]
        self.assertEqual(2, len(cells))
        for cell in cells:
            self.assertEqual("s", cell.data_type)
            self.assertTrue(cell.quotePrefix)

    def test_pdf_to_xlsx_joins_a_table_that_runs_over_pages(self):
        source, target = (os.path.join(self.temp_dir.name, name) for name in ("long.pdf", "long.xlsx"))
        with fitz.open() as doc:
            for number in range(3):
                page = doc.new_page()
                rows = [("No", "Nama")] + [(str(number * 5 + i + 1), f"Orang {number * 5 + i + 1}") for i in range(5)]
                for i in range(len(rows) + 1):
                    page.draw_line((50, 60 + 20 * i), (300, 60 + 20 * i))
                for x in (50, 100, 300):
                    page.draw_line((x, 60), (x, 60 + 20 * len(rows)))
                for i, row in enumerate(rows):
                    page.insert_text((55, 74 + 20 * i), row[0])
                    page.insert_text((105, 74 + 20 * i), row[1])
                page.insert_text((250, 820), f"Halaman {number + 1} dari 3", fontsize=8)
            doc.save(source)
        pdf_to_xlsx.convert_pdf_to_xlsx(source, target)
        book = openpyxl.load_workbook(target)
        self.assertEqual(1, len(book.worksheets))
        rows = [row[:2] for row in book.active.iter_rows(values_only=True) if row[1]]
        self.assertEqual([("No", "Nama")] + [(n, f"Orang {n}") for n in range(1, 16)], rows)
        self.assertEqual("$1:$1", book.active.print_title_rows)

    def test_pdf_to_xlsx_dates(self):
        parse = pdf_to_xlsx.parse_date
        self.assertEqual("2026-05-07", str(parse("07/05/2026", True)[0]))
        self.assertEqual("2026-07-05", str(parse("07/05/2026", False)[0]))
        self.assertEqual("2026-05-12", str(parse("12 Mei 2026", None)[0]))
        for text, day_first in (("07/05/2026", None), ("31/02/2026", True), ("12 mei 2026", None), ("1.2.2026.3", True)):
            self.assertIsNone(parse(text, day_first), text)
        self.assertTrue(pdf_to_xlsx.day_comes_first(["01/02/2026", "13/02/2026"]))
        self.assertIsNone(pdf_to_xlsx.day_comes_first(["01/02/2026"]))

    def test_image_ops_images_to_pdf_and_compress(self):
        img_path = os.path.join(self.temp_dir.name, "test.png")
        im = Image.new("RGB", (200, 200), color="blue")
        im.save(img_path)

        out_pdf = os.path.join(self.temp_dir.name, "from_img.pdf")
        image_ops.images_to_pdf([img_path], out_pdf)
        self.assertTrue(os.path.exists(out_pdf))

        out_comp = os.path.join(self.temp_dir.name, "compressed.jpg")
        image_ops.compress_image(img_path, out_comp, quality=70)
        self.assertTrue(os.path.exists(out_comp))

    def _images_to_pdf(self, *images, **options):
        """Save (name, image, save options) and return the pages as pixmaps of 72 dpi."""
        paths = []
        for name, im, save_options in images:
            paths.append(os.path.join(self.temp_dir.name, name))
            im.save(paths[-1], **save_options)
        out_pdf = os.path.join(self.temp_dir.name, "pictures.pdf")
        image_ops.images_to_pdf(paths, out_pdf, **options)
        return fitz.open(out_pdf)

    def test_images_to_pdf_refuses_unreadable_pictures(self):
        good = os.path.join(self.temp_dir.name, "good.png")
        bad = os.path.join(self.temp_dir.name, "bad.jpg")
        Image.new("RGB", (20, 20)).save(good)
        with open(bad, "wb") as f:
            f.write(b"not a picture")
        with self.assertRaisesRegex(UserError, "nomor 2"):
            image_ops.images_to_pdf([good, bad], os.path.join(self.temp_dir.name, "x.pdf"))

    def test_pdf_to_xlsx_small_print_keeps_its_layout(self):
        """A sheet printed very small: letters of a normal size, dotted lines, empty lines, one sheet and its pages."""
        source, target = (os.path.join(self.temp_dir.name, n) for n in ("kecil.pdf", "kecil.xlsx"))
        doc = fitz.open()
        for number in (1, 2):
            page = doc.new_page()
            xs = [50, 90, 150, 200, 250, 300, 350] + ([400] if number == 1 else []) + [450]
            page.draw_rect(fitz.Rect(50, 60, 450, 68), color=None, fill=(0.3, 0.5, 0.7))
            page.insert_text((52, 66), f"Bagian {number}", fontsize=4)
            page.insert_text((52, 74), "Riwayat", fontsize=4)
            for y in (76, 90, 200):
                page.draw_line((50, y), (450, y), width=0.7)
            for x in xs:
                outer = x in (50, 450)
                page.draw_line((x, 60 if outer else 76), (x, 200), width=0.3, dashes=None if outer else "[0.3 0.6] 0")
            for index, x in enumerate(xs[:-1]):
                page.insert_text((x + 2, 85), f"Kolom {index}", fontsize=4)
            for y, text in ((100, "[OS]"), (105, "Linux"), (115, "[DB]"), (120, "SQLite")):
                page.insert_text((92, y), text, fontsize=4)
            page.insert_text((290, 820), f"000{number}", fontsize=4)
        doc.save(source)
        doc.close()

        pdf_to_xlsx.convert_pdf_to_xlsx(source, target)
        book = openpyxl.load_workbook(target)
        self.assertEqual(1, len(book.worksheets))
        sheet = book.active
        cells = {str(c.value): c for row in sheet.iter_rows() for c in row if c.value is not None}
        self.assertIn("[OS]\nLinux\n\n[DB]\nSQLite", cells)
        self.assertGreaterEqual(cells["Riwayat"].font.size, 9)
        self.assertEqual("dotted", cells["Kolom 1"].border.left.style)
        self.assertTrue(cells["Bagian 1"].fill.fill_type)
        self.assertFalse(cells["Riwayat"].fill.fill_type)
        self.assertEqual("000&P", sheet.oddFooter.center.text)
        self.assertNotIn("0001", cells)
        self.assertEqual([cells["Bagian 2"].row - 1], [b.id for b in sheet.row_breaks.brk])

    def test_pdf_to_xlsx_formulas(self):
        """Totals and products become formulas with the number of the PDF; numbers that prove nothing stay numbers."""
        source, target = (os.path.join(self.temp_dir.name, n) for n in ("faktur.pdf", "faktur.xlsx"))
        rows = [("Barang", "Qty", "Harga", "Jumlah"), ("Kertas", "3", "45.000", "135.000"),
                ("Tinta", "2", "87.500", "175.000"), ("Map", "12", "2.250", "27.000"), ("Pena", "7", "3.500", "24.500"),
                ("Total", "", "", "361.500"), ("Total lama", "", "", "400.000")]
        doc = fitz.open()
        page = doc.new_page()
        for index in range(len(rows) + 1):
            page.draw_line((50, 50 + 20 * index), (450, 50 + 20 * index))
        for x in (50, 150, 250, 350, 450):
            page.draw_line((x, 50), (x, 50 + 20 * len(rows)))
        for index, row in enumerate(rows):
            for column, text in enumerate(row):
                page.insert_text((55 + 100 * column, 64 + 20 * index), text, fontsize=10)
        doc.save(source)
        doc.close()

        pdf_to_xlsx.convert_pdf_to_xlsx(source, target)
        cells = [[c.value for c in row] for row in openpyxl.load_workbook(target).active.iter_rows()]
        known = [[c.value for c in row] for row in openpyxl.load_workbook(target, data_only=True).active.iter_rows()]
        self.assertEqual("=B2*C2", cells[1][3])
        self.assertEqual("=B5*C5", cells[4][3])
        self.assertEqual("=SUM(D2:D5)", cells[5][3])
        self.assertEqual(400000, cells[6][3])
        self.assertEqual([135000, 175000, 27000, 24500, 361500], [row[3] for row in known[1:6]])

    def test_formulas_only_where_the_numbers_prove_them(self):
        def found(rows, labels=()):
            numbers = {(r, c): formulas.Number(Decimal(str(v)), 0, False, False, False)
                       for r, row in enumerate(rows, start=1) for c, v in enumerate(row, start=2) if v is not None}
            texts = {(r, 1): text for r, text in labels}
            return formulas.checked(formulas.find_formulas(numbers, texts, set()), numbers, set())

        # One row that disagrees, a total that is not the sum, a total of one row, and small numbers that agree by chance
        self.assertEqual({}, found([(3, 4500, 13500), (7, 1250, 8750), (4, 990, 3960), (6, 810, 4861)]))
        self.assertEqual({}, found([(100,), (250,), (351,)], [(3, "Total")]))
        self.assertEqual({}, found([(100,), (100,)], [(2, "Total")]))
        self.assertEqual({}, found([(1, 2, 3), (2, 3, 5), (3, 4, 7)]))
        self.assertEqual({(3, 2): "SUM(B1:B2)", (6, 2): "SUM(B4:B5)", (7, 2): "SUM(B3,B6)"}, found(
            [(110,), (250,), (360,), (75,), (25,), (100,), (460,)], [(3, "Subtotal"), (6, "Subtotal"), (7, "Total")]))
        self.assertEqual({(3, 2): "B1-B2"}, found([(900,), (150,), (750,)], [(2, "Diskon"), (3, "Total")]))

    def test_images_to_pdf_keeps_photo_pixels(self):
        photo = Image.effect_noise((3000, 2000), 50).convert("RGB")
        with self._images_to_pdf(("photo.jpg", photo, {"quality": 90})) as doc:
            info = doc[0].get_image_info()[0]
            self.assertEqual((info["width"], info["height"]), (3000, 2000))

    def test_images_to_pdf_follows_exif_orientation(self):
        photo = Image.new("RGB", (400, 200), "white")
        photo.paste((255, 0, 0), (0, 0, 100, 200))  # Displayed on top after turning clockwise
        exif = Image.Exif()
        exif[0x0112] = 6
        with self._images_to_pdf(("phone.jpg", photo, {"exif": exif})) as doc:
            page = doc[0]
            self.assertLess(page.rect.width, page.rect.height)
            red = page.get_pixmap().pixel(int(page.rect.width / 2), 60)
            self.assertGreater(red[0] - red[1], 200)

    def test_images_to_pdf_keeps_16_bit_and_transparent_pictures(self):
        grey = Image.new("I;16", (100, 100), 20000)
        clear = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        with self._images_to_pdf(("grey.png", grey, {}), ("clear.png", clear, {})) as doc:
            center = lambda page: page.get_pixmap().pixel(int(page.rect.width / 2), int(page.rect.height / 2))
            self.assertAlmostEqual(center(doc[0])[0], 20000 / 257, delta=3)
            self.assertEqual(center(doc[1]), (255, 255, 255))

    def test_images_to_pdf_page_options(self):
        picture = ("a.png", Image.new("RGB", (200, 100), "blue"), {})
        with self._images_to_pdf(picture, orientation="portrait", margin=0) as doc:
            page = doc[0]
            self.assertLess(page.rect.width, page.rect.height)
            self.assertAlmostEqual(page.get_image_info()[0]["bbox"][0], 0, delta=0.5)

    def test_images_to_pdf_with_ocr(self):
        im = Image.new("RGB", (900, 300), "white")
        ImageDraw.Draw(im).text((40, 100), "KUITANSI CONTOH", fill="black", font_size=70)
        # Languages that are not installed are left out
        for lang in ("ind+eng", "xxx+eng"):
            with self._images_to_pdf(("scan.png", im, {}), ocr=True, lang=lang) as doc:
                self.assertIn("CONTOH", doc[0].get_text())

    def test_ocr_without_its_language_fails(self):
        im = Image.new("RGB", (100, 100), "white")
        with self.assertRaises(RuntimeError):
            self._images_to_pdf(("scan.png", im, {}), ocr=True, lang="xxx")

    def _scan(self, rows, font="helv", turn=0, skew=0.0, dpi=200, blur=0, head=(0.75, 0.88, 0.97), lines=0.8):
        """A PDF that holds a picture of a table, like those of a scanner."""
        drawing = fitz.open()
        page = drawing.new_page()
        across = [60, 230, 330, 450]
        page.insert_text((60, 70), rows[0][0], fontsize=16, fontname=font)
        for number, row in enumerate(rows[1:]):
            top = 90 + 24 * number
            for left, right, text in zip(across, across[1:], row):
                box = fitz.Rect(left, top, right, top + 24)
                if lines:
                    page.draw_rect(box, width=lines, color=(0, 0, 0), fill=head if number == 0 else None)
                wide = fitz.get_text_length(text, fontname=font, fontsize=11)
                page.insert_text((right - 4 - wide if text[0].isdigit() else left + 4, top + 16), text, fontsize=11, fontname=font,
                                 color=(1, 1, 1) if lines and number == 0 and sum(head) < 1.5 else (0, 0, 0))
        pixels = page.get_pixmap(dpi=dpi)
        picture = Image.frombytes("RGB", (pixels.width, pixels.height), pixels.samples)
        if skew:
            picture = picture.rotate(skew, resample=Image.BICUBIC, fillcolor=(250, 250, 250))
        if blur:
            picture = picture.filter(ImageFilter.GaussianBlur(blur))
        picture = picture.rotate(turn, expand=True)
        data = io.BytesIO()
        picture.save(data, "JPEG", quality=80)
        doc = fitz.open()
        paper = doc.new_page(width=picture.width * 72 / dpi, height=picture.height * 72 / dpi)
        paper.insert_image(paper.rect, stream=data.getvalue())
        return doc

    def _convert(self, doc):
        source, target = (os.path.join(self.temp_dir.name, n) for n in ("scan.pdf", "scan.xlsx"))
        doc.save(source)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            pdf_to_xlsx.convert_pdf_to_xlsx(source, target)
        self.book = openpyxl.load_workbook(target)
        return self.book.active, said.getvalue()

    STOCK = [["Daftar Stok Gudang"], ["Nama barang", "Jumlah", "Nilai"], ["Kertas putih", "12", "1,250,000"],
             ["Tinta hitam", "8", "640,000"], ["Map plastik", "36", "99,000"], ["Pensil warna", "105", "2,000,900"]]

    def _values(self, sheet):
        return [[c.value for c in row if c.value is not None] for row in sheet.iter_rows() if any(c.value is not None for c in row)]

    def test_scan_becomes_a_table(self):
        expected = [["Daftar Stok Gudang"], ["Nama barang", "Jumlah", "Nilai"], ["Kertas putih", 12, 1250000],
                    ["Tinta hitam", 8, 640000], ["Map plastik", 36, 99000], ["Pensil warna", 105, 2000900]]
        for look in ({}, {"skew": 1.4}, {"turn": 90}, {"turn": 180}, {"dpi": 150, "blur": 0.6}):
            with self.subTest(look):
                sheet, said = self._convert(self._scan(self.STOCK, **look))
                self.assertEqual(self._values(sheet), expected)
                self.assertIn("NOTICE: scanned=1 unread=0", said)
                header = next(c for row in sheet.iter_rows() for c in row if c.value == "Nama barang")
                self.assertEqual(header.border.left.style, "thin")
                red, green, blue = (int(header.fill.fgColor.rgb[i:i + 2], 16) for i in (2, 4, 6))
                self.assertTrue(red < green < blue and blue > 235, header.fill.fgColor.rgb)

    def test_scan_with_light_letters_on_a_dark_head(self):
        for look in ({}, {"dpi": 150, "skew": 0.6, "blur": 0.5}):
            for head in ((0.12, 0.31, 0.47), (0.93, 0.49, 0.19)):
                with self.subTest(head=head, **look):
                    sheet, said = self._convert(self._scan(self.STOCK, head=head, lines=0.6, **look))
                    self.assertIn(["Nama barang", "Jumlah", "Nilai"], self._values(sheet))
                    self.assertIn(["Kertas putih", 12, 1250000], self._values(sheet))

    def test_scan_keeps_lone_digits_without_ruling_lines(self):
        rows = [["Daftar Stok"], ["Nama barang", "No", "Nilai"]] + [[f"Kertas {c}", str(n), "1,250,000"] for n, c in enumerate("ABCDE", 1)]
        sheet, _ = self._convert(self._scan(rows, lines=0))
        for n, c in enumerate("ABCDE", 1):
            self.assertIn([f"Kertas {c}", n, 1250000], self._values(sheet))

    def test_japanese_scan(self):
        rows = [["在庫の一覧表"], ["商品の名前", "数量", "金額"], ["印刷用紙", "12", "25,000"], ["事務用品", "30", "8,400"],
                ["会議室の椅子", "6", "64,200"]]
        sheet, _ = self._convert(self._scan(rows, font="japan", dpi=300))
        self.assertEqual(self._values(sheet), [["在庫の一覧表"], ["商品の名前", "数量", "金額"], ["印刷用紙", 12, 25000],
                                               ["事務用品", 30, 8400], ["会議室の椅子", 6, 64200]])

    def test_text_pages_and_scans_in_one_file(self):
        doc = fitz.open()
        doc.new_page().insert_text((72, 72), "Halaman dengan teks biasa", fontsize=12)
        doc.insert_pdf(self._scan(self.STOCK))
        noise = io.BytesIO()
        Image.effect_noise((400, 560), 60).save(noise, "PNG")
        page = doc.new_page()
        page.insert_image(page.rect, stream=noise.getvalue())
        sheet, said = self._convert(doc)
        values = [row for sheet in self.book for row in self._values(sheet)]
        self.assertIn(["Halaman dengan teks biasa"], values)
        self.assertIn(["Tinta hitam", 8, 640000], values)
        # What cannot be read is shown as it is
        self.assertEqual(sum(len(sheet._images) for sheet in self.book), 1)
        self.assertIn("scanned=2 unread=1", said)

    def _scanned_letter(self):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 80), "Service Agreement", fontsize=18, fontname="hebo")
        body = ("The supplier delivers the finished website to the client before the end of April,",
                "and the client pays the first half in advance. Both parties keep a signed copy.")
        for row in range(6):
            for n, line in enumerate(body):
                page.insert_text((60, 120 + row * 44 + n * 14), line, fontsize=10, fontname="helv")
        for y in (420, 440, 460):
            page.draw_line((60, y), (400, y), width=0.8)
        for x in (60, 250, 400):
            page.draw_line((x, 420), (x, 460), width=0.8)
        for x, y, text in ((66, 434, "Item"), (256, 434, "Total"), (66, 454, "Design work"), (256, 454, "1,200.00")):
            page.insert_text((x, y), text, fontsize=10, fontname="helv")
        photo = io.BytesIO()
        Image.effect_noise((300, 200), 90).convert("RGB").resize((600, 400)).save(photo, "PNG")
        page.insert_image((60, 520, 210, 620), stream=photo.getvalue())
        picture = page.get_pixmap(dpi=200).tobytes("jpg")
        scan = fitz.open()
        paper = scan.new_page(width=595, height=842)
        paper.insert_image(paper.rect, stream=picture)
        return scan

    def test_scan_becomes_an_editable_word_document(self):
        source, target = (os.path.join(self.temp_dir.name, name) for name in ("letter.pdf", "letter.docx"))
        self._scanned_letter().save(source)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            pdf_to_docx.convert_pdf_to_docx(source, target)
        self.assertIn("scanned=1 unread=0", said.getvalue())
        document = docx.Document(target)
        title = next(p for p in document.paragraphs if p.text.strip() == "Service Agreement")
        self.assertTrue(all(run.bold for run in title.runs if run.text.strip()))
        self.assertAlmostEqual(title.runs[0].font.size.pt, 18, delta=1)
        text = " ".join(" ".join(p.text for p in document.paragraphs).split())
        self.assertIn("delivers the finished website to the client before the end of April, and the client pays", text)
        cells = [[cell.text.strip() for cell in row.cells] for table in document.tables for row in table.rows]
        self.assertIn(["Design work", "1,200.00"], cells)
        self.assertEqual(len(document.element.body.findall(".//" + docx.oxml.ns.qn("a:blip"))), 1)
        fonts = {f.get(docx.oxml.ns.qn("w:ascii")) for f in document.element.body.iter(docx.oxml.ns.qn("w:rFonts"))}
        self.assertEqual(fonts, {"Arial"})

    def test_scan_keeps_its_photo_in_excel(self):
        self._convert(self._scanned_letter())
        self.assertEqual(sum(len(sheet._images) for sheet in self.book), 1)

    def test_searchable_scan_becomes_editable_in_word(self):
        scan = self._scanned_letter()
        scan[0].insert_text((60, 80), "Service Agreement between both parties", fontsize=18, render_mode=3)
        source, target = (os.path.join(self.temp_dir.name, n) for n in ("searchable.pdf", "searchable.docx"))
        scan.save(source)
        with contextlib.redirect_stdout(io.StringIO()):
            pdf_to_docx.convert_pdf_to_docx(source, target)
        text = "\n".join(p.text for p in docx.Document(target).paragraphs)
        self.assertIn("The supplier delivers the finished website", text)
        self.assertEqual(text.count("Service Agreement"), 1)

    def test_picture_page_stays_a_picture_in_word(self):
        source, target = (os.path.join(self.temp_dir.name, name) for name in ("photo.pdf", "photo.docx"))
        photo = io.BytesIO()
        Image.effect_noise((400, 560), 60).save(photo, "PNG")
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_image(page.rect, stream=photo.getvalue())
            doc.save(source)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            pdf_to_docx.convert_pdf_to_docx(source, target)
        self.assertIn("scanned=1 unread=1", said.getvalue())
        self.assertTrue(docx.Document(target).element.body.findall(".//" + docx.oxml.ns.qn("a:blip")))

    def test_words_that_two_readings_disagree_on_lose_trust(self):
        line = lambda *words: (0, 0, 9, 9, 9, 9, [(0, 1, 0, 1, word, 90) for word in words])
        marked = scan_content.mark_differences([line("第1", "奈", "甲は")], [line("第1", "条", "甲は")])
        self.assertEqual([word[5] >= scan_content.SURE for word in marked[0][6]], [True, False, True])

    def test_too_many_scans_and_unreadable_ones(self):
        many = fitz.open()
        for _ in range(scan_content.MAX_SCANNED + 1):
            many.insert_pdf(self._scan(self.STOCK, dpi=72))
        with self.assertRaisesRegex(UserError, "paling banyak"):
            self._convert(many)
        noise = io.BytesIO()
        Image.effect_noise((400, 560), 60).save(noise, "PNG")
        doc = fitz.open()
        page = doc.new_page()
        page.insert_image(page.rect, stream=noise.getvalue())
        with self.assertRaisesRegex(UserError, "tidak terbaca"):
            self._convert(doc)

    def test_doubtful_text_gets_a_note(self):
        sheet, said = self._convert(self._scan(self.STOCK, dpi=80, blur=0.7))
        notes = sum(c.comment is not None for row in sheet.iter_rows() for c in row)
        self.assertGreater(notes, 0)
        self.assertIn(f"doubtful={notes}", said)

    def test_thousands_are_written_in_one_way(self):
        def lines(*texts):
            return [(0, 0, 9, 9, 9, 9, [(0, 9, 0, 9, text, 90)]) for text in texts]

        blank = np.full((20, 20), 255, np.uint8)
        found = lines("1,250,000", "640.000", "99,000", "8.02", "Rp5,000")
        scan_content.one_mark(found, blank)
        self.assertEqual([line[6][0][4] for line in found], ["1,250,000", "640,000", "99,000", "8.02", "Rp5,000"])
        self.assertLess(found[1][6][0][5], scan_content.SURE)

    def test_pdf_to_images_rendering(self):
        src_pdf = os.path.join(self.temp_dir.name, "render.pdf")
        self._create_sample_pdf(src_pdf, "Render Page 1")

        out_zip = os.path.join(self.temp_dir.name, "rendered.zip")
        pdf_to_images.pdf_to_images(src_pdf, out_zip, fmt="jpg", dpi=150)
        self.assertTrue(os.path.exists(out_zip))

        with zipfile.ZipFile(out_zip, "r") as z:
            names = z.namelist()
            self.assertGreaterEqual(len(names), 1)
            self.assertTrue(names[0].endswith(".jpg"))

    def test_ocr_pdf_searchable_text_layer(self):
        # Create an image containing bold text to OCR
        img_path = os.path.join(self.temp_dir.name, "scan_text.png")
        im = Image.new("RGB", (600, 200), color="white")
        draw = ImageDraw.Draw(im)
        draw.text((30, 80), "PDFUMI OCR SEARCHABLE TEST", fill="black", font_size=32)
        im.save(img_path)

        # Wrap image in PDF
        raw_pdf = os.path.join(self.temp_dir.name, "raw_scan.pdf")
        image_ops.images_to_pdf([img_path], raw_pdf)
        self.assertTrue(os.path.exists(raw_pdf))

        # Run OCR
        ocr_out = os.path.join(self.temp_dir.name, "ocr_searchable.pdf")
        words = ocr_pdf.ocr_pdf(raw_pdf, ocr_out, lang="ind+eng")
        self.assertTrue(os.path.exists(ocr_out))
        self.assertGreater(words, 0)

        # Verify text is selectable/searchable
        doc = fitz.open(ocr_out)
        extracted = doc[0].get_text()
        self.assertIn("PDFUMI", extracted)
        doc.close()

    SENTENCES = (
        "Warga diharapkan hadir di balai pada hari Minggu",
        "Mohon membawa sapu dan sarung tangan masing-masing",
        "Biaya konsumsi diambil dari kas warga setempat",
    )

    def scan_of(self, lines, font=None, tilt=0, rotation=0):
        picture = Image.new("L", (1654, 1000), 255)
        draw = ImageDraw.Draw(picture)
        for number, line in enumerate(lines):
            draw.text((120, 150 + 110 * number), line, fill=0, font=font, **({} if font else {"font_size": 42}))
        picture = picture.rotate(tilt, fillcolor=255, resample=Image.BICUBIC).rotate(rotation, expand=True)
        stream = io.BytesIO()
        picture.save(stream, "PNG")
        doc = fitz.open()
        page = doc.new_page(width=picture.width * 0.36, height=picture.height * 0.36)
        page.insert_image(page.rect, stream=stream.getvalue())
        page.set_rotation(rotation)
        return doc

    def test_scan_text_has_real_spaces_in_place(self):
        for tilt, rotation in ((0, 0), (3, 0), (-1.5, 90), (0, 270)):
            with self.subTest(tilt=tilt, rotation=rotation):
                doc = self.scan_of(self.SENTENCES, tilt=tilt, rotation=rotation)
                ocr_pdf.add_text_layer(doc, "ind+eng")
                doc = fitz.open("pdf", doc.tobytes(garbage=3))
                page = doc[0]
                letters = [
                    letter for block in page.get_text("rawdict", flags=0)["blocks"] for line in block["lines"]
                    for span in line["spans"] for letter in span["chars"]
                ]
                self.assertFalse([letter for letter in letters if letter.get("synthetic")])
                text = "".join(letter["c"] for letter in letters)
                for sentence in self.SENTENCES:
                    self.assertIn(sentence, text)
                # Each word lies on its ink
                gray = page.get_pixmap(dpi=72, colorspace=fitz.csGRAY)
                shown = np.frombuffer(gray.samples, np.uint8).reshape(gray.height, gray.stride)
                for word in page.get_text("words"):
                    box = fitz.Rect(word[:4]) * page.rotation_matrix
                    part = shown[max(int(box.y0), 0):int(box.y1) + 1, int(box.x0):int(box.x1) + 1]
                    self.assertLess(part.min(), 140, word)

    def test_scan_text_keeps_what_was_on_the_page(self):
        doc = self.scan_of(self.SENTENCES)
        doc[0].insert_text((50, 340), "Page 1", fontsize=10)
        ocr_pdf.add_text_layer(doc, "eng")
        doc = fitz.open("pdf", doc.tobytes())
        self.assertIn("Page 1", doc[0].get_text())
        self.assertEqual(len(doc[0].get_images()), 1)

    def test_scan_lying_on_its_side_is_turned_and_read(self):
        for turn in (90, 180, 270):
            with self.subTest(turn=turn):
                doc = self.scan_of(self.SENTENCES * 2, rotation=turn)
                doc[0].set_rotation(0)
                ocr_pdf.add_text_layer(doc, "ind+eng")
                page = fitz.open("pdf", doc.tobytes())[0]
                for sentence in self.SENTENCES:
                    self.assertIn(sentence, page.get_text())
                self.assertGreater(page.rect.width, page.rect.height)

    def test_photo_with_a_shadow_is_read(self):
        doc = self.scan_of(self.SENTENCES)
        picture = Image.open(io.BytesIO(doc[0].get_pixmap(dpi=200).tobytes("png"))).convert("L")
        light = np.linspace(0.45, 1, picture.width)[None, :] * np.linspace(1, 0.75, picture.height)[:, None]
        noise = np.random.default_rng(1).normal(0, 10, light.shape)
        stream = io.BytesIO()
        Image.fromarray(np.clip(np.asarray(picture) * light + noise, 0, 255).astype(np.uint8)).save(stream, "JPEG", quality=50)
        photo = fitz.open()
        photo.new_page(width=600, height=360).insert_image((0, 0, 600, 360), stream=stream.getvalue())
        ocr_pdf.add_text_layer(photo, "ind+eng")
        for sentence in self.SENTENCES:
            self.assertIn(sentence, photo[0].get_text())

    def test_stamp_of_the_scanner_does_not_stop_the_reading(self):
        stamp = "Scanned by Office Copier model 4400 on 2026-12-01 10:22 page 1 of 1. Confidential, do not distribute outside."
        doc = self.scan_of(self.SENTENCES)
        doc[0].insert_text((20, 14), stamp, fontsize=7)
        self.assertEqual(ocr_pdf.add_text_layer(doc, "ind+eng")[0], 1)
        text = fitz.open("pdf", doc.tobytes())[0].get_text()
        self.assertIn(self.SENTENCES[0], text)
        self.assertEqual(text.count("Copier"), 1)
        # Its own result needs nothing more
        self.assertEqual(ocr_pdf.add_text_layer(doc, "ind+eng"), (0, 0))

    def test_ocr_says_why_it_gives_no_file(self):
        digital, empty = fitz.open(), self.scan_of([])
        digital.new_page().insert_text((50, 60), "This page has real text. " * 3 + "\nMore of it follows. " * 4)
        for doc, code in ((digital, "already_searchable"), (empty, "scan_unreadable")):
            path = os.path.join(self.temp_dir.name, code + ".pdf")
            doc.save(path)
            with self.assertRaises(UserError) as problem:
                ocr_pdf.ocr_pdf(path, path + ".out")
            self.assertEqual(problem.exception.code, code)

    def test_japanese_scan_text_has_no_false_spaces(self):
        sentences = ("来週の火曜日に避難訓練を行います", "机の下に入って頭を守ってください")
        doc = self.scan_of(sentences, font=ImageFont.truetype(io.BytesIO(fitz.Font("japan").buffer), 42))
        ocr_pdf.add_text_layer(doc, "jpn")
        text = fitz.open("pdf", doc.tobytes())[0].get_text()
        self.assertNotRegex(text.strip(), "[ \u3000·]")
        self.assertIn("避難訓練", text)


class GlyphTextTest(unittest.TestCase):
    """PDFs that look right while their fonts name the wrong letters."""
    TEXT = ["The workshop opens at eight and closes at five.", "Every tool is checked before it goes back to its shelf,",
            "and repairs are written down in the log by hand.", "Quarterly budget: 4,500 for paint, 120 for brushes."]

    def pdf(self, change=None):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_font(fontname="F0", fontfile="/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf")
        for number, text in enumerate(self.TEXT):
            page.insert_text((60, 80 + 24 * number), text, fontname="F0", fontsize=12)
        doc.subset_fonts()
        doc = pymupdf.open(stream=doc.tobytes(garbage=3), filetype="pdf")
        for xref in {font[0] for font in doc[0].get_fonts()} if change else ():
            number = int(doc.xref_get_key(xref, "ToUnicode")[1].split()[0])
            known = change(glyph_text.read_map(doc.xref_stream(number)))
            doc.update_stream(number, glyph_text.write_map(known, True))
        return pymupdf.open(stream=doc.tobytes(), filetype="pdf")

    @staticmethod
    def shuffled(known):
        codes = [code for code, text in known.items() if text.strip()]
        return {**known, **{code: known[other] for code, other in zip(codes, codes[7:] + codes[:7])}}

    @staticmethod
    def words(doc):
        return " ".join(doc[0].get_text().split())

    def test_wrong_letters_are_corrected(self):
        damaged = self.pdf(self.shuffled)
        self.assertNotIn("workshop", self.words(damaged))
        doc, report = glyph_text.mended(damaged)
        self.assertEqual(" ".join(self.TEXT), self.words(doc))
        self.assertTrue(report.changed)
        self.assertFalse(report.unsure)

    def test_missing_letters_are_found(self):
        doc, report = glyph_text.mended(self.pdf(lambda known: {0xfffe: "x"}))
        self.assertEqual(" ".join(self.TEXT), self.words(doc))
        self.assertTrue(report.changed)

    def test_unknown_shapes_are_read_from_the_page(self):
        damaged = self.pdf(self.shuffled)
        with unittest.mock.patch("glyph_text.choices_for", return_value={}):
            doc, report = glyph_text.mended(damaged)
        right = set(" ".join(self.TEXT).split())
        found = {word.replace(marks.DOUBTFUL, "") for word in self.words(doc).split()}
        self.assertGreater(len(right & found), 0.8 * len(right))
        self.assertTrue(report.changed)

    def test_names_of_a_font_are_compared_plainly(self):
        self.assertEqual(zawgyi.plain_name("ABCDEF+Noto Sans Myanmar Regular"), zawgyi.plain_name("NotoSansMyanmar-Regular"))

    def test_exchanged_japanese_and_arabic_letters_look_wrong(self):
        good = "\u5f53\u5e97\u3067\u306f\u6bce\u671d\u65b0\u3057\u3044\u91ce\u83dc\u3092\u4ed5\u5165\u308c\u3066\u3044\u307e\u3059\u3002 2027 Sales " * 4
        self.assertFalse(glyph_text.glyph_reading.looks_wrong(good))
        letters = [c for c in good if c != " "]
        self.assertTrue(glyph_text.glyph_reading.looks_wrong("".join(letters[n * 37 % len(letters)] for n in range(len(letters)))))

    def test_odd_letter_maps_are_read(self):
        data = b"2 beginbfchar\n<0001> <1f600>\n<0002> <41>\nendbfchar\n1 beginbfrange\n<0003> <0004> <0061>\nendbfrange"
        self.assertEqual({1: "\U0001f600", 2: "A", 3: "a", 4: "b"}, glyph_text.read_map(data))

    def test_a_failure_leaves_the_pdf_as_it_is(self):
        damaged = self.pdf(self.shuffled)
        with unittest.mock.patch("glyph_text.corrections", side_effect=ValueError), contextlib.redirect_stdout(io.StringIO()):
            doc, report = glyph_text.mended(damaged)
        self.assertIs(damaged, doc)
        self.assertFalse(report.changed)

    def test_a_good_pdf_is_left_alone(self):
        good = self.pdf()
        doc, report = glyph_text.mended(good)
        self.assertIs(good, doc)
        self.assertFalse(report.changed or report.unsure)

    def test_word_and_excel_get_the_right_letters(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "in.pdf")
            self.pdf(self.shuffled).save(source)
            with contextlib.redirect_stdout(io.StringIO()) as said:
                pdf_to_docx.convert_pdf_to_docx(source, os.path.join(folder, "o.docx"))
                pdf_to_xlsx.convert_pdf_to_xlsx(source, os.path.join(folder, "o.xlsx"))
            word = " ".join(p.text for p in docx.Document(os.path.join(folder, "o.docx")).element.body.iter(qn("w:t")))
            sheet = " ".join(str(cell.value) for row in openpyxl.load_workbook(os.path.join(folder, "o.xlsx")).active for cell in row)
            for text in (word, sheet):
                self.assertIn("Every tool is checked", " ".join(text.split()))
            self.assertNotIn("NOTICE", said.getvalue())

    def test_doubtful_words_get_a_colour_and_lose_their_signs(self):
        def char(letter, x):
            return {"c": letter, "bbox": (x, 0, x + 5, 10), "origin": (x, 8)}
        text = "ab c" + marks.DOUBTFUL + "d" + marks.NOTHING
        span = {"font": "F", "size": 10, "color": 0, "flags": 0, "bbox": (0, 0, 50, 10), "chars": [char(c, 5 * n) for n, c in enumerate(text)]}
        blocks = [{"lines": [{"spans": [span], "bbox": (0, 0, 50, 10), "dir": (1, 0), "wmode": 0}]}]
        writing_order.take_marks(blocks)
        spans = blocks[0]["lines"][0]["spans"]
        self.assertEqual("ab cd", "".join(c["c"] for part in spans for c in part["chars"]))
        self.assertEqual([("ab ", 0), ("cd", 1)], [("".join(c["c"] for c in part["chars"]), part["color"]) for part in spans])

    def test_the_table_knows_no_zawgyi(self):
        font = glyph_text.TTFont("/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf")
        shape = glyph_text.shape_of(font.getGlyphSet(), font.getBestCmap()[0x103a])
        self.assertEqual(["\u103a"], list(glyph_text.choices_for(shape)))


class WritingOrderTest(unittest.TestCase):
    def line(self, *glyphs, dir=(1, 0)):
        """A line as MuPDF reads it: (letter, left, right)."""
        chars = [{"c": c, "bbox": (x0, 0, x1, 10), "origin": (x0, 8)} for c, x0, x1 in glyphs]
        span = {"size": 10, "flags": 0, "font": "F", "color": 0, "chars": chars, "bbox": (0, 0, 100, 10), "origin": (0, 8)}
        return [{"type": 0, "bbox": (0, 0, 100, 10), "lines": [{"dir": dir, "wmode": 0, "bbox": (0, 0, 100, 10), "spans": [span]}]}]

    def drawn(self, text):
        """Letters of one width from left to right."""
        return self.line(*((char, place * 5, place * 5 + 5) for place, char in enumerate(text)))

    def read(self, blocks):
        return writing_order.text_of(writing_order.mend(blocks)).strip()

    def test_right_to_left_text_with_numbers_and_latin(self):
        for drawn, typed in (
            (".2026 \u05ea\u05e0\u05e9\u05d1", "\u05d1\u05e9\u05e0\u05ea 2026."),
            ("18%-\u05d1 \u05dc\u05d3\u05d2", "\u05d2\u05d3\u05dc \u05d1-18%"),
            ("%18 \u0648\u0645\u0646", "\u0646\u0645\u0648 18%"),
            ("7890-0812 \u0645\u0642\u0631", "\u0631\u0642\u0645 0812-7890"),
            ("4,500 \u0644\u0635\u062a", "\u062a\u0635\u0644 4,500"),
            ("\u0645\u0648\u064a Google Drive \u0631\u0628\u0639", "\u0639\u0628\u0631 Google Drive \u064a\u0648\u0645"),
            (")\u0628\u0623( \u062f\u062c", "\u062c\u062f (\u0623\u0628)"),
        ):
            self.assertEqual(typed, self.read(self.drawn(drawn)))

    def test_joined_letters_and_marks(self):
        # Lam and alef are one glyph, and the alef then has no width. The fatha stands over the ba.
        self.assertEqual("\u062e\u0644\u0627\u0644", self.read(self.line(
            ("\u062e", 20, 25), ("\u0627", 20, 20), ("\u0644", 10, 20), ("\u0644", 5, 10))))
        self.assertEqual("\u0628\u064e\u062a", self.read(self.line(("\u062a", 0, 5), ("\u064e", 7, 7), ("\u0628", 5, 10))))

    def test_corrected_pdfs_of_the_converter_are_trusted(self):
        for corrected in (False, True):
            with tempfile.TemporaryDirectory() as folder, pymupdf.open() as doc:
                doc.new_page().insert_htmlbox((50, 50, 500, 200), "\u05e9\u05dc\u05d5\u05dd")
                doc.set_metadata({"producer": "ONLYOFFICE/10"})
                if corrected:
                    doc.xref_set_key(int(doc.xref_get_key(-1, "Info")[1].split()[0]), "PDFumiLetters", "(1)")
                path = os.path.join(folder, "a.pdf")
                doc.save(path)
                with pymupdf.open(path) as made:
                    self.assertEqual(None if corrected else "letters", writing_order.problem_of(made, made.pages()))

    def test_persian_and_urdu_letters_that_a_mac_writes_as_arabic(self):
        self.assertEqual("\u06af\u0647 \u06f1\u06f4", self.read(self.drawn("\u0661\u06f4 \u06be\u06af")))
        self.assertEqual("\u06c1\u06d2", self.read(self.drawn("\u06d2\u0647")))
        kurdish = "\u06d5\u06af\u06be"
        self.assertEqual(kurdish[::-1], self.read(self.drawn(kurdish)))

    def test_date_stays_in_order_in_word(self):
        document = docx.Document()
        run = document.add_paragraph().add_run("\u064a\u0648\u0645 24/12/2026 \u0635")
        rtl_page.split_run(run._r)
        runs = document.paragraphs[0]._p.findall(qn("w:r"))
        self.assertEqual([(True, "\u064a\u0648\u0645 "), (False, "24/12/2026"), (True, " \u0635")],
                         [(r.find(qn("w:rPr") + "/" + qn("w:rtl")) is not None, r.find(qn("w:t")).text) for r in runs])

    def test_burmese_signs(self):
        self.assertEqual("\u1014\u103e\u1005\u103a", self.read(self.drawn("\u1014\u103e\u103e\u1005\u103a")))
        # Glyphs in the order of the paper: the e and the ra come first
        self.assertEqual("\u1000\u103c\u1031\u1038 \u1014\u1031", self.read(self.drawn("\u1031\u103c\u1000\u1038 \u1031\u1014")))
        right = "\u1000\u103c\u1031\u1038 \u1014\u1031"
        self.assertEqual(right, self.read(self.drawn(right)))

    def test_zawgyi_becomes_unicode(self):
        old = "\u103b\u1019\u1014\u1039\u1019\u102c\u108f\u102d\u102f\u1004\u1039\u1004\u1036 \u1031\u1000\u103a\u1038\u1007\u1030\u1038 \u1044\u104b PDF"
        new = "\u1019\u103c\u1014\u103a\u1019\u102c\u1014\u102d\u102f\u1004\u103a\u1004\u1036 \u1000\u103b\u1031\u1038\u1007\u1030\u1038 \u1044\u104b PDF"
        self.assertTrue(zawgyi.is_old(old))
        self.assertFalse(zawgyi.is_old(new))
        self.assertEqual(new, "".join(text for _, text in zawgyi.to_unicode(old)))
        self.assertEqual("\u104e\u1004\u103a\u1038\u104f", "".join(text for _, text in zawgyi.to_unicode("\u104e\u1004\u1039\u1038\u104f")))
        # Shan, Mon and Karen use letters of their own that Zawgyi took for other signs
        for other in ("\u1019\u102d\u1030\u1004\u103a\u1038\u1010\u1086\u1038 \u1015\u1035\u107c\u103a", "\u1018\u102c\u101e\u102c\u1019\u1014\u103a \u100d\u102f\u105a\u103a", "\u1015\u103e\u1064\u1000\u100a\u102e\u1016\u102d"):
            self.assertFalse(zawgyi.is_old(other))

    def test_short_unicode_with_a_misplaced_sign_is_not_zawgyi(self):
        self.assertIsNot(True, zawgyi.is_old("\u1000\u102f\u1014\u103a\u1015\u1005\u1039\u1005\u100a\u103a\u1038\u1005\u1039\u102c\u101b\u1004\u103a\u1038"))

    def test_only_fonts_with_zawgyi_are_changed(self):
        blocks = self.drawn("\u1031\u1000\u102c\u1004\u1039\u1038")
        span = blocks[0]["lines"][0]["spans"][0]
        other = {**span, "font": "Unicode", "chars": [dict(char) for char in span["chars"]]}
        span["font"] = "ZawgyiOne"
        line = {**blocks[0]["lines"][0], "spans": [span, other]}
        zawgyi.mend_line(line, {"ZawgyiOne"})
        self.assertEqual(["\u1000\u1031\u102c\u1004\u103a\u1038", "\u1031\u1000\u102c\u1004\u1039\u1038"],
                         ["".join(char["c"] for char in part["chars"]) for part in line["spans"]])
        self.assertEqual([zawgyi.NEW_FONT, "Unicode"], [part["font"] for part in line["spans"]])

    def test_text_that_cannot_be_trusted(self):
        unicode = "\u1019\u103c\u1014\u103a\u1019\u102c\u1014\u102d\u102f\u1004\u103a\u1004\u1036\u104f \u1019\u103c\u102d\u102f\u1037\u1010\u1031\u102c\u103a"
        zawgyi = "\u103b\u1019\u1014\u1039\u1019\u102c\u108f\u102d\u102f\u1004\u1039\u1004\u1036\u104f \u107f\u1019\u102d\u1033\u1095\u1031\u1010\u102c\u1039"
        self.assertIsNone(writing_order.problem(unicode * 2))
        self.assertEqual("zawgyi", writing_order.problem(zawgyi * 2))
        self.assertEqual("letters", writing_order.problem("\u0643\u062a\u0629\u0627\u0628 " * 8))
        self.assertIsNone(writing_order.problem("\u0643\u062a\u0627\u0628\u0629 " * 8))

    def test_signs_that_are_only_read_twice_are_no_problem(self):
        word = "\u1000\u103b\u1031\u1038\u1007\u1030\u1038"

        class Page:
            def get_text(self, kind="text", flags=0):
                twice = "\u1000\u103b\u1031\u103b\u1031\u1038\u1007\u1030\u1038 " * 8
                return twice if kind == "text" else {"blocks": blocks}

        blocks = self.drawn((word + " ") * 8)
        doc = unittest.mock.Mock(metadata={"producer": "Skia/PDF"}, zawgyi_fonts=set())
        with unittest.mock.patch.object(writing_order, "mend"):
            self.assertEqual("letters", writing_order.problem(Page().get_text()))
            self.assertIsNone(writing_order.problem_of(doc, [Page()]))

    def test_pdf_to_docx_writes_right_to_left_pages(self):
        html = """<div dir="rtl" style="font-size:14px"><p>\u062a\u0642\u0631\u064a\u0631 \u0634\u0647\u0631 Google Drive 2026</p>
            <p>\u0641\u064a \u0639\u0627\u0645</p></div>"""
        with tempfile.TemporaryDirectory() as folder, pymupdf.open() as doc:
            source, target = os.path.join(folder, "a.pdf"), os.path.join(folder, "a.docx")
            page = doc.new_page()
            page.insert_htmlbox((50, 50, 545, 300), html)
            for y in (400, 430, 460):
                page.draw_line((60, y), (535, y))
            for x in (60, 300, 535):
                page.draw_line((x, 400), (x, 460))
            for x, y, text in ((420, 405, "\u0645\u062f\u064a\u0646\u0629"), (150, 405, "\u0633\u0639\u0631"), (420, 435, "\u062f\u0628\u064a"), (150, 435, "120")):
                page.insert_htmlbox((x, y, x + 100, y + 25), f'<p dir="rtl">{text}</p>')
            doc.save(source)
            pdf_to_docx.convert_pdf_to_docx(source, target)
            document = docx.Document(target)
        texts = [paragraph.text for paragraph in document.paragraphs]
        self.assertTrue(any("\u0634\u0647\u0631 Google Drive 2026" in text for text in texts), texts)
        self.assertTrue(any("\u0641\u064a \u0639\u0627\u0645" in text for text in texts), texts)
        table = document.tables[0]
        self.assertIsNotNone(table._tbl.tblPr.find(qn("w:bidiVisual")))
        self.assertEqual(["\u0645\u062f\u064a\u0646\u0629", "\u0633\u0639\u0631"], [cell.text for cell in table.rows[0].cells])
        for paragraph in document.element.body.iter(qn("w:p")):
            if writing_order.RTL.search("".join(text.text or "" for text in paragraph.iter(qn("w:t")))):
                self.assertIsNotNone(paragraph.pPr.find(qn("w:bidi")))


if __name__ == "__main__":
    unittest.main()
