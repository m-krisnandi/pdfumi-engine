"""
Makes glyph_shapes.tsv.gz, with which `glyph_text` finds the letters of a glyph from its shape. Run it by hand:
python3 build_glyph_shapes.py font-or-folder... The table holds a fingerprint for each shape, and nothing of the fonts.

Give it only fonts whose licence allows it. The table here comes from Noto (Sans, Serif, Kufi Arabic, Naskh Arabic, and
the Arabic, Hebrew and Myanmar ones), Carlito, Caladea and DejaVu, as Ubuntu ships them. Not from Microsoft or Apple fonts.
"""
import glob
import gzip
import os
import re
import sys

from fontTools.ttLib import TTCollection, TTFont

from glyph_text import TABLE, letters_of, shape_of

ASIAN = re.compile("[\u2e80-\ud7ff\uf900-\ufaff\uff00-\uffef\U00020000-\U0003ffff]")  # Too many to keep


def fonts_in(paths):
    for path in paths:
        for file in sorted(glob.glob(os.path.join(path, "*"))) if os.path.isdir(path) else [path]:
            if file.lower().endswith((".ttc", ".otc")):
                yield from TTCollection(file).fonts
            elif file.lower().endswith(".ttf"):
                yield TTFont(file)


def main():
    shapes = {}
    for font in fonts_in(sys.argv[1:]):
        if "glyf" not in font or not font.getBestCmap():
            continue
        if "zawgyi" in (font["name"].getDebugName(4) or "").lower():
            continue  # The same shapes as a Unicode font, with the old codes
        glyphs = font.getGlyphSet()
        for name, text in letters_of(font).items():
            shape = shape_of(glyphs, name)
            if shape and text.strip() and not ASIAN.search(text):
                shapes.setdefault(shape, {}).setdefault(text, set()).add(name)
    lines = []
    for shape, texts in sorted(shapes.items()):
        # The names are only needed to tell letters apart that look the same
        parts = [text + "".join("\x1f" + name for name in sorted(names)) if len(texts) > 1 else text for text, names in sorted(texts.items())]
        lines.append(shape.hex() + "\t" + "\x1e".join(parts))
    with open(TABLE, "wb") as file, gzip.GzipFile(fileobj=file, mode="wb", mtime=0) as packed:
        packed.write("\n".join(lines).encode())
    print(len(shapes), "shapes,", sum(len(texts) > 1 for texts in shapes.values()), "with several letters,", os.path.getsize(TABLE), "bytes")


if __name__ == "__main__":
    main()
