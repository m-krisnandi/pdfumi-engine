"""
Right-to-left pages in Word. pdf2docx only knows pages that run from left to right, so it gets such a page
as in a mirror. Its first column, its indents and its first cell then are the ones on the right, which is
also how Word counts them in a paragraph, table or section that runs from right to left.
"""
import copy
import re

from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from writing_order import RTL

FLIPPED = {"left": "right", "right": "left"}
# Latin text inside a line, from its first letter to its last letter or digit, and dates such as 24/12/2026,
# which Word would turn around in right-to-left text
LATIN = re.compile(r"[A-Za-z\u00c0-\u024f](?:[^\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]*[A-Za-z0-9\u00c0-\u024f])?|\d+(?:/\d+)+")
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"


def mirror(raw):
    """Mirrors all boxes of a page as pdf2docx reads it. The letters keep the order of the text."""
    width = raw["width"]

    def turned(item):
        if "bbox" in item:
            x0, y0, x1, y1 = item["bbox"]
            item["bbox"] = (width - x1, y0, width - x0, y1)
        if "start" in item:
            # A line that is drawn from one point to another, still with the left point first
            (x0, y0), (x1, y1) = item["start"], item["end"]
            item["start"], item["end"] = sorted([(width - x0, y0), (width - x1, y1)])

    for shape in raw["shapes"]:
        turned(shape)
    for block in raw["blocks"]:
        turned(block)
        for line in block.get("lines", []):
            turned(line)
            for span in line["spans"]:
                turned(span)
                for char in span["chars"]:
                    turned(char)


def text_in(element):
    return "".join(text.text or "" for text in element.iter(qn("w:t")))


def switch(parent, name, on):
    """Sets or removes a property such as `w:bidi`. `tidy` puts it in its place."""
    for old in parent.findall(qn(name)):
        parent.remove(old)
    if on:
        parent.append(OxmlElement(name))


def turn_paragraph(properties):
    """Left and right of a paragraph change sides."""
    align = properties.find(qn("w:jc"))
    if align is not None:
        align.set(qn("w:val"), FLIPPED.get(align.get(qn("w:val")), align.get(qn("w:val"))))
    indent = properties.find(qn("w:ind"))
    if indent is not None:
        left, right = indent.attrib.pop(qn("w:left"), None), indent.attrib.pop(qn("w:right"), None)
        for name, value in (("w:left", right), ("w:right", left)):
            if value is not None:
                indent.set(qn(name), value)


def finish(document, elements, mirrored):
    """Marks what runs from right to left on one page. `elements` are the parts of the body made for it."""
    width = document.sections[-1].page_width
    own = [section for element in elements for section in element.iter(qn("w:sectPr"))]
    # The first new section end closes the page before
    for section in own[1:] + [document.element.body.sectPr] if len(own) else [document.element.body.sectPr]:
        switch(section, "w:bidi", mirrored)
        grid = section.find(qn("w:docGrid"))
        if mirrored and grid is not None:
            grid.addprevious(section.find(qn("w:bidi")))
        margin = section.find(qn("w:pgMar"))
        if mirrored and margin is not None:
            left, right = margin.get(qn("w:left")), margin.get(qn("w:right"))
            margin.set(qn("w:left"), right)
            margin.set(qn("w:right"), left)
    for element in elements:
        for paragraph in [element] if element.tag == qn("w:p") else element.iter(qn("w:p")):
            finish_paragraph(paragraph, mirrored)
        if mirrored:
            for table in element.iter(qn("w:tblPr")):
                switch(table, "w:bidiVisual", True)
            for place in element.iter(WP + "anchor"):
                offset = place.find(f"{WP}positionH/{WP}posOffset")
                if offset is not None:
                    offset.text = str(width - int(offset.text) - int(place.find(WP + "extent").get("cx")))


def finish_fixed(elements):
    """Texts with a place of their own only need the look of their right-to-left words."""
    for element in elements:
        for paragraph in element.iter(qn("w:p")):
            if paragraph.find(qn("w:pPr") + "/" + qn("w:bidi")) is not None:
                for run in list(paragraph.iter(qn("w:r"))):
                    split_run(run)


def finish_paragraph(paragraph, mirrored):
    text = text_in(paragraph)
    letters = [char for char in text if char.isalpha()]
    foreign = sum(bool(RTL.match(char)) for char in letters)
    # A line in Arabic can hold a long English name, so its first letter counts as much as the most letters
    rtl = foreign > 0 and (foreign * 2 >= len(letters) or bool(RTL.match(letters[0]))) or mirrored and not letters
    if not rtl and not mirrored and not foreign:
        return
    properties = paragraph.get_or_add_pPr()
    if rtl != mirrored:
        turn_paragraph(properties)
        if mirrored:
            align = properties.find(qn("w:jc"))
            if align is not None and align.get(qn("w:val")) == "right" and len(text) > 60:
                align.set(qn("w:val"), "left")
    switch(properties, "w:bidi", rtl)
    if foreign or rtl:
        for run in list(paragraph.iter(qn("w:r"))):
            split_run(run)
        last = [text for text in paragraph.iter(qn("w:t")) if text.text][-1:]
        for text in last:
            text.text = text.text.rstrip(" ")


def split_run(run):
    """Word reads the size, weight and font of right-to-left text from properties of their own."""
    texts = run.findall(qn("w:t"))
    if len(texts) != 1:
        return
    text = texts[0].text or ""
    pieces, end = [], 0
    for found in LATIN.finditer(text):
        pieces += [(text[end:found.start()], True), (found[0], False)]
        end = found.end()
    pieces = [piece for piece in pieces + [(text[end:], True)] if piece[0]]
    after = run
    for number, (piece, rtl) in enumerate(pieces):
        made = run if number == 0 else copy.deepcopy(original)
        if number == 0:
            original = copy.deepcopy(run)
        else:
            after.addnext(made)
            after = made
        own = made.find(qn("w:t"))
        own.text = piece
        own.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        if rtl:
            mark_rtl(made.get_or_add_rPr())


def mark_rtl(properties):
    for name, complex_name in (("w:b", "w:bCs"), ("w:i", "w:iCs"), ("w:sz", "w:szCs")):
        plain = properties.find(qn(name))
        switch(properties, complex_name, plain is not None)
        if plain is not None:
            for key, value in plain.attrib.items():
                properties.find(qn(complex_name)).set(key, value)
    fonts = properties.find(qn("w:rFonts"))
    if fonts is not None and fonts.get(qn("w:ascii")):
        fonts.set(qn("w:cs"), fonts.get(qn("w:ascii")))
    switch(properties, "w:rtl", True)
