"""
Burmese in the old Zawgyi encoding, as Unicode. Zawgyi uses the numbers of Unicode for other signs, so programs that do
not know it show wrong signs. ICU, which the image has for other programs, brings the rules of the Unicode Consortium.
"""
import ctypes
import glob
import re

CONSONANT = "[\u1000-\u102a\u103f\u104e\u106a\u106b\u106e\u106f\u1086\u108f\u1090\u1091]"
E, OLD_ASAT = "\u1031", "\u1039"
# The ra in its widths. It stands before its consonant in Zawgyi.
OLD_RA = "[\u103b\u107e-\u1084]"
# In Unicode U+1039 always joins two consonants. In Zawgyi it ends a syllable, so many other signs follow it.
OLD = re.compile(f"{OLD_ASAT}(?![\u1000-\u102a\u103f\u1050-\u1055\u105a-\u105d\u1061\u1065\u1066\u106e-\u1070\u1075-\u1081])"
                 f"|(?<![\u1000-\u109f])(?:{E}?)\u103b(?={CONSONANT})")
# In Unicode the e follows its consonant, in Zawgyi a consonant follows the e. U+103A ends a syllable in Unicode, and is a ya
# in Zawgyi, which needs a vowel for a tone.
NEW = re.compile(f"[\u1000-\u102a\u103b-\u103e\u1075-\u1081]{E}(?=[\u102b-\u1030\u1032-\u103a\u104a\u104b\\s]|$)|(?<!{E}[\u1000-\u109f])\u103a[\u1037\u1038]|\u1037\u103a")
SYLLABLE = re.compile(f"{E}?{OLD_RA}?{CONSONANT}[^{CONSONANT[1:-1]}{E}{OLD_RA[1:-1]}]*|[^{CONSONANT[1:-1]}{E}{OLD_RA[1:-1]}]+|.")
BURMESE = re.compile("[\u1000-\u109f]")
NUMBER = re.compile("[\u1040-\u1049]+[\u104a\u104b]?$")
NEW_FONT = "Myanmar Text"  # Comes with Windows, and Macs know a font to show in its place
AFOREMENTIONED = "\u104e\u1004\u103a\u1038"
ROOM = 6
UNICODE_FONTS = set()  # Fonts that `glyph_text` knows by their shapes. None of them is a Zawgyi font.


def is_old(text):
    """True for Zawgyi, False for Unicode, None if the text does not tell."""
    old, new = len(OLD.findall(text)), len(NEW.findall(text))
    if old > 2 * new:
        return True
    return False if new else None


class Icu:
    """The rules, or nothing where the library is missing."""
    opened = None

    def __init__(self):
        self.rules = None
        for path in glob.glob("/usr/lib/*/libicui18n.so.*") + glob.glob("/usr/lib/libicui18n.so.*"):
            version = path.rsplit(".so.", 1)[1]
            if not version.isdigit():
                continue
            library = ctypes.CDLL(path)
            opening = getattr(library, f"utrans_openU_{version}")
            opening.restype = ctypes.c_void_p
            self.change = getattr(library, f"utrans_transUChars_{version}")
            failed = ctypes.c_int(0)
            name = "Zawgyi-my"
            self.rules = opening((ctypes.c_uint16 * (len(name) + 1))(*map(ord, name), 0), len(name), 0, None, 0, None, ctypes.byref(failed))
            if self.rules and failed.value <= 0:
                return
            self.rules = None

    @classmethod
    def get(cls):
        cls.opened = cls.opened or cls()
        return cls.opened

    def unicode(self, text):
        space = len(text) * ROOM + 16
        letters = (ctypes.c_uint16 * space)(*map(ord, text))
        length, end, failed = ctypes.c_int32(len(text)), ctypes.c_int32(len(text)), ctypes.c_int(0)
        self.change(ctypes.c_void_p(self.rules), letters, ctypes.byref(length), space, 0, ctypes.byref(end), ctypes.byref(failed))
        if failed.value > 0:
            raise ValueError(f"ICU error {failed.value}")
        # Many people typed the whole word after the sign that already stands for it
        return "".join(map(chr, letters[:length.value])).replace(AFOREMENTIONED + AFOREMENTIONED[1:], AFOREMENTIONED)


