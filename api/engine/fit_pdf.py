"""Make a PDF fit in a number of bytes by giving its pictures exactly the room that the rest leaves."""
import io

import cv2
import numpy as np
import pymupdf
from PIL import Image

import drawings
import shared_fonts

SHARPEST = 150  # Dots per inch
READABLE = 80  # Below this, small print on a coloured scan can hardly be read
SOFT = 72  # Below this, a photo beside real text looks soft
LEGIBLE = 60  # Below this, ordinary text in a picture can hardly be read
COARSEST = 18
STEPS = 36
SMALL = 1500  # Bytes. Making a picture like this smaller wins nothing
LARGEST = 40_000_000  # Bytes of a sharper file that is worth sending along
ROOM = 600  # Bytes for what changes in the file when its pictures do

MONO = (200, 170, 150, 130, 115, 100)  # Dots per inch for black and white, where letters need far fewer bytes

FITS, SOFTER, BLACK_AND_WHITE, PICTURES, OVER = "fits", "softer", "mono", "pictures", "over"
UNREADABLE = "unreadable"  # It fits, but only as pictures whose text can hardly be read


def seen_share(page):
    """How much of its size a page is seen at. Slides are often 20 inches wide, and nobody looks at them that large."""
    longest = max(page.rect.width, page.rect.height) / 72
    return max(2 / 3, 13.33 / longest) if longest > 17 else 1


def limit_of(target_kb):
    """The bytes that fit whether a site counts 1000 or 1024 in a KB."""
    return target_kb // 1024 * 1_000_000 if target_kb % 1024 == 0 else target_kb * 1000


def setting(step):
    """(dots per inch, JPEG quality) of a step, sharpest first."""
    dpi = SHARPEST * (COARSEST / SHARPEST) ** (step / (STEPS - 1))
    return dpi, round(min(75, max(24, 24 + (dpi - 60) * 0.55)))


def jpeg(picture, quality):
    data = io.BytesIO()
    picture.save(data, "JPEG", quality=quality, optimize=True, progressive=True)
    return data.getvalue()


def first_that_fits(size_at, room):
    """The sharpest step whose size is within the room, or None."""
    low, high = 0, STEPS
    while low < high:
        middle = (low + high) // 2
        if size_at(middle) <= room:
            high = middle
        else:
            low = middle + 1
    return low if low < STEPS else None


class Picture:
    """A picture in the file, or the soft edge of one, which can belong to several pictures."""

    def __init__(self, doc, xref, inches, is_mask):
        self.xref, self.inches, self.is_mask = xref, inches, is_mask
        self.stored = len(doc.xref_stream_raw(xref) or b"")
        pixmap = pymupdf.Pixmap(doc, xref)
        if pixmap.alpha:
            pixmap = pymupdf.Pixmap(pixmap, 0)
        if pixmap.colorspace and pixmap.colorspace.n > 3:
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
        self.image = Image.frombytes("L" if pixmap.n == 1 else "RGB", (pixmap.width, pixmap.height), pixmap.samples)
        self.image.thumbnail(self.size(SHARPEST), Image.LANCZOS)
        self.made = {}

    def size(self, dpi):
        share = min(1, dpi * self.inches[0] / self.image.width, dpi * self.inches[1] / self.image.height)
        return max(1, round(self.image.width * share)), max(1, round(self.image.height * share))

    def at(self, step):
        """The picture as it is stored, or None when that would not be smaller."""
        if step not in self.made:
            dpi, quality = setting(step)
            data = jpeg(self.image.resize(self.size(dpi), Image.LANCZOS), max(quality, 40) if self.is_mask else quality)
            self.made[step] = data if len(data) < self.stored else None
        return self.made[step]

    def bytes_at(self, step):
        return len(self.at(step) or b"") or self.stored

    def store(self, doc, step):
        # Colours mixed with a background beforehand need an edge of exactly the same size
        doc.xref_set_key(self.xref, "Matte", "null")
        data = self.at(step)
        if data is None:
            return
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
        doc.update_stream(self.xref, data, compress=0)
        for key, value in (("Width", width), ("Height", height), ("BitsPerComponent", 8), ("Filter", "/DCTDecode"),
                           ("ColorSpace", "/DeviceGray" if self.image.mode == "L" else "/DeviceRGB"),
                           ("DecodeParms", "null"), ("Decode", "null"), ("Interpolate", "true")):
            doc.xref_set_key(self.xref, key, str(value))


def pictures_of(doc):
    """The pictures that can be made smaller, with the largest size each is shown at."""
    shown, masks, edges = {}, {}, {}

    def show(sizes, xref, inches):
        before = sizes.get(xref, (0, 0))
        sizes[xref] = max(before[0], inches[0]), max(before[1], inches[1])

    for page in doc:
        share = seen_share(page)
        for image in page.get_images(full=True):
            masks[image[0]] = image[1]
        for info in page.get_image_info(xrefs=True):
            a, b, c, d = info["transform"][:4]
            inches = ((a * a + b * b) ** 0.5 / 72 * share, (c * c + d * d) ** 0.5 / 72 * share)
            show(shown, info["xref"], inches)
            if masks.get(info["xref"]):
                show(edges, masks[info["xref"]], inches)
    found = []
    for xref, inches, is_mask in [(*item, False) for item in shown.items()] + [(*item, True) for item in edges.items()]:
        # A stencil has no colours of its own, and colours that mean "nothing here" do not survive JPEG
        if not xref or min(inches) <= 0 or doc.xref_get_key(xref, "ImageMask")[1] == "true" \
                or doc.xref_get_key(xref, "Mask")[0] == "array":
            continue
        if len(doc.xref_stream_raw(xref) or b"") > SMALL:
            try:
                found.append(Picture(doc, xref, inches, is_mask))
            except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
                continue
    return found


