"""Writes down which letters each glyph of the installed fonts stands for, for the fonts with Hebrew, Arabic or
Burmese letters. pdf_letters.py needs it, and the server itself has no fontTools. Runs when the image is built."""
import collections
import itertools
import json
import re
import sys
import unicodedata
from pathlib import Path

from fontTools.ttLib import TTFont

from pdf_letters import SCRIPTS, font_key

MOST = 8  # A glyph with more readings than this is a dot or another part of many letters


def plain(char):
    """Forms of Arabic letters for one place in a word mean the letter itself."""
    if re.match("[\ufb1d-\ufdff\ufe70-\ufefc]", char):
        return unicodedata.normalize("NFKC", char).strip() or char
    return char


def readings(font):
    """{glyph name: its texts, the most direct first}"""
    result = {}
    for code, glyph in sorted(font.getBestCmap().items(), key=lambda item: (plain(chr(item[0])) != chr(item[0]), item[0])):
        add(result, glyph, plain(chr(code)))
    if "GSUB" not in font:
        return result
    single, joined, parted = [], [], []
    for lookup in font["GSUB"].table.LookupList.Lookup:
        for table in lookup.SubTable:
            table = getattr(table, "ExtSubTable", table)
            kind = type(table).__name__
            if kind == "SingleSubst":
                single += table.mapping.items()
            elif kind == "AlternateSubst":
                single += [(glyph, other) for glyph, others in table.alternates.items() for other in others]
            elif kind == "MultipleSubst":
                parted += table.mapping.items()
            elif kind == "LigatureSubst":
                joined += [((first, *ligature.Component), ligature.LigGlyph)
                           for first, ligatures in table.ligatures.items() for ligature in ligatures]
    for _ in range(6):
        # Another form of one letter is closer to the letter than a ligature that happens to look like it
        while any([add(result, form, text) for glyph, form in single for text in list(result.get(glyph, ()))]):
            pass
        new = {}
        for glyphs, ligature in joined:
            if ligature not in result and all(glyph in result for glyph in glyphs):
                for texts in itertools.islice(itertools.product(*(result[glyph][:2] for glyph in glyphs)), MOST):
                    add(new, ligature, "".join(texts))
        new = new or parts(result, parted)
        if not new:
            break
        result.update(new)
    return result


def parts(result, parted):
    """Glyphs that only appear when a glyph is taken apart stand for what the other parts leave over."""
    votes = {}
    for glyph, others in parted:
        unknown = [n for n, other in enumerate(others) if other not in result]
        if glyph not in result or len(unknown) != 1:
            continue
        at, text = unknown[0], result[glyph][0]
        before, after = ("".join(result[other][0] for other in some) for some in (others[:at], others[at + 1:]))
        if len(before + after) <= len(text) and text.startswith(before) and text.endswith(after):
            votes.setdefault(others[at], collections.Counter())[text[len(before):len(text) - len(after)]] += 1
    return {glyph: [count.most_common(1)[0][0]] for glyph, count in votes.items()}


def add(result, glyph, text):
    texts = result.setdefault(glyph, [])
    if text in texts or len(texts) >= MOST:
        return False
    texts.append(text)
    return True


def table_of(path):
    font = TTFont(path, lazy=True)
    codes = font.getBestCmap() or {}
    if "glyf" not in font or "space" not in font.getReverseGlyphMap() and 32 not in codes:
        return None
    if not any(SCRIPTS.match(chr(code)) for code in codes):
        return None
    numbers = font.getReverseGlyphMap()
    letters = {numbers[glyph]: texts for glyph, texts in readings(font).items()}
    return {"space": numbers[codes[32]], "letters": letters}


def main(fonts, target):
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    made = {}
    for path in sorted(Path(fonts).rglob("*.ttf")):
        table = table_of(path)
        if table:
            key = font_key(path.read_bytes())
            # Two fonts that cannot be told apart are not worth a guess
            made[key] = table if made.get(key, table) == table else None
    for key, table in made.items():
        if table:
            (target / f"{key}.json").write_text(json.dumps(table, ensure_ascii=False, separators=(",", ":")), "utf-8")
    print(f"letters of {len(made)} fonts")


if __name__ == "__main__":
    main(*sys.argv[1:])
