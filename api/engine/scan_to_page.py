"""
Writes what was read from a scanned page as a page of a normal PDF: real text in the font and size that fit the print,
the ruling lines, the areas of colour, and pictures such as a logo, a stamp or a signature.
"""
import os
import statistics
from collections import Counter

import cv2
import numpy as np
import pymupdf

import scan_content
from page_content import Piece

SHARE = "/usr/share/fonts/"
# (regular, bold), each with the widths of a font that Word has
LATIN = {
    "sans": ("truetype/liberation/LiberationSans-Regular.ttf", "truetype/liberation/LiberationSans-Bold.ttf"),
    "serif": ("truetype/liberation/LiberationSerif-Regular.ttf", "truetype/liberation/LiberationSerif-Bold.ttf"),
    "calibri": ("truetype/crosextra/Carlito-Regular.ttf", "truetype/crosextra/Carlito-Bold.ttf"),
    "cambria": ("truetype/crosextra/Caladea-Regular.ttf", "truetype/crosextra/Caladea-Bold.ttf"),
}
JAPANESE = ("opentype/noto/NotoSansCJK-Regular.ttc", "opentype/noto/NotoSansCJK-Bold.ttc")
FEW_WORDS = 12
QUARTER = 4
SIGNS = "()（）「」『』、。"  # Half of their box is empty
MIN_PICTURE = 14  # In points
MAX_PHOTO = 0.45  # Part of the page. With more than this, the page is a picture and no document.
SOLID = 0.6  # A photo fills its box, a stamp or a signature does not


class Fonts:
    def __init__(self):
        self.known = {}

    def get(self, name, bold):
        if (name, bold) not in self.known:
            path = (JAPANESE if name == "japanese" else LATIN[name])[bold]
            self.known[name, bold] = pymupdf.Font(fontfile=os.path.join(SHARE, path))
        return self.known[name, bold]


def whole_lines(pieces, down):
    """Japanese pieces of one line that a measuring mistake cut apart. Their boxes are not exact."""
    result = []
    for piece in sorted(pieces, key=lambda p: (round(p.base), p.x0)):
        last = result[-1] if result else None
        if last and abs(last.base - piece.base) < 1 and piece.x0 - last.x1 < 1.5 * piece.size and not any(
                line.start <= piece.base <= line.end and last.x0 < line.at < piece.x1 for line in down):
            space = (last.x1, max(piece.x0, last.x1), " ", piece.chars[0][3])
            result[-1] = Piece(last.chars + [space] + piece.chars, last.y0, last.y1, last.base, last.size)
        else:
            result.append(piece)
    return result


def words_of(piece):
    """
    [(left, right, text, style, whether a space follows)]. Japanese text is one word up to a wide gap, or up to letters
    that look different or need a check.
    """
    words, word = [], []
    chars = [c for c in piece.chars if c[2] != " "]
    spaced = {id(after) for space, after in zip(piece.chars, piece.chars[1:]) if space[2] == " "}
    for char in chars + [None]:
        if not word:
            word.append(char)
            continue
        last = word[-1]
        apart = not char or id(char) in spaced and not (
            char[0] - last[1] < (1.8 if char[2] in SIGNS or last[2] in SIGNS else 0.7) * piece.size and (scan_content.WIDE.match(char[2]) or scan_content.WIDE.match(last[2])))
        if apart or char[3] != last[3]:
            words.append((word[0][0], last[1], "".join(c[2] for c in word), word[0][3], bool(char) and apart))
            word = [char]
        else:
            word.append(char)
    return words


def font_of(words, fonts):
    """The font whose words have the widths of the printed ones, after making them all larger or smaller alike."""
    long = [w for w in words if len(w[2]) > 3 and w[2].isascii()]
    if len(long) < FEW_WORDS:
        return "sans"

    def unevenness(name):
        rates = [np.log((right - left) / style.size / fonts.get(name, style.bold).text_length(text, 1))
                 for left, right, text, style, _ in long]
        middle = statistics.median(rates)
        return statistics.median(abs(rate - middle) for rate in rates)

    return min(LATIN, key=unevenness)


def straight_margins(pieces):
    """Lines that start at the same place start a little apart in a scan, which would give every line its own indent."""
    starts, group = {}, []
    for piece in sorted(pieces, key=lambda p: p.x0):
        if group and (piece.x0 - group[-1].x0 > 0.15 * piece.size or piece.x0 - group[0].x0 > 0.7 * piece.size):
            starts.update((id(p), statistics.median(q.x0 for q in group)) for p in group)
            group = []
        group.append(piece)
    starts.update((id(p), statistics.median(q.x0 for q in group)) for p in group)
    return starts