def packed(doc):
    return doc.tobytes(garbage=3, deflate=True, use_objstms=1)


class SmallerPictures:
    """A file whose pictures can be stored at any step, with all text as it is."""

    def __init__(self, source):
        with pymupdf.open(stream=source, filetype="pdf") as doc:
            self.source = packed(doc)  # This gives the objects new numbers
        with pymupdf.open(stream=self.source, filetype="pdf") as doc:
            self.pictures = pictures_of(doc)
        self.rest = len(self.source) - sum(p.stored for p in self.pictures)

    def at(self, step):
        with pymupdf.open(stream=self.source, filetype="pdf") as doc:
            for picture in self.pictures:
                picture.store(doc, step)
            return packed(doc)

    def within(self, limit):
        """(file, dots per inch), or (smallest file, None)."""
        step = first_that_fits(lambda n: sum(p.bytes_at(n) for p in self.pictures), limit - self.rest - ROOM)
        result = self.at(STEPS - 1 if step is None else step)
        return result, setting(step)[0] if step is not None and len(result) <= limit else None


def as_pictures(source, limit):
    """(file, dots per inch) with every page drawn as one picture, or (smallest file, None)."""
    with pymupdf.open(stream=source, filetype="pdf") as doc:
        drawn = {}

        def draw(step):
            if step not in drawn:
                dpi, quality = setting(step)
                pages, size = [], 0
                for page in doc:
                    pixmap = page.get_pixmap(dpi=max(1, round(dpi * seen_share(page))), alpha=False)
                    pages.append(jpeg(Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples), quality))
                    size += len(pages[-1]) + 260
                    if size > limit and step < STEPS - 1:
                        break
                drawn[step] = pages, size
            return drawn[step][1]

        step = first_that_fits(draw, limit - ROOM)
        fits = step is not None
        if not fits:
            step = STEPS - 1
            draw(step)
        with pymupdf.open() as result:
            for page, picture in zip(doc, drawn[step][0]):
                result.new_page(width=page.rect.width, height=page.rect.height).insert_image(pymupdf.Rect(0, 0, page.rect.width, page.rect.height), stream=picture)
            data = packed(result)
        return data, setting(step)[0] if fits and len(data) <= limit else None


def is_paper(page):
    """Whether a page is mostly light and without colour, as opposed to a photo or a slide."""
    pixmap = page.get_pixmap(dpi=36, colorspace=pymupdf.csRGB, alpha=False)
    colours = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width, 3)
    brightest = colours.max(axis=2)
    light = np.percentile(brightest, 90)
    # Without its thin strokes a written page is an empty sheet, and a photo still has its dark parts
    sheet = cv2.morphologyEx(brightest, cv2.MORPH_CLOSE, np.ones((13, 13), np.uint8))
    # Yellowed paper differs by up to 40, and a stamp covers little
    coloured = brightest.astype(int) - colours.min(axis=2) > 48
    return light > 140 and np.mean(sheet < light * 0.7) < 0.04 and np.mean(coloured) < 0.1


def fax(gray, dpi, inches):
    """(data, width, height) of a page in black and white."""
    size = max(1, round(inches[0] * dpi)), max(1, round(inches[1] * dpi))
    gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA if size[0] < gray.shape[1] else cv2.INTER_CUBIC)
    around = max(15, round(dpi / 5)) | 1
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, around, 18)
    data = io.BytesIO()
    Image.fromarray(ink).convert("1").save(data, "TIFF", compression="group4", tiffinfo={278: size[1]})
    with Image.open(data) as image:
        start, length = image.tag_v2[273][0], image.tag_v2[279][0]
        white_is_zero = image.tag_v2[262] == 0
    return data.getvalue()[start:start + length], *size, white_is_zero


