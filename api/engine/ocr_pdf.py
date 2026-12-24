"""
Smallpdf-grade Optical Character Recognition (OCR) Engine:
Converts scanned PDFs and image-based documents into fully Searchable,
Selectable, and Copyable PDFs using Tesseract OCR + PyMuPDF invisible text layer (render_mode=3).
"""
import argparse
import base64
import os
import re
import subprocess
import tempfile
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import pymupdf
from lxml import etree

from scan_content import MAX_SKEW, even_light, look_at, skew_of
from user_error import UserError, run

MAX_SIDE = 5200  # Pixels
MIN_SCAN = 0.5  # Part of the page that the picture of a scan covers
AT_ONCE = 2  # The server has two processors
SECONDS = 105  # The API stops the script after 120
SURE = 70  # Percent. Upright text that is worth reading is above this.
LINES = {"ocr_line", "ocr_header", "ocr_caption", "ocr_textfloat"}
WIDE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
FONT, GLYPH_WIDTH = "PdfumiText", 500
# pdf.ttf of Tesseract (Apache License 2.0): a font whose letters are empty
GLYPHLESS = (
    "AAEAAAAKAIAAAwAgT1MvMlbeyJQAAAEoAAAAYGNtYXAACgA0AAABkAAAAB5nbHlmFSJBJAAAAbgAAAAYaGVhZAt48WUAAACsAAAA"
    "NmhoZWEMAgQCAAAA5AAAACRobXR4BAAAAAAAAYgAAAAIbG9jYQAMAAAAAAGwAAAABm1heHAABAAFAAABCAAAACBuYW1l8usW2gAA"
    "AdAAAABLcG9zdAABAAEAAAIcAAAAIAABAAAAAQAAsJRxEF8PPPUEBwgAAAAAAM+a/G4AAAAA1MOn8gAAAAAEAAgAAAAAEAACAAAA"
    "AAAAAAEAAAgA//8AAAQAAAAAAAQAAAEAAAAAAAAAAAAAAAAAAAACAAEAAAACAAQAAQAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAwAA"
    "AZAABQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAUAAQABAAAAAAAAAAAAAAAAAAAAAAAAAAAAR09PRwBAAAAAAAAB//8AAAABAAGA"
    "AAAAAAAAAAAAAAAAAAABAAAAAAAABAAAAAAAAAIAAQAAAAAAFAADAAAAAAAUAAYACgAAAAAAAAAAAAAAAAAMAAAAAQAAAAAEAAgA"
    "AAMAADEhESEEAPwACAAAAAADACoAAAADAAAABQAWAAAAAQAAAAAABQALABYAAwABBAkABQAWAAAAVgBlAHIAcwBpAG8AbgAgADEA"
    "LgAwVmVyc2lvbiAxLjAAAAEAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAA="
)


def installed_languages(lang):
    """The requested languages that Tesseract has, such as "ind+eng"."""
    listing = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, check=True)
    installed = set(listing.stdout.split())
    available = [code for code in lang.split("+") if code in installed]
    if not available:
        raise RuntimeError(f"Tesseract has none of the languages {lang}")
    return "+".join(available)

class Picture:
    """The picture of a page, straight and evenly lit, because Tesseract reads tilt and shadows badly."""

    def __init__(self, page, dpi):
        self.dpi = dpi = int(min(dpi, MAX_SIDE * 72 / max(page.rect.width, page.rect.height)))
        pixels = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
        image = np.frombuffer(pixels.samples, np.uint8).reshape(pixels.height, pixels.width, 3)[..., ::-1].copy()
        gray = cv2.cvtColor(even_light(image), cv2.COLOR_BGR2GRAY)
        # From the straight picture to the page, both in points
        angle, self.back = skew_of(gray), pymupdf.Matrix(1, 1)
        if 0.2 < abs(angle) < 0.95 * MAX_SKEW:
            turn = cv2.getRotationMatrix2D((pixels.width / 2, pixels.height / 2), angle, 1)
            gray = cv2.warpAffine(gray, turn, (pixels.width, pixels.height), flags=cv2.INTER_CUBIC,
                                  borderValue=int(np.median(gray[::9, ::9])))
            (a, c, e), (b, d, f) = turn
            self.back = ~pymupdf.Matrix(a, b, c, d, e * 72 / dpi, f * 72 / dpi)
        self.gray = gray