def can_convert():
    return bool(Icu.get().rules)


def to_unicode(text):
    """[(number of old letters, their text in Unicode)] in the order of the text, a syllable or a longer part at a time."""
    icu, result = Icu.get(), []
    for word in re.findall(r"\s+|\S+", text):
        # The rules take the 4 of a numbered list for the sign that looks like it
        if not BURMESE.search(word) or NUMBER.match(word) or max(map(ord, word)) > 0xffff:
            result.append((len(word), word))
            continue
        parts = SYLLABLE.findall(word)
        # A rule can look at the syllable beside its own, so only what comes out the same in both ways may be cut
        whole, single = icu.unicode(word), [icu.unicode(part) for part in parts]
        result += zip(map(len, parts), single) if "".join(single) == whole else [(len(word), whole)]
    return result


def plain_name(font):
    """MuPDF takes the name of a font from the PDF or from the font, which spell it in their own ways, and shortens long ones."""
    return re.sub("[^a-z0-9]", "", re.sub("^[A-Z]{6}[+]", "", font).lower())[:26]


def fonts_of(doc):
    """The names of the fonts with Zawgyi. A font draws only one encoding, so all its text in the document tells."""
    if not hasattr(doc, "zawgyi_fonts"):
        texts = {}
        for page in doc:
            if BURMESE.search(page.get_text()):
                for block in page.get_text("dict", flags=0)["blocks"]:
                    for line in block["lines"]:
                        for span in line["spans"]:
                            texts.setdefault(span["font"], []).append(span["text"])
        old = {font: is_old(" ".join(parts)) for font, parts in texts.items() if BURMESE.search("".join(parts))}
        doc.zawgyi_fonts = {font for font, found in old.items() if found or found is None and "zawgyi" in font.lower()}
    return {font for font in doc.zawgyi_fonts if plain_name(font) not in UNICODE_FONTS}


def mend(blocks, page):
    """Changes the lines of a page from `get_text("rawdict")` that are in Zawgyi."""
    fonts = fonts_of(page.parent) if can_convert() else ()
    for line in (line for block in blocks for line in block.get("lines", []) if fonts):
        mend_line(line, fonts)


def mend_line(line, fonts):
    spans, run = [], []
    for span in line["spans"] + [None]:
        if span and span["font"] in fonts:
            run.append(span)
            continue
        if run:
            spans += converted(run)
            run = []
        if span:
            spans.append(span)
    line["spans"] = spans


def converted(spans):
    pairs = [(char, number) for number, span in enumerate(spans) for char in span["chars"]]
    result, at = [{**span, "font": NEW_FONT, "chars": []} for span in spans], 0
    for length, text in to_unicode("".join(char["c"] for char, _ in pairs)):
        own = pairs[at:at + length]
        at += length
        if text == "".join(char["c"] for char, _ in own):
            for char, number in own:
                result[number]["chars"].append(char)
            continue
        # The signs of a syllable stand over, under and around each other, so its letters share its place
        boxes = [char["bbox"] for char, _ in own]
        left, right = min(box[0] for box in boxes), max(box[2] for box in boxes)
        top, bottom = min(box[1] for box in boxes), max(box[3] for box in boxes)
        first, number = own[0]
        for place, letter in enumerate(text):
            start, end = (left + (right - left) * n / len(text) for n in (place, place + 1))
            result[number]["chars"].append(
                {**first, "c": letter, "bbox": (start, top, end, bottom), "origin": (start, first["origin"][1])})
    return [span for span in result if span["chars"]]