def sizes_of(pieces, name, fonts):
    """The size of each piece that gives it the width of the print. Pieces of about one size get the same."""
    found = {}
    for piece in pieces:
        words = [w for w in words_of(piece) if len(w[2]) > 1]
        if words:
            wide = sum(fonts.get(name, style.bold).text_length(text, 1) for _, _, text, style, _ in words)
            found[id(piece)] = (sum(right - left for left, right, *_ in words) / wide, wide)
    result = {}
    for size in {piece.size for piece in pieces}:
        same = sorted((*found[id(p)], id(p)) for p in pieces if p.size == size and id(p) in found)
        total, half = sum(s[1] for s in same), 0
        middle = size
        for rate, weight, _ in same:
            half += weight
            if half >= total / 2:
                middle = rate
                break
        # The width says more than the height, but a wrongly read word says nothing
        middle = min(max(middle, 0.8 * size), 1.25 * size)
        result.update((id(p), round(middle * 2) / 2) for p in pieces if p.size == size)
        for rate, weight, key in same:
            # A line of some length that differs is a heading of its own size
            if weight > 5 and abs(rate / middle - 1) > 0.07 and 0.7 < rate / size < 1.5:
                result[key] = round(rate * 2) / 2
    return result


def read(page):
    return scan_content.read_page(page, find_pictures, running=True)


def read_for_sheet(page):
    """Like `read`, for Excel, where a picture lies over the cells and would hide the text in or beside it."""
    scan = scan_content.read_page(page, find_pictures)
    scan.pictures = [p for p in scan.pictures if not any(
        p.x0 < piece.x1 and p.y0 < piece.y1 and piece.y0 < p.y1 for piece in scan.pieces)]
    if all(piece.chars[0][3].family == "Arial" for piece in scan.pieces):
        sizes = sizes_of(scan.pieces, "sans", Fonts())
        for piece in scan.pieces:
            piece.size = sizes.get(id(piece), piece.size)
            piece.chars = [(*c[:3], c[3]._replace(size=piece.size)) for c in piece.chars]
    return scan


def write(doc, number, scan):
    """Put the scan in the place of the page. Returns {colour: number of words} for the words that may be read wrongly."""
    doc.delete_page(number)
    page = doc.new_page(number, width=scan.rect.width, height=scan.rect.height)
    shape = page.new_shape()
    for fill in scan.fills:
        shape.draw_rect(pymupdf.Rect(fill[:4]))
        shape.finish(fill=[v / 255 for v in fill.color], color=None, width=0)
    for lines, along in ((scan.across, 0), (scan.down, 1)):
        for line in lines:
            ends = (line.start, line.at), (line.end, line.at)
            shape.draw_line(*(end[::-1] if along else end for end in ends))
            shape.finish(color=[v / 255 for v in line.color], width=line.width, closePath=False)
    shape.commit()
    for picture in scan.pictures:
        page.insert_image(pymupdf.Rect(picture[:4]), stream=picture.data, keep_proportion=False)

    fonts = Fonts()
    japanese = any(piece.chars[0][3].family != "Arial" for piece in scan.pieces)
    pieces = whole_lines(scan.pieces, scan.down) if japanese else scan.pieces
    words = [w for piece in pieces for w in words_of(piece)]
    name = "japanese" if japanese else font_of(words, fonts)
    starts, sizes = straight_margins(pieces), sizes_of(pieces, name, fonts)
    writers, doubtful, ends = {}, Counter(), {}
    for piece in sorted(pieces, key=lambda p: p.x0):
        own, size = words_of(piece), sizes[id(piece)]
        # Text over other text would get lost
        row = round(piece.base)
        place = max(starts[id(piece)], *(ends.get(row + n, 0) for n in (-1, 0, 1)))
        for index, (left, right, text, style, space) in enumerate(own):
            font = fonts.get(name, style.bold)
            place = max(left, place) if index and own[index - 1][4] else place
            # A doubtful word gets a colour of its own that nobody sees, and that is still there in Word
            color = style.color ^ 1 if style.doubt else style.color
            if style.doubt:
                doubtful[color] += 1
            writer = writers.setdefault(color, pymupdf.TextWriter(page.rect))
            wide = font.text_length(text, size)
            writer.append((place, piece.base), text + (" " if space else ""), font, size)
            ends[row] = place + wide + 1
            place += wide + (font.text_length(" ", size) * 0.6 if space else 0)
    for color, writer in writers.items():
        writer.write_text(page, color=pymupdf.sRGB_to_pdf(color))
    return doubtful


def is_drawing(box, marks, boxes):
    """Whether the strokes of a word go on far outside its box, as those of a signature do."""
    left, top, right, bottom = box
    high = max(bottom - top, 1)
    for mark in set(np.unique(marks[top:bottom + 1, left:right + 1])) - {0}:
        x, y, wide, tall, _ = boxes[mark]
        if x < left - high or x + wide > right + high or y < top - high or y + tall > bottom + high:
            return True
    return False