def read(picture, lang, look_first):
    """
    (lines, how sure Tesseract is in percent, how far the page has to be turned to be upright). Needs only the picture,
    so it can run beside the work on other pages.
    """
    with tempfile.TemporaryDirectory() as folder:
        turn = look_at(picture.gray, folder)[0] if look_first else 0
        if turn:
            return [], 0, turn
        lines, sure = recognize(picture.gray, lang, picture.dpi, folder)
        if sure < SURE and not look_first:
            turn = look_at(picture.gray, folder)[0]
        return lines, sure, turn


def recognize(gray, lang, dpi, folder):
    """The lines as (slope, size, [(x0, x1, baseline, text)]) in points, and how sure Tesseract is."""
    cv2.imwrite(os.path.join(folder, "page.png"), gray, [cv2.IMWRITE_PNG_COMPRESSION, 1])
    subprocess.run(["tesseract", "page.png", "page", "-l", lang, "--dpi", str(dpi), "hocr"], cwd=folder,
                   env={**os.environ, "OMP_THREAD_LIMIT": "1"}, capture_output=True, check=True)
    found = etree.parse(os.path.join(folder, "page.hocr"), etree.HTMLParser(encoding="utf-8"))
    point = 72 / dpi
    lines, letters, sure = [], 0, 0
    for element in found.iterfind(".//span"):
        if element.get("class") not in LINES:
            continue
        title = element.get("title")
        left, top, right, bottom = numbers("bbox", title)
        # Lines that run up or down are read without an error, but would end up in the wrong places
        upright = "textangle" not in title and (bottom - top < 1.5 * (right - left) or len(element) < 2)
        slope, offset = numbers("baseline", title) or (0, 0)
        size = (numbers("x_size", title) or [0])[0]
        words = []
        for word in element.iterfind(".//span[@class='ocrx_word']"):
            text = "".join(word.itertext()).strip()
            x0, y0, x1, y1 = numbers("bbox", word.get("title"))
            if text and x1 > x0:
                size = size or y1 - y0
                letters += len(text)
                sure += upright and len(text) * numbers("x_wconf", word.get("title"))[0]
                words.append((x0 * point, x1 * point, (bottom + offset + slope * (x0 - left)) * point, text))
        if words:
            lines.append((slope, max(size * point, 1), words))
    return joined(lines), sure / max(letters, 1)


def numbers(name, title):
    found = re.search(rf"(?:^|; ?){name} ([-\d. ]+)", title)
    return [float(value) for value in found[1].split()] if found else None


def joined(lines):
    """Japanese lines often come in parts. Parts that follow each other at the same height are one line."""
    result = []
    for slope, size, words in lines:
        if result:
            _, size_before, before = result[-1]
            gap, tall = words[0][0] - before[-1][1], max(size, size_before)
            level = abs(words[0][2] - before[-1][2]) < 0.4 * tall
            if level and -0.3 * tall < gap < 0.8 * tall and (WIDE.search(before[-1][3]) or WIDE.search(words[0][3])):
                before.extend(words)
                continue
        result.append((slope, size, list(words)))
    return result


def has_space(before, after, size):
    """
    Tesseract splits Japanese into words, but Japanese has no spaces between them. Its boxes are often too narrow, so
    only a gap of about two letters counts.
    """
    if WIDE.match(before[3][-1]) or WIDE.match(after[3][0]):
        return after[0] - before[1] > 1.8 * size
    return True


