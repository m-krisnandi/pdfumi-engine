"""Changes the font table that allfontsgen wrote, so Japanese text gets Japanese letter shapes.

For characters that a document's own font lacks, the table names one font per range of characters. For Chinese
and Japanese characters that is the Hong Kong face, which puts "、" and "。" in the middle of the line. Word's
default Japanese fonts are not on this server, so most Japanese documents were drawn that way.
"""
import json
import re
import sys

KANA_AND_PUNCTUATION = range(0x3000, 0x3100)


def patch(script):
    names = re.findall(r'^\["([^"]+)",', script, flags=re.M)
    japanese = names.index("Noto Sans CJK JP")
    # The IPA fonts and the stand-ins for Word's fonts are only for documents that ask for them
    others = {number for number, name in enumerate(names) if name == "Noto Sans CJK HK" or name.startswith(("IPA", "PDFumi "))}

    def japanese_ranges(table):
        numbers = json.loads(table[2])
        result = []
        for first, last, font in zip(numbers[::3], numbers[1::3], numbers[2::3]):
            in_block = first in KANA_AND_PUNCTUATION and last in KANA_AND_PUNCTUATION
            result += [first, last, japanese if in_block or font in others else font]
        return table[1] + json.dumps(result, separators=(",", ":"))

    script, found = re.subn(r'(window\["__fonts_ranges"\] = )(\[.*?\])', japanese_ranges, script, flags=re.S)
    if not found:
        raise ValueError("no font ranges found")
    return script


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as file:
        patched = patch(file.read())
    with open(sys.argv[1], "w", encoding="utf-8") as file:
        file.write(patched)
