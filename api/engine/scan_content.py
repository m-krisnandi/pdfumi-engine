"""
Reads a scanned page the way page_content reads a digital one: pieces of text, ruling lines and filled areas. The page
is straightened, the lines and colours are found in the image, and Tesseract reads the text without them.
"""
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from html import unescape

import cv2
import numpy as np
import pymupdf

from page_content import Fill, Line, Picture, Piece, Style, split_at_gaps
from user_error import UserError

DPI = 300
PT = 72 / DPI  # Points in a pixel
MAX_SIDE = 5200
MIN_SCAN = 0.5  # Part of the page that the picture of a scan covers
FEW_LETTERS = 25
# Percent. Tesseract is nearly always right above the first, and guesses below the second.
SURE, GUESS = 75, 30
READABLE = 58
MAX_SKEW = 6
SECONDS = 32
MAX_SCANNED = 10
ALL_SECONDS = 80  # After this no further page is read, because the API stops the whole conversion later
MARGIN = 14
UNREAD = "[?]"
WIDE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
NUMBER_LIKE = re.compile(r"^[(\-]?(Rp\.?)?[\dOoIl|SB.,:/%-]*\)?$")
LOOKALIKES = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1", "S": "5", "B": "8"})
LATIN, JAPANESE = "eng+ind", "jpn+eng"

AT_ONCE = 2
# Tesseract reads two pages at once, but only one page at a time is a large picture in memory
WORK = threading.Lock()


class Unreadable(Exception):
    """The picture is too poor to read."""


class Scan:
    def __init__(self, pieces, across, down, fills, rect, pictures=()):
        self.pieces, self.across, self.down, self.fills, self.rect = pieces, across, down, fills, rect
        self.pictures = pictures

    def enlarged(self, zoom):
        """The same page with everything larger."""
        if zoom == 1:
            return self
        pieces = [Piece([(c[0] * zoom, c[1] * zoom, c[2], c[3]._replace(size=round(c[3].size * zoom * 2) / 2)) for c in p.chars],
                        p.y0 * zoom, p.y1 * zoom, p.base * zoom, p.size * zoom, p.turn) for p in self.pieces]
        across, down = ([l._replace(at=l.at * zoom, start=l.start * zoom, end=l.end * zoom) for l in lines]
                        for lines in (self.across, self.down))
        fills = [Fill(*(v * zoom for v in f[:4]), f.color) for f in self.fills]
        pictures = [Picture(*(v * zoom for v in p[:4]), p.data) for p in self.pictures]
        return Scan(pieces, across, down, fills, self.rect * zoom, pictures)


INVISIBLE = 3  # How PDF calls text that is not drawn


def is_scan(page, searchable=False):
    """
    Whether the page is one large picture with no text, or hardly any, on it. With `searchable`, a scan that got a layer
    of invisible text is one too.
    """
    text = "".join(chr(c[0]) for span in page.get_texttrace() if span["type"] != INVISIBLE for c in span["chars"]) \
        if searchable else page.get_text()
    if len(re.sub(r"\s", "", text)) > FEW_LETTERS:
        return False
    area = page.rect.width * page.rect.height
    covered = sum(abs(pymupdf.Rect(i["bbox"]) & page.rect) for i in page.get_image_info())
    return covered >= MIN_SCAN * area


def read_scans(doc, read=None, searchable=False):
    """
    {page number: what was read, or None for a picture that cannot be read} for the scanned pages of the document.
    """
    numbers = [number for number, page in enumerate(doc) if is_scan(page, searchable)]
    if len(numbers) > MAX_SCANNED:
        raise UserError(
            "too_many_scans", f"PDF ini punya {len(numbers)} halaman hasil scan. Sekali konversi bisa membaca paling banyak {MAX_SCANNED} "
            "halaman scan, jadi pisahkan dulu PDF-nya.", pages=len(numbers), limit=MAX_SCANNED)
    end = time.monotonic() + ALL_SECONDS
    scans = {}

    def read_one(number):
        with WORK:
            if time.monotonic() > end:
                return
            try:
                scans[number] = (read or read_page)(doc[number])
            except (Unreadable, subprocess.TimeoutExpired):
                scans[number] = None

    with ThreadPoolExecutor(AT_ONCE) as readers:
        list(readers.map(read_one, numbers))
    if len(scans) < len(numbers):
        fitting = max(len(scans) // 2, 1)
        raise UserError(
            "scan_too_slow", f"Membaca halaman scan di PDF ini terlalu lama. Pisahkan dulu PDF-nya, misalnya per {fitting} "
            "halaman, lalu konversi per bagian.", limit=fitting)
    return scans


def render(page):
    dpi = min(DPI, MAX_SIDE * 72 / max(page.rect.width, page.rect.height))
    pixels = page.get_pixmap(dpi=int(dpi), colorspace=pymupdf.csRGB, alpha=False)
    image = np.frombuffer(pixels.samples, np.uint8).reshape(pixels.height, pixels.width, 3)[..., ::-1].copy()
    return image, 72 / int(dpi)


def tesseract(arguments, folder, seconds=SECONDS):
    shared = WORK.locked()
    if shared:
        WORK.release()
    try:
        done = subprocess.run(["tesseract", *arguments], cwd=folder, capture_output=True, timeout=seconds,
                              env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    finally:
        if shared:
            WORK.acquire()
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


def look_at(gray, folder):
    """(how far the page is turned, whether it is Japanese)."""
    small = cv2.resize(gray, None, fx=0.6, fy=0.6, interpolation=cv2.INTER_AREA)
    cv2.imwrite(os.path.join(folder, "look.png"), small)
    text = tesseract(["look.png", "-", "--psm", "0", "--dpi", "180"], folder)
    turn, sure = re.search(r"Rotate: (\d+)", text), re.search(r"Orientation confidence: ([\d.]+)", text)
    script = re.search(r"Script: (\w+)", text)
    turned = int(turn[1]) if turn and sure and float(sure[1]) > 4 else 0
    return turned, bool(script and script[1] in ("Japanese", "Han", "Hiragana", "Katakana"))


def skew_of(gray):
    """The angle at which the lines of text and of tables are level."""
    scale = 1000 / max(gray.shape)
    small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ink = cv2.morphologyEx(small, cv2.MORPH_BLACKHAT, np.ones((9, 9), np.uint8))
    ink = np.where(ink > max(20, ink.max() * 0.25), 255, 0).astype(np.uint8)
    high, wide = ink.shape

    def sharpness(angle):
        turned = cv2.warpAffine(ink, cv2.getRotationMatrix2D((wide / 2, high / 2), angle, 1), (wide, high))
        rows = turned.sum(axis=1, dtype=np.float64)
        return ((rows[1:] - rows[:-1]) ** 2).sum()

    best, step = 0.0, 0.5
    choices = np.arange(-MAX_SKEW, MAX_SKEW + 0.1, step)
    while step > 0.02:
        best = max(choices, key=sharpness)
        step /= 4
        choices = np.arange(best - 4 * step, best + 4.1 * step, step)
    return float(best)


def straighten(image, angle):
    if abs(angle) < 0.04:
        return image
    high, wide = image.shape[:2]
    edge = [int(v) for v in np.median(image.reshape(-1, 3)[::97], axis=0)]
    return cv2.warpAffine(image, cv2.getRotationMatrix2D((wide / 2, high / 2), angle, 1), (wide, high),
                          flags=cv2.INTER_CUBIC, borderValue=edge)


def even_light(image):
    """Take shadows and the colour of the paper out, but keep areas of colour."""
    small = cv2.resize(image, None, fx=0.1, fy=0.1, interpolation=cv2.INTER_AREA)
    flat = cv2.medianBlur(cv2.dilate(small, np.ones((5, 5), np.uint8)), 5).astype(np.float32)
    high, wide = flat.shape[:2]
    # The paper is what is bright and nearly without colour; a smooth surface through it shows the light
    light = flat.min(axis=2)
    paper = (light > np.percentile(light, 40) - 12) & (flat.max(axis=2) - light < 22)
    if paper.sum() < 0.15 * paper.size:
        return image
    y, x = np.mgrid[0:high, 0:wide].astype(np.float32)
    y, x = y / high - 0.5, x / wide - 0.5
    terms = np.stack([np.ones_like(x), x, y, x * y, x * x, y * y], axis=-1)
    for _ in range(4):
        fit = np.linalg.lstsq(terms[paper], flat[paper], rcond=None)[0]
        surface = terms @ fit
        off = np.abs(flat - surface).max(axis=2)
        kept = off < 14
        if kept.sum() < 0.15 * kept.size:
            break
        paper = kept
    surface = cv2.resize(np.clip(surface, 60, 255).astype(np.uint8), (image.shape[1], image.shape[0]))
    for part in strips(image):
        image[part] = np.clip(image[part] / surface[part].astype(np.float32) * 255, 0, 255).astype(np.uint8)
    return image


def strips(image):
    """Work on a few rows at a time, because a whole page in floating point needs hundreds of megabytes."""
    return (slice(top, top + 256) for top in range(0, image.shape[0], 256))


def find_lines(gray, along, scale):
    """
    Thin dark lines in one direction, as (at, start, end, width) in pixels, and a mask of them. Turning the image makes
    vertical lines horizontal.
    """
    if along == "down":
        gray = gray.T
    thick = max(int(3.4 / scale), 7)
    dark = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, np.ones((thick, 1), np.uint8))
    dark = cv2.GaussianBlur(dark, (9, 1), 0)
    ink = np.where(dark > 26, 255, 0).astype(np.uint8)
    raw = ink > 0
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, int(3 / scale)), np.uint8))
    long = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, int(17 / scale)), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(long, connectivity=8)
    lines, mask = [], np.zeros_like(long)
    for left, top, wide, high, size in stats[1:count]:
        if high > thick * 1.6 or wide < 20 / scale:
            continue
        part = long[top:top + high, left:left + wide] > 0
        rows = part.sum(axis=1)
        width = min(max(size / wide * 0.85, 1), thick)
        # The feet of a row of letters look like a line too, but letters stand on it
        beside, middle = int(width / 2) + 4, top + int((rows * np.arange(high)).sum() / rows.sum())
        inner = slice(left + 3, left + wide - 3)
        above, below = touched(gray, middle - beside, inner), touched(gray, middle + beside, inner)
        solid = raw[max(middle - 2, 0):middle + 3, inner].any(axis=0).mean()
        # Between letters there are gaps, but numbers may stand close to a long unbroken line
        long_enough = solid >= 0.985 and wide * scale > 60 or solid >= 0.93 and wide * scale > 110
        if solid < 0.4 or above + below > 0.1 and not long_enough:
            continue
        lines.append((top + float((rows * np.arange(high)).sum() / rows.sum()) + 0.5, left, left + wide, width))
        mask[top:top + high, left:left + wide] = long[top:top + high, left:left + wide]
    return lines, mask.T if along == "down" else mask