class TextLayer:
    """
    Invisible text with one font that has no shapes. Every word is stretched to its place in the picture and every
    space is really written, because apps that copy or search text otherwise guess spaces from the distances.
    """

    def __init__(self, doc):
        self.doc, self.codes, self.font = doc, {}, doc.get_new_xref()

    def show(self, text, start, width, baseline, size, back, matrix):
        """
        The operators for a piece of text of an exact width. In a tilted scan each word follows the slope, but stands
        level itself, because some apps break words that are tilted.
        """
        origin = pymupdf.Point(start, baseline) * back
        zero, one, up = (point * matrix for point in (origin, origin + (1, 0), origin + (0, -1)))
        codes = "".join(f"{self.codes.setdefault(letter, len(self.codes) + 1):04x}" for letter in text)
        stretch = 100 * max(width, 0.1) / (len(text) * GLYPH_WIDTH / 1000 * size)
        place = " ".join(f"{v:.4f}" for v in (*(one - zero), *(up - zero), *zero))
        return f"{stretch:.2f} Tz {place} Tm <{codes}> Tj"

    def write(self, page, lines, back):
        matrix = page.derotation_matrix * page.transformation_matrix
        parts = []
        for slope, size, words in lines:
            parts.append(f"/{FONT} {size:.2f} Tf")
            for word, after in zip(words, [*words[1:], None]):
                x0, x1, baseline, text = word
                space = after is not None and has_space(word, after, size)
                if after is not None and not space and after[0] > x0:
                    x1 = after[0]
                parts.append(self.show(text, x0, x1 - x0, baseline, size, back, matrix))
                if space:
                    end = baseline + slope * (x1 - x0)
                    parts.append(self.show(" ", x1, after[0] - x1, end, size, back, matrix))
        if parts:
            page.wrap_contents()
            stream = self.doc.get_new_xref()
            self.doc.update_object(stream, "<<>>")
            self.doc.update_stream(stream, "\n".join(["q BT 3 Tr", *parts, "ET Q"]).encode())
            contents = [*page.get_contents(), stream]
            self.doc.xref_set_key(page.xref, "Contents", "[" + " ".join(f"{xref} 0 R" for xref in contents) + "]")
            self.add_font_to(page)

    def add_font_to(self, page):
        xref = page.xref
        while self.doc.xref_get_key(xref, "Resources")[0] == "null":
            kind, parent = self.doc.xref_get_key(xref, "Parent")
            if kind != "xref":
                xref = page.xref
                break
            xref = int(parent.split()[0])
        path = ""
        for key in ("Resources", "Font"):
            path = f"{path}/{key}".lstrip("/")
            kind, value = self.doc.xref_get_key(xref, path)
            if kind == "xref":
                xref, path = int(value.split()[0]), ""
        self.doc.xref_set_key(xref, f"{path}/{FONT}".lstrip("/"), f"{self.font} 0 R")

    def finish(self):
        """Write the font, when all letters in use are known."""
        doc = self.doc
        file, places, letters, descriptor, descendant = (doc.get_new_xref() for _ in range(5))
        data = base64.b64decode(GLYPHLESS)
        for xref, content, extra in (
            (file, data, f"/Length1 {len(data)}"),
            (places, b"\0\0" + b"\0\1" * len(self.codes), ""),
            (letters, self.unicode_map(), ""),
        ):
            doc.update_object(xref, f"<<{extra}>>")
            doc.update_stream(xref, content)
        doc.update_object(descriptor, f"<</Type/FontDescriptor/FontName/GlyphLessFont/Flags 5/FontBBox[0 0 {GLYPH_WIDTH} 1000]"
                          f"/ItalicAngle 0/Ascent 1000/Descent -1/CapHeight 1000/StemV 80/FontFile2 {file} 0 R>>")
        doc.update_object(descendant, "<</Type/Font/Subtype/CIDFontType2/BaseFont/GlyphLessFont"
                          "/CIDSystemInfo<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>"
                          f"/DW {GLYPH_WIDTH}/CIDToGIDMap {places} 0 R/FontDescriptor {descriptor} 0 R>>")
        doc.update_object(self.font, "<</Type/Font/Subtype/Type0/BaseFont/GlyphLessFont/Encoding/Identity-H"
                          f"/DescendantFonts[{descendant} 0 R]/ToUnicode {letters} 0 R>>")

    def unicode_map(self):
        pairs = [f"<{code:04x}> <{letter.encode('utf-16-be').hex()}>" for letter, code in self.codes.items()]
        blocks = [pairs[start:start + 100] for start in range(0, len(pairs), 100)]
        return "\n".join([
            "/CIDInit /ProcSet findresource begin 12 dict begin begincmap",
            "/CIDSystemInfo <</Registry (Adobe) /Ordering (UCS) /Supplement 0>> def",
            "/CMapName /Adobe-Identity-UCS def /CMapType 2 def",
            "1 begincodespacerange <0000> <ffff> endcodespacerange",
            *(f"{len(block)} beginbfchar\n" + "\n".join(block) + "\nendbfchar" for block in blocks),
            "endcmap CMapName currentdict /CMap defineresource pop end end",
        ]).encode()


