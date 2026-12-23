"""Makes fonts that stand in for the Japanese fonts of Word, which this server may not have.

Lines are as high as the font says, so a stand-in with other measures moves everything below it, up to a page more.
These copies of free fonts get the measures of the font that they stand in for. The vertical ones have their letters
turned to the left: word_pages.py writes a vertical page lying down and turns the whole page to the right.

The copies have names of their own, as the licences ask (Noto: OFL, IPA: IPA Font License), and stay on the server.
"""
import sys
from pathlib import Path

from fontTools.misc.transform import Transform
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.transformPen import TransformPen
from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTCollection, TTFont

YU, MS, UI = (0.880, 0.222), (0.859, 0.141), (1.060, 0.210)
# Name: (file, face, bold, (ascent, descent), vertical)
FONTS = {
    "PDFumi Yu Gothic": [("NotoSansCJK-Regular.ttc", "Noto Sans CJK JP", False, YU, False),
                         ("NotoSansCJK-Bold.ttc", "Noto Sans CJK JP Bold", True, YU, False)],
    "PDFumi Yu Mincho": [("NotoSerifCJK-Regular.ttc", "Noto Serif CJK JP", False, YU, False),
                         ("NotoSerifCJK-Bold.ttc", "Noto Serif CJK JP Bold", True, YU, False)],
    "PDFumi MS Gothic": [("ipag.ttf", None, False, MS, False)],
    "PDFumi MS PGothic": [("ipagp.ttf", None, False, MS, False)],
    "PDFumi UI Gothic": [("ipagp.ttf", None, False, UI, False)],
    "PDFumi MS Mincho": [("ipam.ttf", None, False, MS, False)],
    "PDFumi MS PMincho": [("ipamp.ttf", None, False, MS, False)],
    "PDFumi Gothic Vertical": [("NotoSansCJK-Regular.ttc", "Noto Sans CJK JP", False, MS, True)],
    "PDFumi Mincho Vertical": [("NotoSerifCJK-Regular.ttc", "Noto Serif CJK JP", False, MS, True)],
}
# Letters that stand upright in vertical text
UPRIGHT = [(0x2E80, 0x9FFF), (0xF900, 0xFAFF), (0xFE30, 0xFE4F), (0xFF01, 0xFF60), (0xFFE0, 0xFFE6), (0x2460, 0x24FF),
           (0x25A0, 0x266F), (0x2015, 0x2015), (0x2025, 0x2026), (0x2190, 0x2193)]


def is_upright(code):
    return any(first <= code <= last for first, last in UPRIGHT)


def open_face(path, face):
    if face is None:
        return TTFont(path)
    return next(font for font in TTCollection(path).fonts if font["name"].getDebugName(4) == face)


def vertical_forms(font):
    """{glyph: its form in vertical text}"""
    table, forms = font["GSUB"].table, {}
    for record in table.FeatureList.FeatureRecord:
        if record.FeatureTag == "vert":
            for index in record.Feature.LookupListIndex:
                for part in table.LookupList.Lookup[index].SubTable:
                    forms.update(getattr(getattr(part, "ExtSubTable", part), "mapping", {}))
    return forms


def stand_up(font):
    """Turn the upright letters to the left, around the middle of their square."""
    forms, cmap = vertical_forms(font), font.getBestCmap()
    cff = font["CFF "].cff
    top, glyphs, unit = cff.topDictIndex[0], font.getGlyphSet(), font["head"].unitsPerEm
    turn = Transform(0, 1, -1, 0, 0.5 * unit + 0.38 * unit, 0.38 * unit - 0.5 * unit)
    drawn = {}
    for code, name in cmap.items():
        if is_upright(code) and name not in drawn:
            pen = T2CharStringPen(font["hmtx"][name][0], glyphs)
            glyphs[forms.get(name, name)].draw(TransformPen(pen, turn))
            drawn[name] = pen
    for name, pen in drawn.items():
        old = top.CharStrings[name]
        new = pen.getCharString(private=old.private, globalSubrs=cff.GlobalSubrs)
        # The width stands in the outline, as a difference from the usual one
        new.decompile()
        usual, nominal = old.private.defaultWidthX, old.private.nominalWidthX
        first = pen._width
        new.program = ([] if first == usual else [first - nominal]) + new.program[1:]
        old.program, old.bytecode = new.program, None


def make(source, target, family, bold, measures, vertical):
    font = source
    if vertical:
        stand_up(font)
    options = Options(layout_features=[] if vertical else ["kern", "liga"], notdef_outline=True, glyph_names=False,
                      hinting=False, name_IDs=["*"], drop_tables=["VORG", "vhea", "vmtx", "BASE", "DSIG"])
    subsetter = Subsetter(options)
    subsetter.populate(unicodes=[code for code in font.getBestCmap() if code < 0x2FFFF])
    subsetter.subset(font)
    unit = font["head"].unitsPerEm
    up, down = (round(value * unit) for value in measures)
    head, mark = font["hhea"], font["OS/2"]
    head.ascent, head.descent, head.lineGap = up, -down, 0
    mark.sTypoAscender, mark.sTypoDescender, mark.sTypoLineGap = up, -down, 0
    mark.usWinAscent, mark.usWinDescent = up, down
    style = "Bold" if bold else "Regular"
    names = {1: family, 2: style, 4: f"{family} {style}", 6: f"{family}-{style}".replace(" ", "")}
    table = font["name"]
    table.names = [record for record in table.names if record.nameID in (0, 5, 7, 13, 14)]
    for number, text in names.items():
        table.setName(text, number, 3, 1, 0x409)
        table.setName(text, number, 1, 0, 0)
    if "CFF " in font:
        cff = font["CFF "].cff
        cff.fontNames = [names[6]]
        cff.topDictIndex[0].FullName, cff.topDictIndex[0].FamilyName = names[4], family
    font.save(target)


def main(sources, target):
    files = {path.name: path for folder in sources for path in Path(folder).rglob("*.tt[cf]")}
    Path(target).mkdir(parents=True, exist_ok=True)
    for family, faces in FONTS.items():
        for file, face, bold, measures, vertical in faces:
            name = f"{family.replace(' ', '')}{'-Bold' if bold else ''}.{'ttf' if face is None else 'otf'}"
            make(open_face(files[file], face), Path(target) / name, family, bold, measures, vertical)
            print(name, flush=True)


if __name__ == "__main__":
    main(sys.argv[2:], sys.argv[1])