def in_black_and_white(source, limit):
    """A scan of paper in black and white, as sharp as fits, or None."""
    with pymupdf.open(stream=source, filetype="pdf") as doc:
        if limit < 5000 * len(doc):  # Even a page with little text takes more
            return None
        if not all(is_paper(page) for page in doc):
            return None
        pages = []
        for page in doc:
            pixmap = page.get_pixmap(dpi=MONO[0], colorspace=pymupdf.csGRAY, alpha=False)
            gray = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width)
            # Compressed, because a hundred of these would not fit in the memory
            pages.append((cv2.imencode(".png", gray)[1], (page.rect.width / 72, page.rect.height / 72)))
    for dpi in MONO:
        made, size = [], 0
        for picture, inches in pages:
            made.append(fax(cv2.imdecode(picture, cv2.IMREAD_GRAYSCALE), dpi, inches))
            size += len(made[-1][0]) + 400
            if size > limit:
                break
        if size > limit:
            continue
        with pymupdf.open() as result:
            for number, ((data, width, height, white_is_zero), (_, inches)) in enumerate(zip(made, pages), 1):
                page = result.new_page(width=inches[0] * 72, height=inches[1] * 72)
                # Equal pictures are stored once, and then two pages would show the same scan
                place = pymupdf.Pixmap(pymupdf.csGRAY, (0, 0, number, 1), 0)
                place.clear_with(255)
                xref = page.insert_image(page.rect, pixmap=place, keep_proportion=False)
                result.update_stream(xref, data, compress=0)
                for key, value in (("Width", width), ("Height", height), ("BitsPerComponent", 1),
                                   ("ColorSpace", "/DeviceGray"), ("Filter", "/CCITTFaxDecode"),
                                   ("DecodeParms", f"<</K -1/Columns {width}/Rows {height}"
                                                   f"/BlackIs1 {'false' if white_is_zero else 'true'}>>")):
                    result.xref_set_key(xref, key, str(value))
            data = packed(result)
        if len(data) <= limit:
            return data
    return None


def is_scan(doc):
    """Whether most pages are one picture, so that reading them depends on how sharp it is."""
    scans = 0
    for page in doc:
        area = abs(page.rect.width * page.rect.height)
        covered = any(abs(pymupdf.Rect(i["bbox"]) & page.rect) > 0.6 * area for i in page.get_image_info())
        written = any(span["alpha"] for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])
                      for span in line["spans"] if span["text"].strip())
        scans += covered and not written
    return scans * 2 > len(doc)


class Fitted:
    """What came out: the file, how it fits, and larger files that lost less.

    clear is the smallest file whose pictures and scanned text are still clear, sharpest is ordinary compression, and
    parts is how many files of the wanted size the clear one would take, or 0 when that makes no sense.
    """

    def __init__(self, file, how, clear=None, sharpest=None, parts=0):
        self.file, self.how, self.clear, self.sharpest, self.parts = file, how, clear, sharpest, parts


def lighter(basic):
    """(the file with heavy line work as pictures and equal letter shapes stored once, whether line work changed)."""
    with pymupdf.open(stream=basic, filetype="pdf") as doc:
        changed = drawings.flatten(doc, lambda page: SHARPEST * seen_share(page))
        source = packed(doc) if changed else basic
    return shared_fonts.share(source), changed


def has_few_words(source):
    """Whether a file holds so little text that its line work may well be the letters."""
    with pymupdf.open(stream=source, filetype="pdf") as doc:
        return sum(len(page.get_text().split()) for page in doc) < 5 * len(doc)


def fit(basic, limit):
    """What the file becomes, from the file after ordinary compression."""
    if len(basic) <= limit:
        return Fitted(basic, FITS)
    with pymupdf.open(stream=basic, filetype="pdf") as doc:
        scan, count = is_scan(doc), len(doc)
        clear = READABLE if scan else SOFT
        if doc.is_form_pdf:  # Ordinary compression leaves the fonts of a form whole
            try:
                doc.subset_fonts()
                basic = min(basic, packed(doc), key=len)
            except Exception:
                pass
    smaller = SmallerPictures(basic)
    small, dpi = smaller.within(limit)
    if dpi and dpi >= clear:
        return Fitted(small, FITS)
    drawn = []
    try:
        light, drawn = lighter(basic)
        if len(light) < len(basic):
            smaller = SmallerPictures(light)
            small, dpi = smaller.within(limit)
    except Exception as ex:
        print(f"[WARNING] Drawings and fonts stay as they are: {ex}")
        drawn = []
    if dpi and dpi >= clear:
        return Fitted(small, SOFTER if drawn else FITS, None, basic if drawn else None)
    middle = smaller.at(next(step for step in reversed(range(STEPS)) if setting(step)[0] >= clear))
    sharpest = basic if len(basic) > 1.3 * len(middle) and len(basic) <= LARGEST else None
    if dpi and len(middle) < 1.2 * len(small):  # Nobody needs to choose between these two
        middle = None
    parts = -(-len(middle or b"") * 10 // (limit * 9))
    parts = parts if 1 < parts <= count else 0

    def result(file, how):
        return Fitted(file, how, middle, sharpest, parts)
    mono = in_black_and_white(basic, limit) if scan else None
    if mono:
        return result(mono, BLACK_AND_WHITE)
    if dpi:
        hard = dpi < LEGIBLE and (scan or (drawn and has_few_words(basic)))
        return result(small, UNREADABLE if hard else SOFTER)
    pictures, dpi = as_pictures(basic, limit)
    if dpi:
        return result(pictures, PICTURES if dpi >= LEGIBLE else UNREADABLE)
    # Nothing fits, so what counts is that it can be read
    if scan:
        return Fitted(middle, OVER, None, sharpest, parts)
    return result(small, OVER) if len(middle) > len(small) * 1.1 else Fitted(small, OVER, None, sharpest, parts)