def needs_reading(page):
    """
    A page with hardly any text, or a scan with only a stamp of the scanner on it. Many office scanners write their own
    invisible text over the whole page, and such a page is ready.
    """
    if len(page.get_text().strip()) <= 100:
        return True
    covered = sum(abs(pymupdf.Rect(i["bbox"]) & page.rect) for i in page.get_image_info())
    return covered >= MIN_SCAN * abs(page.rect) and not any(span["type"] == 3 for span in page.get_texttrace())


def without_known(page, lines, back):
    """Leave out the words that the page already has as text, so that nobody finds or copies them twice."""
    known = [pymupdf.Rect(word[:4]) * page.rotation_matrix for word in page.get_text("words")]
    if not known:
        return lines
    result, left_out, total = [], 0, 0
    for slope, size, words in lines:
        new = [w for w in words
               if not any(box.contains(pymupdf.Point((w[0] + w[1]) / 2, w[2] - 0.3 * size) * back) for box in known)]
        total += len(words)
        left_out += len(words) - len(new)
        if new:
            result.append((slope, size, new))
    # A digital page over a background picture: the few words left are badly read copies of its own
    return [] if left_out > total / 2 else result


def add_text_layer(doc, lang="ind+eng", dpi=300, seconds=None):
    """Add invisible text to scanned pages, and return the number of pages that needed it and the number of words."""
    lang = installed_languages(lang)
    layer, words_total, look_first, done = TextLayer(doc), 0, False, 0
    waiting = [page.number for page in doc if needs_reading(page)]
    total, end, running = len(waiting), time.monotonic() + (seconds or 1e9), deque()
    # PyMuPDF works on one page at a time, but Tesseract, which takes nearly all of the time, reads several
    with ThreadPoolExecutor(AT_ONCE) as readers:
        while waiting or running:
            if waiting and len(running) < AT_ONCE:
                number = waiting.pop(0)
                picture = Picture(doc[number], dpi)
                running.append((number, picture.back, 0, None, readers.submit(read, picture, lang, look_first)))
                continue
            if time.monotonic() > end:
                part = max(done, 1)
                readers.shutdown(wait=False, cancel_futures=True)
                raise UserError(
                    "scan_too_slow", f"Membaca halaman scan di PDF ini terlalu lama. Pisahkan dulu PDF-nya, misalnya per {part} "
                    "halaman, lalu proses per bagian.", limit=part)
            number, back, turned, before, reading = running.popleft()
            lines, sure, turn = reading.result()
            page = doc[number]
            if turn and not turned:
                # The next pages of this file probably lie the same way
                look_first = True
                page.set_rotation((page.rotation + turn) % 360)
                picture = Picture(page, dpi)
                running.appendleft((number, picture.back, turn, (lines, sure, back), readers.submit(read, picture, lang, False)))
                continue
            if turned and before[1] >= sure:
                lines, _, back = before
                page.set_rotation((page.rotation - turned) % 360)
            lines = without_known(page, lines, back)
            layer.write(page, lines, back)
            done += 1
            words_total += sum(len(words) for _, _, words in lines)
    layer.finish()
    return total, words_total


def ocr_pdf(input_path, output_path, lang="ind+eng", dpi=300):
    with pymupdf.open(input_path) as doc:
        pages, words = add_text_layer(doc, lang, dpi, SECONDS)
        if not pages:
            raise UserError("already_searchable", "Teks di PDF ini sudah bisa dicari dan disalin, jadi tidak perlu diproses.")
        if not words:
            raise UserError(
                "scan_unreadable",
                "Tulisan di hasil scan ini tidak terbaca. Pindai ulang dengan 300 dpi, tegak dan cukup terang, lalu coba lagi.")
        doc.save(output_path, deflate=True, garbage=3)
    return words


def main():
    parser = argparse.ArgumentParser(description="Makes the text of a scanned PDF searchable")
    parser.add_argument("input", help="Path to input PDF")
    parser.add_argument("output", help="Path to output PDF")
    parser.add_argument("--lang", default="ind+eng", help="Languages for Tesseract")
    parser.add_argument("--dpi", type=int, default=300)
    args = parser.parse_args()
    ocr_pdf(args.input, args.output, lang=args.lang, dpi=args.dpi)
    print("SUCCESS")


if __name__ == "__main__":
    run(main)
