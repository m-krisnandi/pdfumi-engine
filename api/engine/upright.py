"""Turns pages so that their main text reads from left to right."""
from collections import Counter

import pymupdf

# Page rotation that turns text running in this direction (y points down) upright.
UPRIGHT_ROTATION = {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}

TEXT_ONLY = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES


def main_text_direction(page):
    chars = Counter()
    for block in page.get_text("dict", flags=TEXT_ONLY)["blocks"]:
        for line in block.get("lines", []):
            direction = tuple(round(v) for v in line["dir"])
            chars[direction] += sum(len(span["text"].strip()) for span in line["spans"])
    return chars.most_common(1)[0][0] if chars else (1, 0)


def make_upright(doc):
    """Make every page upright without a /Rotate entry."""
    for page in doc:
        if page.rotation:
            page.remove_rotation()
        rotation = UPRIGHT_ROTATION.get(main_text_direction(page), 0)
        if rotation:
            page.set_rotation(rotation)
            page.remove_rotation()


def upright_pdf(input_path):
    with pymupdf.open(input_path) as doc:
        make_upright(doc)
        return doc.tobytes()