def find_pictures(image, clean, lines, mask, fills, scale):
    """
    What is neither text nor a ruling line nor an area of colour, as pictures in points, and the words that do not
    belong to the text because they were read in a photo.
    """
    small = cv2.resize(image, None, fx=1 / QUARTER, fy=1 / QUARTER, interpolation=cv2.INTER_AREA)
    left_over = (small.min(axis=2) < 205).astype(np.uint8)
    point = 1 / scale / QUARTER

    def clear(box, reach=0):
        left, top, right, bottom = (int(v / QUARTER) for v in box)
        left_over[max(top - reach, 0):bottom + reach + 1, max(left - reach, 0):right + reach + 1] = 0

    for left, top, right, bottom, color in fills:
        part = image[max(top, 0):bottom, max(left, 0):right]
        # A photo can look like one colour from afar
        if part.size and (np.abs(part.astype(np.int16) - color[::-1]).max(axis=2) < 32).mean() > 0.5:
            clear((left, top, right, bottom), 1)
    ruled = cv2.resize(cv2.dilate(mask, np.ones((9, 9), np.uint8)), left_over.shape[::-1], interpolation=cv2.INTER_AREA) > 0
    left_over[ruled] = 0
    photos, untouched = left_over.copy(), left_over.copy()
    drawings = []

    def is_alone(word, line):
        """Whether it is a short word with nothing close to it."""
        high = 2 * (word[3] - word[2])
        return len(word[4]) < 5 and not any(
            w is not word and w[5] >= scan_content.GUESS and w[0] - high < word[1] and word[0] < w[1] + high for w in line[6])

    _, marks, boxes, _ = cv2.connectedComponentsWithStats(left_over, connectivity=8)
    for line in lines:
        for word in line[6]:
            left, right, top, bottom, _, sure = word
            if is_alone(word, line) and is_drawing([int(v / QUARTER) for v in (left, top, right, bottom)], marks, boxes):
                drawings.append((left, top, right, bottom))
            elif sure >= scan_content.GUESS:
                clear((left, top, right, bottom), 1)

    pictures, inside = [], drawings
    # A photo first, with everything that was taken for text in it
    for source, solid in ((photos, True), (left_over, False)):
        size = max(int((3 if solid else 9) * point), 3)
        joined = cv2.morphologyEx(source, cv2.MORPH_CLOSE, np.ones((size, size), np.uint8))
        if solid:
            joined = cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((int(12 * point),) * 2, np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
        for left, top, wide, high, area, label in sorted(
                ((*stats[label], label) for label in range(1, count)), key=lambda s: -s[2] * s[3]):
            if any(b[0] <= left * QUARTER and b[1] <= top * QUARTER and (left + wide) * QUARTER <= b[2]
                   and (top + high) * QUARTER <= b[3] for b in inside):
                continue
            if min(wide, high) < MIN_PICTURE * point * (1.5 if solid else 0.6) or max(wide, high) < MIN_PICTURE * point * 1.5:
                continue
            place = slice(top, top + high), slice(left, left + wide)
            own = labels[place] == label
            if solid and area < SOLID * wide * high:
                continue
            if not solid and source[place][own].sum() < 6 * point * point:
                continue
            if left <= 1 or top <= 1 or left + wide >= source.shape[1] - 1 or top + high >= source.shape[0] - 1:
                if not solid:
                    continue  # The shadow at the edge of the paper
            box = [int(v * QUARTER) for v in (left, top, left + wide, top + high)]
            part = image[box[1]:box[3], box[0]:box[2]]
            if solid:
                if area > MAX_PHOTO * source.size:
                    raise scan_content.Unreadable
                inside.append(box)
                edge = int(3 * point)  # Its soft edge is no picture of its own
                left_over[max(top - edge, 0):top + high + edge, max(left - edge, 0):left + wide + edge] = 0
                data = cv2.imencode(".jpg", part, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()
            else:
                # The text in a stamp belongs to the stamp
                within = [w for line in lines for w in line[6] if w[5] >= scan_content.GUESS
                          and box[0] <= w[0] and w[1] <= box[2] and box[1] <= w[2] and w[3] <= box[3]]
                if within and sum(len(w[4]) for w in within) < 40 and max(wide, high) < 170 * point:
                    inside.append(box)
                    own = np.ones_like(own)
                    source = source.copy()
                    source[place] = untouched[place]
                shown = cv2.resize(cv2.dilate(source[place] * own.astype(np.uint8), np.ones((3, 3), np.uint8)),
                                   (part.shape[1], part.shape[0]), interpolation=cv2.INTER_NEAREST)
                ink = 255 - part.min(axis=2).astype(np.int16)
                alpha = np.clip((ink - 30) * 3, 0, 255).astype(np.uint8) * shown
                data = cv2.imencode(".png", np.dstack([part, alpha]))[1].tobytes()
            pictures.append((*(v * scale for v in box), data))
    return pictures, inside