def touched(gray, row, columns):
    """The part of a row of pixels that is darker than its background."""
    if not 0 <= row < gray.shape[0]:
        return 0
    pixels = gray[row, columns]
    return (pixels < np.percentile(pixels, 85) - 45).mean()


def keep_rules(across, down, scale):
    """Leave out the strokes of large letters and single short marks: a ruling line is long or meets others."""
    slack = 4 / scale

    def meets(line, others):
        at, start, end, _ = line
        return sum(o[1] - slack <= at <= o[2] + slack and start - slack <= o[0] <= end + slack for o in others)

    def kept(lines, others):
        return [l for l in lines if meets(l, others) >= 2 or l[2] - l[1] > 110 / scale
                or meets(l, others) and l[2] - l[1] > 40 / scale]

    for _ in range(2):
        across, down = kept(across, down), kept(down, across)
    return across, down


def close_corners(lines, others, scale):
    """Stretch a line to the line that it nearly reaches."""
    result, slack = [], 5 / scale
    for at, start, end, width in lines:
        near = [o[0] for o in others if o[1] - slack <= at <= o[2] + slack]
        start = min((v for v in near if abs(v - start) < slack), default=start)
        end = max((v for v in near if abs(v - end) < slack), default=end)
        result.append((at, start, end, width))
    return result


def straight_edges(lines, scale):
    """Parts of one ruled line stand at slightly different places in a scan."""
    order, groups = sorted(range(len(lines)), key=lambda i: lines[i][0]), []
    for index in order:
        if groups and lines[index][0] - lines[groups[-1][-1]][0] <= 1.6 / scale:
            groups[-1].append(index)
        else:
            groups.append([index])
    result = list(lines)
    for group in groups:
        total = sum(lines[i][2] - lines[i][1] for i in group)
        at = sum(lines[i][0] * (lines[i][2] - lines[i][1]) for i in group) / total
        for i in group:
            result[i] = (at,) + tuple(lines[i][1:])
    return result


def find_cells(across, down, shape, scale):
    """The boxes between ruling lines, as (left, top, right, bottom) in pixels."""
    if len(across) < 2 or len(down) < 2:
        return []
    walls = np.zeros(shape, np.uint8)
    for at, start, end, _ in across:
        cv2.line(walls, (int(start), int(at)), (int(end), int(at)), 255, 3)
    for at, start, end, _ in down:
        cv2.line(walls, (int(at), int(start)), (int(at), int(end)), 255, 3)
    count, _, stats, _ = cv2.connectedComponentsWithStats(255 - walls, connectivity=4)
    cells = []
    for left, top, wide, high, size in stats[1:count]:
        if size > 0.93 * wide * high and wide * scale > 7 and high * scale > 6 and size < 0.6 * shape[0] * shape[1]:
            cells.append((left, top, left + wide, top + high))
    return cells if len(cells) > 3 else []


def fills_of_cells(cells, flat, fills):
    """Areas of colour that follow the cells, which is more exact than their own edges."""
    if not cells:
        return fills
    tones = []
    for left, top, right, bottom in cells:
        inner = flat[top // 4 + 2:max(bottom // 4 - 1, top // 4 + 3), left // 4 + 2:max(right // 4 - 1, left // 4 + 3)]
        tones.append(np.median(inner.reshape(-1, 3), axis=0)[::-1] if inner.size else np.full(3, 255.0))
    away = np.array([255 - t.min() for t in tones])
    # A poor scan has light spots all over; there only a clear colour counts
    uneven = np.std(away[away < 28]) > 2.2 if (away < 28).sum() > 5 else False
    result = [f for f in fills if not any(min(f[2], c[2]) > max(f[0], c[0]) and min(f[3], c[3]) > max(f[1], c[1]) for c in cells)]
    if uneven:
        result = [f for f in result if max(f[4]) - min(f[4]) > 12 or min(f[4]) < 215]
    for cell, tone, off in zip(cells, tones, away):
        clear = tone.max() - tone.min() > 12 or off > 35
        if off > 9 and (clear or not uneven):
            result.append((cell[0] - 2, cell[1] - 2, cell[2] + 2, cell[3] + 2, tuple(int(v) for v in tone)))
    return result


def without_ink(image, scale):
    """The page with only its areas of colour, at a quarter of the size, and where these have light letters."""
    small = cv2.resize(image, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
    size = max(int(7 / scale / 4) | 1, 3)
    closed = cv2.morphologyEx(small, cv2.MORPH_CLOSE, np.ones((size, size), np.uint8))
    light = np.zeros(small.shape[:2], bool)
    for area, letters in light_on_dark(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 1 / scale / 4):
        # Behind a letter is the colour that is around it
        known = (area & ~letters).astype(np.float32)
        reach = (int(12 / scale / 4) | 1,) * 2
        weight = cv2.blur(known, reach)
        around = cv2.blur(small * known[..., None], reach) / np.maximum(weight, 1e-3)[..., None]
        closed[area] = np.where((letters & (weight > 0))[..., None], around, small)[area]
        light |= area
    return cv2.medianBlur(closed, min(max(int(9 / scale / 4) | 1, 3), 15)), light


def light_on_dark(gray, point):
    """[(area, its letters)] for the dark areas with light letters, such as the head of a table. A point is in pixels."""
    result = []
    for limit in (130, 200):
        dark = (gray < limit).astype(np.uint8)
        # Letters are thin and closed in by the area. White cells between dark lines are closed in too, but not thin.
        count, labels, stats, _ = cv2.connectedComponentsWithStats(1 - dark, connectivity=4)
        deep = np.zeros(count)
        np.maximum.at(deep, labels.ravel(), cv2.distanceTransform(1 - dark, cv2.DIST_L2, 3).ravel())
        letter = (deep < 3.5 * point) & (stats[:, cv2.CC_STAT_HEIGHT] < 60 * point)
        letter[0] = False
        filled = (dark > 0) | letter[labels]
        # What is left without lines and dark letters
        size = max(int(8 * point), 3)
        solid = cv2.morphologyEx(filled.astype(np.uint8), cv2.MORPH_OPEN, np.ones((size, size), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(solid, connectivity=4)
        for label in range(1, count):
            left, top, wide, high, _ = stats[label]
            if wide < 14 * point:
                continue
            place = slice(top, top + high), slice(left, left + wide)
            own, tones = labels[place] == label, gray[place]
            ground = np.median(tones[own])
            letters = own & (tones > ground + 22)
            if any((area[place] & own).any() for area, _ in result) or (own & (tones > ground + 45)).sum() <= (own & (tones < ground - 45)).sum():
                continue
            area, marks = np.zeros(gray.shape, bool), np.zeros(gray.shape, bool)
            area[place], marks[place] = own, cv2.dilate(letters.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
            result.append((area, marks & area))
    return result


def edges_of(light, gray, lines, others, mask, along, scale):
    """
    Between a dark head and the white row under it a scan has no thin dark line, only an edge. In a table, where other
    lines end at it, that edge is a ruling line, and what the scan left of it goes into the mask.
    """
    if along == "down":
        light, gray, mask = light.T, gray.T, mask.T
    lines, slack = list(lines), 4 / scale
    count, _, stats, _ = cv2.connectedComponentsWithStats(light.astype(np.uint8), connectivity=4)
    for left, top, wide, high, _ in stats[1:count] * 4:
        for edge, down in ((top, 1), (top + high, -1)):
            inner = slice(max(left, 0) + 8, left + wide - 8)
            first = max(edge - 14, 0)
            rows = np.median(gray[first:edge + 15, inner], axis=1) if wide > 40 else []
            if len(rows) < 5:
                continue
            steps = (rows[:-2].astype(float) - rows[2:]) * down
            at = first + 1.5 + int(steps.argmax())
            met = [o[0] for o in others if o[1] - slack <= at <= o[2] + slack and left - slack <= o[0] <= left + wide + slack]
            near = [l for l in lines if abs(l[0] - at) < slack and l[1] < left + wide and l[2] > left]
            covered = max([min(l[2], left + wide) - max(l[1], left) for l in near], default=0)
            if steps.max() < 50 or len(met) < 2 or covered > 0.97 * wide:
                continue
            start, end = min([left] + [l[1] for l in near]), max([left + wide] + [l[2] for l in near])
            width = float(np.median([l[3] for l in lines])) if lines else 2.0
            mask[int(at) - 4:int(at) + 5, int(start):int(end)] = 255
            lines = [l for l in lines if l not in near] + [(at, int(start), int(end), width)]
    return lines


def find_fills(flat, scale):
    """Areas of one colour, as (left, top, right, bottom, colour in RGB) in pixels of the full image."""
    lab = flat.astype(np.int16)
    coloured = (255 - lab).max(axis=2) > 9
    # Neighbouring areas of different colours have an edge between them
    kernel = np.ones((3, 3), np.uint8)
    edge = (cv2.dilate(flat, kernel).astype(np.int16) - cv2.erode(flat, kernel)).max(axis=2) > 26
    inside = (coloured & ~edge).astype(np.uint8)
    inside = cv2.morphologyEx(inside, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(inside, connectivity=4)
    fills, page = [], flat.shape[0] * flat.shape[1]
    for label in range(1, count):
        left, top, wide, high, size = stats[label]
        if wide * 4 * scale < 9 or high * 4 * scale < 6 or size < 0.72 * wide * high or size > 0.85 * page:
            continue
        pixels = flat[top:top + high, left:left + wide][labels[top:top + high, left:left + wide] == label]
        if pixels.std(axis=0).max() > 14:
            continue  # A photo or a shadow
        color = tuple(int(v) for v in np.median(pixels, axis=0)[::-1])
        fills.append((left * 4 - 4, top * 4 - 4, (left + wide) * 4 + 4, (top + high) * 4 + 4, color))
    return fills


def one_colour(fills):
    """The same colour differs a little from place to place in a scan."""
    known, result = [], []
    for fill in sorted(fills, key=lambda f: (f[0] - f[2]) * (f[3] - f[1])):
        near = next((k for k in known if max(abs(a - b) for a, b in zip(k, fill[4])) <= 9), None)
        if near is None:
            known.append(fill[4])
        result.append(fill[:4] + (near or fill[4],))
    return result


def for_reading(image, flat, light, masks, fills):
    """A gray page of dark text on white, without lines and colours."""
    page = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    full = cv2.resize(cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY), (image.shape[1], image.shape[0]))
    dark = np.zeros(page.shape, bool)
    for left, top, right, bottom, color in fills:
        if sum(color) < 390:
            dark[max(top, 0):bottom, max(left, 0):right] = True
    light = light.astype(np.uint8)
    around = cv2.dilate(light, np.ones((3, 3), np.uint8))
    large = lambda mask: cv2.resize(mask, (image.shape[1], image.shape[0]), interpolation=cv2.INTER_NEAREST) > 0
    dark = dark & ~large(around) | large(light)
    for part in strips(page):
        gray, ground = page[part].astype(np.float32), full[part].astype(np.float32)
        # On paper only what is darker than the ground is ink, and on a dark area only what is lighter
        ink = np.where(dark[part], np.clip(gray - ground, 0, 255) * 255 / np.maximum(255 - ground, 60),
                       np.clip(ground - gray, 0, 255) * 255 / np.maximum(ground, 90))
        page[part] = 255 - np.clip(ink, 0, 255).astype(np.uint8)
    page[cv2.dilate(masks, np.ones((5, 5), np.uint8)) > 0] = 255
    page[large(around - cv2.erode(light, np.ones((3, 3), np.uint8)))] = 255
    return page, dark


def read_words(gray, cells, languages, folder, running=False):
    """
    [(left, top, right, bottom, baseline, size, [(left, right, top, bottom, text, confidence)])] in pixels. Every cell
    is read on its own, so that the lines and the text of its neighbours do not mix. `running` is for text in paragraphs,
    where a whole line tells more than its parts.
    """
    rest, names, places = gray.copy(), [], []
    for number, (left, top, right, bottom) in enumerate(cells):
        part = gray[top + 2:bottom - 2, left + 2:right - 2].copy()
        rest[top:bottom, left:right] = 255
        ink = np.argwhere(part < 150)
        if len(ink) < 15:
            continue
        (y0, x0), (y1, x1) = ink.min(axis=0), ink.max(axis=0) + 1
        if min(y1 - y0, x1 - x0) < 3 and max(y1 - y0, x1 - x0) < 12:
            continue
        name = f"cell{number}.png"
        # Tesseract needs some white around the text
        cv2.imwrite(os.path.join(folder, name), cv2.copyMakeBorder(
            part[y0:y1, x0:x1], MARGIN, MARGIN, MARGIN, MARGIN, cv2.BORDER_CONSTANT, value=255))
        names.append(name)
        places.append((left + 2 + x0 - MARGIN, top + 2 + y0 - MARGIN, x1 - x0, y1 - y0))
    lines = []
    if names:
        read = read_sized(range(len(names)), names, languages, "6", 0.65 if languages == JAPANESE else 1, folder)
        results = [read.get(n, []) for n in range(len(names))]
        second_look(names, results, languages, folder)
        check_numbers(names, places, results, folder)
        if languages == JAPANESE:
            check_japanese(names, results, folder)
        for (left, top, wide, high), found in zip(places, results):
            if not any(w[5] >= GUESS for line in found for w in line[6]):
                # Something is written here that cannot be read, and the visitor must know
                found = [(MARGIN, MARGIN, MARGIN + wide, MARGIN + high, MARGIN + high, min(high, 45),
                          [(MARGIN, MARGIN + wide, MARGIN, MARGIN + high, UNREAD, GUESS)])]
            lines += [moved(line, left, top) for line in true_edges(one_line(found), wide)]
    if (rest < 150).sum() > 30:
        cv2.imwrite(os.path.join(folder, "rest.png"), rest)
        found = [line for page in run_list(["rest.png"], languages, "3" if running else "11", folder) for line in page]
        found = again_as_lines(rest, found, folder) if languages == JAPANESE and not running else found
        if running and languages == JAPANESE:
            # The boxes of Japanese words are too inexact to tell what was passed over
            again = [line for page in run_list(["rest.png"], "jpn", "6", folder) for line in page]
            lines += mark_differences(found, again)
        else:
            lines += second_look_at_signs(rest, found + left_out(rest, found, languages, folder), folder)
    return lines


def second_look_at_signs(gray, lines, folder):
    """
    A digit that stands alone is sometimes read as a sign such as \u00bb or ?, which would be dropped as a speck, and the
    point before an item of a list as the letter e. Both are looked at again.
    """
    result, names, places = [list(line[6]) for line in lines], [], []
    usual = sorted(w[3] - w[2] for line in lines for w in line[6] if len(w[4]) > 2 and w[4].isalnum())
    usual = usual[len(usual) // 2] if usual else 30
    for n, line in enumerate(lines):
        for m, (left, right, top, bottom, text, _) in enumerate(line[6]):
            if len(text) != 1 or text in "-\u2013\u2014&%()/+=" or text.isalnum() and text not in "eo0O\u00a9\u00ae" or WIDE.match(text):
                continue
            part = gray[max(top - 3, 0):bottom + 3, max(left - 3, 0):right + 3]
            ink = np.argwhere(part < 130)
            if len(ink) < 12:
                continue
            (y0, x0), (y1, x1) = ink.min(axis=0), ink.max(axis=0) + 1
            high, wide = y1 - y0, x1 - x0
            if m == 0 and high < 0.62 * usual and 0.75 < wide / high < 1.33 and len(ink) > 0.7 * high * wide:
                result[n][m] = (left, right, top, bottom, "\u2022", 100)
            elif not text.isalnum() and high > 0.35 * usual:
                name = f"sign{len(names)}.png"
                large = cv2.resize(part[y0:y1, x0:x1], None, fx=max(40 / high, 1), fy=max(40 / high, 1), interpolation=cv2.INTER_CUBIC)
                cv2.imwrite(os.path.join(folder, name), cv2.copyMakeBorder(large, *[MARGIN] * 4, cv2.BORDER_CONSTANT, value=255))
                names.append(name)
                places.append((n, m))
    if names:
        found = run_list(names, "eng", "10", folder, "-c", "tessedit_char_whitelist=0123456789")
        for (n, m), read in zip(places, found):
            words = [w for line in read for w in line[6]]
            if len(words) == 1 and len(words[0][4]) == 1 and words[0][5] >= GUESS:
                result[n][m] = (*result[n][m][:4], words[0][4], SURE - 1)
    return [line[:6] + (words,) for line, words in zip(lines, result)]


def mark_differences(lines, others):
    """The lines, with less trust in the words that a second reading of the page does not have."""
    text, other = ("".join(w[4] for line in some for w in line[6]) for some in (sorted(lines, key=lambda l: l[1]),
                                                                              sorted(others, key=lambda l: l[1])))
    same = [False] * len(text)
    for start, _, size in SequenceMatcher(None, text, other, autojunk=False).get_matching_blocks():
        same[start:start + size] = [True] * size
    result, place = [], 0
    for line in sorted(lines, key=lambda l: l[1]):
        words = []
        for word in line[6]:
            agreed = all(same[place:place + len(word[4])])
            words.append(word if agreed else (*word[:5], min(word[5], SURE - 1)))
            place += len(word[4])
        result.append(line[:6] + (words,))
    return result


def left_out(gray, lines, languages, folder):
    """
    Read what the look at the whole page passed over beside its lines. That happens to letters that stand alone, such
    as the row numbers of a table without ruling lines.
    """
    words = [(*w[:4], line[4]) for line in lines for w in line[6] if w[5] >= GUESS]
    if len(words) < 3:
        return []
    usual = sorted(w[3] - w[2] for w in words)[len(words) // 2]
    ink = (gray < 130).astype(np.uint8)
    for left, right, top, bottom, *_ in words:
        ink[max(top - 3, 0):bottom + 3, max(left - 3, 0):right + 3] = 0
    joined = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, max(usual // 2, 3)), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    names, places, bases = [], [], []
    for left, top, wide, high, size in stats[1:count]:
        middle = top + high / 2
        beside = [w[4] for w in words if w[2] <= middle <= w[3]]
        if not beside or not 0.55 * usual <= high <= 1.7 * usual or not 3 <= wide <= 8 * usual or size < 0.12 * wide * high:
            continue
        name = f"left{len(names)}.png"
        cv2.imwrite(os.path.join(folder, name), cv2.copyMakeBorder(
            gray[top:top + high, left:left + wide], MARGIN, MARGIN, MARGIN, MARGIN, cv2.BORDER_CONSTANT, value=255))
        names.append(name)
        places.append((left - MARGIN, top - MARGIN, wide, high))
        # Tesseract cannot tell where the line of a single letter is, but the words beside it can
        base = min(beside, key=lambda b: abs(b - top - high))
        bases.append(base if abs(base - top - high) < 0.4 * usual else top + high)
        if len(names) == 300:
            break
    if not names:
        return []
    results = run_list(names, languages, "7", folder)
    check_numbers(names, places, results, folder)
    result = []
    for (left, top, wide, _), base, found in zip(places, bases, results):
        if sureness(found) >= GUESS:
            read = [moved(line, left, top) for line in true_edges(one_line(found), wide)]
            result += [(*line[:4], base, *line[5:]) for line in read] if len(read) == 1 else read
    return result


def read_sized(numbers, names, languages, mode, size, folder):
    """{number: lines} of these cells, read from pictures of another size."""
    if not numbers:
        return {}
    for number in numbers:
        part = cv2.imread(os.path.join(folder, names[number]), cv2.IMREAD_GRAYSCALE)
        cv2.imwrite(os.path.join(folder, "again" + names[number]), cv2.resize(
            part, None, fx=size, fy=size, interpolation=cv2.INTER_CUBIC if size > 1 else cv2.INTER_AREA))
    found = run_list(["again" + names[n] for n in numbers], languages, mode, folder)
    return {n: [scaled(line, 1 / size) for line in lines] for n, lines in zip(numbers, found)}


def second_look(names, results, languages, folder):
    """Read cells that went badly again in other ways, and keep what is surer."""
    # Without the Latin letters, a single kanji does not turn into some of them
    tries = [("jpn", "7", 0.65), ("jpn", "7", 1)] if languages == JAPANESE else [(languages, "7", 1.5), (languages, "8", 0.75)]
    for used, mode, size in tries:
        todo = [n for n, found in enumerate(results) if sureness(found) < SURE - (0 if used == "jpn" else 10)]
        for number, found in read_sized(todo, names, used, mode, size, folder).items():
            # A kanji that is read as Latin letters is never right
            wide = has_wide(found) and not has_wide(results[number]) and sureness(found) > GUESS
            if wide or sureness(found) > sureness(results[number]) + 5 and letters_in(found) >= 0.7 * letters_in(results[number]):
                results[number] = found


def has_wide(lines):
    return any(WIDE.search(w[4]) for line in lines for w in line[6])


def check_japanese(names, results, folder):
    """Kanji differ in small strokes, so a second reading that disagrees gives the cell a mark."""
    todo = [n for n, found in enumerate(results) if len(found) == 1 and WIDE.search("".join(w[4] for w in found[0][6]))]
    for number, found in read_sized(todo, names, "jpn", "13", 1, folder).items():
        first, second = ("".join(w[4] for line in lines for w in line[6]) for lines in (results[number], found))
        if not second or first == second:
            continue
        line = results[number][0]
        if first in second and len(second) - len(first) < 3 and WIDE.match(second[-1]) and sureness(found) > GUESS:
            # The first or last letter was lost
            line = line[:6] + ([(line[6][0][0], *line[6][-1][1:2], *line[6][0][2:4], second, SURE - 1)],)
        results[number] = [line[:6] + ([(*w[:5], min(w[5], SURE - 1)) for w in line[6]],)]


DIGITS = re.compile(r"[-(]?\d[\d.,]*[%)]?")


def check_numbers(names, places, results, folder):
    """
    Read the numbers a second time, allowing only digits. That rescues 31.199NNN, and where the two disagree the
    visitor gets a mark, because a wrong digit is the worst mistake and the hardest one to see.
    """
    texts = [" ".join(w[4] for line in found for w in line[6]) for found in results]
    is_number = [bool(DIGITS.fullmatch(t.replace(" ", ""))) for t in texts]
    todo = []
    for n, text in enumerate(texts):
        left, _, wide, _ = places[n]
        beside = [is_number[m] for m, (x, _, w, _) in enumerate(places) if m != n and x < left + wide and left < x + w]
        if is_number[n] or sum(beside) > 0.6 * len(beside) and re.search(r"\d", text) \
                and len(results[n]) == 1:
            todo.append(n)
    if not todo:
        return
    again = run_list([names[n] for n in todo], "eng", "7", folder, "-c", "tessedit_char_whitelist=0123456789.,-()%")
    for n, found in zip(todo, again):
        words = [w for line in found for w in line[6]]
        text = "".join(w[4] for w in words)
        if not DIGITS.fullmatch(text):
            continue
        first, sure = re.sub(r"\D", "", texts[n]), sureness(found)
        same = first == re.sub(r"\D", "", text)
        if is_number[n] and (same or sure <= sureness(results[n]) + 5):
            if not same:
                results[n] = [line[:6] + ([(*w[:5], min(w[5], SURE - 1)) for w in line[6]],) for line in results[n]]
            elif len(results[n]) == 1 and len(results[n][0][6]) > 1:
                # The gaps between wide digits are no spaces
                line = results[n][0]
                results[n] = [line[:6] + ([(line[6][0][0], line[6][-1][1], *line[6][0][2:4], texts[n].replace(" ", ""),
                                            min(w[5] for w in line[6]))],)]
        elif sure >= GUESS:
            _, _, wide, high = places[n]
            line = (results[n] or found)[0]
            results[n] = [line[:6] + ([(MARGIN, MARGIN + wide, MARGIN, MARGIN + high, text, min(int(sure), SURE - 1))],)]


def letters_in(lines):
    return sum(len(w[4]) for line in lines for w in line[6] if w[5] >= GUESS)


def scaled(line, by):
    left, top, right, bottom, base, size, words = line
    return (int(left * by), int(top * by), int(right * by), int(bottom * by), base * by, size * by,
            [(*(int(v * by) for v in w[:4]), w[4], w[5]) for w in words])


def again_as_lines(gray, lines, folder):
    """The first or last kanji of a line that stands alone is often left out, so read such lines again with their ends."""
    names, places, numbers = [], [], []
    for number, line in enumerate(lines):
        if not has_wide([line]):
            continue
        high = line[3] - line[1]
        top, bottom, left, right = max(line[1] - high // 6, 0), line[3] + high // 6, line[0], line[2]
        for _ in range(4):
            # Go on while there is ink within the width of a letter
            before, after = gray[top:bottom, max(left - high, 0):left], gray[top:bottom, right:right + high]
            wider = max(left - high, 0) if (before < 130).sum() > 8 else left, right + high if (after < 130).sum() > 8 else right
            if wider == (left, right):
                break
            left, right = wider
        name = f"line{number}.png"
        cv2.imwrite(os.path.join(folder, name), cv2.copyMakeBorder(
            gray[top:bottom, left:right], MARGIN, MARGIN, MARGIN, MARGIN, cv2.BORDER_CONSTANT, value=255))
        names.append(name)
        places.append((left - MARGIN, top - MARGIN))
        numbers.append(number)
    result = list(lines)
    for n, found in read_sized(range(len(names)), names, "jpn", "7", 0.65, folder).items():
        old = result[numbers[n]]
        if len(found) == 1 and letters_in(found) >= letters_in([old]) and sureness(found) > sureness([old]) - 8:
            result[numbers[n]] = moved(found[0], *places[n])
    return result


def run_list(names, languages, mode, folder, *more, list_name="list.txt"):
    """The lines that Tesseract finds in each of these pictures, which it reads in one run."""
    with open(os.path.join(folder, list_name), "w") as file:
        file.write("\n".join(names))
    text = tesseract([list_name, "-", "--dpi", str(DPI), "--psm", mode, "-l", languages, *more, "hocr"], folder)
    pages = re.split(r"<div class='ocr_page'", text)[1:]
    return [parse_hocr(page) for page in pages]


def moved(line, x, y):
    left, top, right, bottom, base, size, words = line
    return (left + x, top + y, right + x, bottom + y, base + y, size,
            [(w[0] + x, w[1] + x, w[2] + y, w[3] + y, w[4], w[5]) for w in words])


def sureness(lines, only_words=False):
    """The mean confidence of the letters. Numbers look the same in every script."""
    words = [w for line in lines for w in line[6] if not only_words or not re.fullmatch(r"[\d\W]+", w[4])]
    letters = sum(len(w[4]) for w in words)
    return sum(len(w[4]) * w[5] for w in words) / letters if letters else 0


def parse_hocr(text):
    lines = []
    for match in re.finditer(r"<span class='ocr_(?:line|textfloat|header|caption)'[^>]*title=\"([^\"]*)\"[^>]*>(.*?)\n\s*</span>\s*(?=<span class='ocr_|</p>)",
                             text, re.DOTALL):
        title, body = match[1], match[2]
        box = [int(v) for v in re.search(r"bbox (\d+) (\d+) (\d+) (\d+)", title).groups()]
        slope, offset = (float(v) for v in (re.search(r"baseline (-?[\d.]+) (-?[\d.]+)", title) or [0, 0, 0]).groups()) \
            if "baseline" in title else (0.0, 0.0)
        size = float((re.search(r"x_size ([\d.]+)", title) or [0, box[3] - box[1]])[1])
        words = []
        for word in re.finditer(r"<span class='ocrx_word'[^>]*title='bbox (\d+) (\d+) (\d+) (\d+); x_wconf (\d+)[^']*'[^>]*>(.*?)</span>",
                                body, re.DOTALL):
            left, top, right, bottom, sure = (int(v) for v in word.groups()[:5])
            content = unescape(re.sub(r"<[^>]+>", "", word[6])).strip()
            if content and right > left:
                words.append((left, right, top, bottom, content, sure))
        if words:
            base = box[3] + offset + slope * (words[0][0] - box[0])
            lines.append((*box, base, size, words))
    return lines


def width_of(char):
    return 1 if WIDE.match(char) else 0.3 if char in " .,:;|!'ijlI" else 0.55


def one_number(words):
    """Tesseract splits 2,160 into 2, and 160, and reads some commas as points."""
    text = " ".join(w[4] for w in words)
    if len(words) > 1 and re.fullmatch(r"(Rp\.? ?)?\d{1,3}(([.,] ?| )\d{3})+([.,]\d\d)?", text) and re.search(r"[.,]", text):
        close = all(b[0] - a[1] < 0.75 * (a[3] - a[2]) for a, b in zip(words, words[1:]))
        if close:
            sure = min(w[5] for w in words)
            mark = Counter(re.findall(r"[.,]", text)).most_common(1)[0][0]
            fixed = re.sub(r"(?<=\d)[., ]+(?=\d{3}(\D|$))", mark, text)
            if re.search(r"\d \d", text):
                sure = min(sure, SURE - 1)
            return [(words[0][0], words[-1][1], min(w[2] for w in words), max(w[3] for w in words), fixed, sure)]
    return words


THOUSANDS = re.compile(r"\(?-?(?:Rp\.?)?\d{1,3}(?:[.,]\d{3})+\)?")


def tails(lines, gray):
    """How far the marks in large numbers reach under the digits, as a share of the digits' height."""
    found = []
    for line in lines:
        for left, right, top, bottom, text, _ in line[6]:
            if not THOUSANDS.fullmatch(text):
                continue
            part = (gray[max(top - 2, 0):bottom + 8, left:right] < 140).astype(np.uint8)
            count, _, stats, _ = cv2.connectedComponentsWithStats(part)
            tall = [st for st in stats[1:count] if st[3] > 0.6 * (bottom - top)]
            if len(tall) < 3:
                continue
            high, low = np.median([st[3] for st in tall]), np.median([st[1] + st[3] for st in tall])
            for st in stats[1:count]:
                if 0.08 * high < st[3] < 0.5 * high and st[2] < 0.4 * high and st[1] > low - 0.35 * high:
                    found.append((st[1] + st[3] - low) / high)
    return sorted(found)


def one_mark(lines, gray, japanese=False):
    """
    A comma and a point look alike in a poor scan, and the difference makes a number a thousand times larger. A page
    writes its thousands in one way, so the numbers that go against the others are changed, and marked for a check.
    """
    votes, ends = Counter(), Counter()
    for line in lines:
        for word in line[6]:
            if THOUSANDS.fullmatch(word[4]):
                for mark in re.findall(r"[.,](?=\d{3})", word[4]):
                    votes[mark] += word[5]
            elif match := re.fullmatch(r"[\d.,]*\d([.,])\d{1,2}%?", word[4]):
                ends[match[1]] += word[5]
    if not votes:
        return
    # Where 8.02 has a point, the thousands have a comma
    usual = max(votes, key=lambda m: votes[m] - 3 * ends[m])
    deep = tails(lines, gray)
    if len(deep) > 2:
        # Only a comma reaches under the line, which is seen better in all numbers together
        middle = deep[len(deep) // 2]
        usual = "," if middle > 0.05 else "."
    if japanese:
        usual = ","  # Japan writes 350,000
    other = "," if usual == "." else "."
    for number, line in enumerate(lines):
        words = [w if not THOUSANDS.fullmatch(w[4]) or other not in w[4].replace("Rp.", "") else
                 (*w[:4], re.sub(rf"\{other}(?=\d{{3}})", usual, w[4]), min(w[5], SURE - 1)) for w in line[6]]
        lines[number] = line[:6] + (words,)


def is_noise(word, ink):
    """Specks and rests of lines that Tesseract takes for text."""
    left, right, top, bottom, text, sure = word
    if text == UNREAD:
        return False
    if sure < GUESS:
        return True
    if not re.search(r"\w", text) and sure < 80 and text not in "-–—()%":
        return True
    if WIDE.search(text):
        return False  # The boxes of Japanese letters are not exact
    part = ink[top:bottom, left:right]
    return part.size == 0 or part.min() > 150


class Look:
    """The look of words: their colour, and whether they are bold."""

    def __init__(self, image, gray, dark):
        self.image, self.gray, self.dark = image, gray, dark

    def ink(self, word):
        left, right, top, bottom = word[:4]
        return self.gray[top:bottom, left:right] < 130

    def color(self, word):
        left, right, top, bottom = word[:4]
        ink = self.ink(word)
        if ink.sum() < 12:
            return 0
        if self.dark[(top + bottom) // 2, (left + right) // 2]:
            return 0xFFFFFF
        core = cv2.erode(ink.astype(np.uint8), np.ones((2, 2), np.uint8)) > 0
        blue, green, red = np.median(self.image[top:bottom, left:right][core if core.sum() > 8 else ink], axis=0)
        if max(red, green, blue) - min(red, green, blue) < 45:
            return 0  # Gray print is black print in a scan
        return int(red) << 16 | int(green) << 8 | int(blue)

    def stroke(self, word):
        """How thick the strokes are."""
        ink = self.ink(word).astype(np.uint8)
        if ink.sum() < 20:
            return None
        distance = cv2.distanceTransform(np.pad(ink, 1), cv2.DIST_L2, 3)
        return float(np.percentile(distance[distance > 0], 80))

    def weight(self, word):
        """Like `stroke`, but exact enough to compare letters of different sizes: the ink divided by its outline."""
        left, right, top, bottom = word[:4]
        ink = np.pad(self.ink(word).astype(np.uint8), 1)
        if ink.sum() < 20:
            return None
        outline = sum(cv2.arcLength(c, True) for c in cv2.findContours(ink, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)[0])
        return 2 * float((255.0 - self.gray[top:bottom, left:right]).sum()) / 255 / outline


def usual_sizes(lines, scale):
    """
    Sizes in points for lines of text. One short word says little about its size, so the lines beside each other get
    the one that most of them have, and sizes that differ little become the same.
    """
    raw = [max(line[5] * scale * (1.0 if any(WIDE.search(w[4]) for w in line[6]) else 0.94), 4) for line in lines]
    count = Counter()
    for size, line in zip(raw, lines):
        count[round(size * 2) / 2] += sum(len(w[4]) for w in line[6])
    groups = []
    for size, _ in count.most_common():
        if not any(abs(size - g) <= 0.2 * g for g in groups):
            groups.append(size)
    result = []
    for size, line in zip(raw, lines):
        middle = (line[1] + line[3]) / 2
        beside = sorted(s for s, other in zip(raw, lines) if other[1] < middle < other[3]
                        and line[1] < (other[1] + other[3]) / 2 < line[3])
        if len(beside) > 2 or 0.6 < size / groups[0] < 1.6 and len(beside) > 1:
            size = beside[len(beside) // 2] if len(beside) > 2 else groups[0]
        # A size that only a few letters have is a wrong measure of the usual one
        nearest = min(groups, key=lambda g: abs(g - size))
        few = sum(n for s, n in count.items() if abs(s - nearest) <= 0.2 * nearest) < 0.06 * sum(count.values())
        result.append(groups[0] if few and 0.6 < nearest / groups[0] < 1.3 else nearest)
    return result


def true_edges(lines, wide):
    """Boxes of Japanese words often reach over the next word, or miss the first letter; the ink tells the edges."""
    result = []
    for line in lines:
        words = list(line[6])
        if any(after[0] < w[1] - 2 for w, after in zip(words, words[1:])):
            # Spread the letters evenly
            start, end = min(w[0] for w in words), max(w[1] for w in words)
            total, place = sum(width_of(c) for w in words for c in w[4]), start
            for n, word in enumerate(words):
                wide = (end - start) * sum(map(width_of, word[4])) / total
                words[n] = (int(place), int(place + wide), *word[2:])
                place += wide
        if len(lines) == 1:
            words[0] = (MARGIN, *words[0][1:])
            words[-1] = (int(words[-1][0]), int(max(MARGIN + wide, words[-1][0] + 1)), *words[-1][2:])
        result.append(line[:6] + (words,))
    return result


def one_line(lines):
    """Tesseract sometimes cuts one line of a cell in two."""
    result = []
    for line in sorted(lines, key=lambda l: (l[0], l[1])):
        for n, other in enumerate(result):
            shared = min(line[3], other[3]) - max(line[1], other[1])
            if shared > 0.6 * min(line[3] - line[1], other[3] - other[1]) and line[0] >= other[2] - 3:
                long = max(line, other, key=lambda l: l[2] - l[0])
                result[n] = (other[0], min(line[1], other[1]), max(line[2], other[2]), max(line[3], other[3]), long[4], long[5],
                             other[6] + line[6])
                break
        else:
            result.append(line)
    return sorted(result, key=lambda l: l[1])


def read_page(page, find_pictures=None, running=False):
    """
    The content of a scanned page, in points. Raises Unreadable when the picture is too poor. `find_pictures` also
    looks for what is not text, as in `scan_to_page`.
    """
    with tempfile.TemporaryDirectory(prefix="scan-") as folder:
        image, scale = render(page)
        turn, japanese = look_at(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), folder)
        if turn:
            image = np.ascontiguousarray(np.rot90(image, {90: 3, 180: 2, 270: 1}[turn]))
        image = even_light(straighten(image, skew_of(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))))
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        across, across_mask = find_lines(gray, "across", scale)
        down, down_mask = find_lines(gray, "down", scale)
        across, down = keep_rules(across, down, scale)
        flat, light = without_ink(image, scale)
        across = edges_of(light, gray, across, down, across_mask, "across", scale)
        down = edges_of(light, gray, down, across, down_mask, "down", scale)
        across, down = straight_edges(across, scale), straight_edges(down, scale)
        across, down = close_corners(across, down, scale), close_corners(down, across, scale)
        mask = np.zeros_like(gray)
        for lines, own, along in ((across, across_mask, 0), (down, down_mask, 1)):
            for at, start, end, _ in lines:
                reach = int(5 / scale / 2)
                place = (slice(max(int(at) - reach, 0), int(at) + reach), slice(int(start), int(end)))
                place = place[::-1] if along else place
                mask[place] |= own[place]
        cells = find_cells(across, down, gray.shape, scale)
        fills = one_colour(fills_of_cells(cells, flat, find_fills(flat, scale)))
        clean, dark = for_reading(image, flat, light, mask, fills)
        lines = read_words(clean, cells, JAPANESE if japanese else LATIN, folder, running)
        if sureness(lines) < 35:
            raise Unreadable  # A photo
        if not japanese and sureness(lines, True) < SURE:
            # The script is hard to tell on a page with few letters
            others = read_words(clean, cells, JAPANESE, folder, running)
            if sureness(others, True) > sureness(lines, True) + 3 and any(WIDE.search(w[4]) for line in others for w in line[6]):
                lines, japanese = others, True
        pictures = []
        if find_pictures:
            pictures, photos = find_pictures(image, clean, lines, mask, fills, scale)
            slack = 3 / scale

            def beside(line, box, along):
                """Whether the line is an edge of the photo, or something in it."""
                at, start, end = line[0], (line[1] + line[2]) / 2, line[2] - line[1]
                box = box if along == "across" else (box[1], box[0], box[3], box[2])
                return box[1] - slack <= at <= box[3] + slack and box[0] <= start <= box[2] and end < box[2] - box[0] + 3 * slack

            across = [l for l in across if not any(beside(l, box, "across") for box in photos)]
            down = [l for l in down if not any(beside(l, box, "down") for box in photos)]
            fills = [f for f in fills if not any(
                b[0] - slack <= f[0] and b[1] - slack <= f[1] and f[2] <= b[2] + slack and f[3] <= b[3] + slack for b in photos)]
            lines = [line[:6] + ([w for w in line[6] if not any(
                p[0] <= (w[0] + w[1]) / 2 <= p[2] and p[1] <= (w[2] + w[3]) / 2 <= p[3] for p in photos)],) for line in lines]
        pieces = make_pieces(lines, down, Look(image, clean, dark), scale, japanese, running)

        def color(at, start, end, along):
            """The colour of a line, from its darkest pixels."""
            y, x = (int(at), slice(int(start), int(end), 5)) if along == "across" else (slice(int(start), int(end), 5), int(at))
            strip = image[max(y - 1, 0):y + 2, x] if along == "across" else image[y, max(x - 1, 0):x + 2]
            pixels = strip.reshape(-1, 3)
            tone = np.median(pixels[pixels.sum(axis=1) <= np.median(pixels.sum(axis=1))], axis=0)[::-1]
            if tone.max() - tone.min() < 40:
                tone = np.full(3, 0 if tone.mean() < 150 else 160)
            return tuple(int(v) // 32 * 32 for v in tone)

        widths = sorted(l[3] for l in across + down)
        usual = widths[len(widths) // 2] if widths else 0

        def rule(line, along):
            at, start, end, width = line
            thin = width * scale < 1.3 or width < 1.7 * usual and usual * scale < 1.3
            return Line(at * scale, start * scale, end * scale, 0.5 if thin else width * scale,
                        color(at, start, end, along), False, True)

        rect = pymupdf.Rect(0, 0, image.shape[1] * scale, image.shape[0] * scale)
        return Scan(pieces, [rule(l, "across") for l in across], [rule(l, "down") for l in down],
                    [Fill(*(v * scale for v in f[:4]), f[4]) for f in fills], rect,
                    [Picture(*picture) for picture in pictures])


def make_pieces(lines, down, look, scale, japanese, running=False):
    if running:
        # In a line that reads well, a poor word is a word that needs a check, and not a speck
        lines = [line[:6] + ([(*w[:5], GUESS) if w[5] < GUESS and re.search(r"\w", w[4]) and sureness([line]) > SURE else w
                              for w in line[6]],) for line in lines]
    lines = [line[:6] + ([w for w in line[6] if not is_noise(w, look.gray)],) for line in lines]
    if running:
        # What is left of a ruling line stands at the end of a line
        ends = re.compile(r"[|_~\[\]{}]+")
        for line in lines:
            while line[6] and ends.fullmatch(line[6][-1][4]):
                line[6].pop()
            while line[6] and ends.fullmatch(line[6][0][4]):
                line[6].pop(0)
    lines = [line for line in lines if line[6]]
    if sum(len(w[4]) for line in lines for w in line[6]) < 3 or sureness(lines) < READABLE:
        raise Unreadable
    sizes = usual_sizes(lines, scale)
    strokes = {id(w): (look.stroke(w) or 0) / size for line, size in zip(lines, sizes) for w in line[6]}
    known = sorted(v for v in strokes.values() if v)
    usual = known[len(known) // 2] if known else 0
    lines = [line[:6] + (one_number(line[6]),) for line in lines]
    one_mark(lines, look.gray, japanese)
    strokes.update({id(w): (look.stroke(w) or 0) / size for line, size in zip(lines, sizes) for w in line[6]})
    heavy = heavy_words(lines, look) if running else set()
    pieces, scale = [], float(scale)
    for (left, top, right, bottom, base, _, words), size in zip(lines, sizes):
        chars = []
        bold = usual and sorted(strokes[id(w)] for w in words)[len(words) // 2] > 1.28 * usual
        for word in words:
            start, end, high, low, text, sure = word
            if NUMBER_LIKE.match(text) and sum(c.isdigit() for c in text) >= 2 and re.search(r"[OoIl|SB]", text):
                text, sure = text.translate(LOOKALIKES), min(sure, SURE - 1)
            if running and text in "!?*'":
                sure = min(sure, SURE - 1)  # Often the small number of a footnote
            style = Style("MS PGothic" if japanese else "Arial", size, id(word) in heavy if running else bool(bold), False, look.color(word), False, False, 0,
                          sure < SURE)
            if chars and not (WIDE.match(text[0]) and WIDE.match(chars[-1][2])):
                chars.append((chars[-1][1], start * scale, " ", style))
            total, place = sum(map(width_of, text)), start
            for char in text:
                wide = (end - start) * width_of(char) / total
                chars.append((place * scale, (place + wide) * scale, char, style))
                place += wide
        walls = [at * scale for at, begin, stop, _ in down if begin <= (top + bottom) / 2 <= stop and left < at < right]
        for part in split_at_gaps(chars, max(size * 1.1, 6)):
            for own in split_at_walls(part, walls):
                base = float(base)
                pieces.append(Piece(own, base * scale - size * 0.88, base * scale + size * 0.22, base * scale, size))
    return pieces


def heavy_words(lines, look):
    """The ids of the bold words. A short word tells little, so it follows the one beside it."""
    weights = {id(w): (look.weight(w) or 0) / line[5] for line in lines for w in line[6] if len(re.sub(r"\W", "", w[4])) > 2}
    letters = sorted((weights[id(w)], len(w[4])) for line in lines for w in line[6] if weights.get(id(w)))
    if not letters:
        return set()
    # Most of a page is not bold
    half, usual = sum(n for _, n in letters) / 2, letters[0][0]
    for usual, count in letters:
        half -= count
        if half <= 0:
            break
    heavy = set()
    for line in lines:
        known = [weights[id(w)] > 1.2 * usual if weights.get(id(w)) else None for w in line[6]]
        if any(known):
            # The words of one line are nearly always all bold, unless some are clearly not
            known = [weights[id(w)] > 1.08 * usual if weights.get(id(w)) else None for w in line[6]]
        before = next((k for k in known if k is not None), False)
        for word, own in zip(line[6], known):
            before = before if own is None else own
            if before:
                heavy.add(id(word))
    return heavy


def split_at_walls(chars, walls):
    """Text on both sides of a ruling line belongs to two cells."""
    parts, part = [], []
    for char in chars:
        if part and any(part[-1][0] < wall <= (char[0] + char[1]) / 2 for wall in walls):
            parts.append(part)
            part = []
        if part or char[2] != " ":
            part.append(char)
    return [p for p in parts + [part] if any(c[2] != " " for c in p)]
