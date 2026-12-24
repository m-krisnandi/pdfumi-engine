"""Prepares the converter's own copy of a .pptx: leaves out the hidden slides, which x2t prints like all others, and
turns tables from right to left around, which x2t draws from left to right."""
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import rtl_tables
import word_pages

PRESENTATION = "ppt/presentation.xml"
RELATIONS = "ppt/_rels/presentation.xml.rels"
ROOT_TAG = re.compile(rb"<(?:\w+:)?sld\b[^>]*>")
SLIDE = re.compile(r"ppt/slides/[^/]+\.xml")
RIGHT_TO_LEFT = re.compile(rb"""<(?:\w+:)?tblPr\b[^>]*\srtl=["'](?:1|true)["']""")
MAX_PART = 50 * 1024 * 1024


def is_hidden(pptx, name):
    with pptx.open(name) as part:
        root = ROOT_TAG.search(part.read(20000))
    return bool(root and re.search(rb"""\sshow=["'](?:0|false)["']""", root[0]))


def hidden_slides(pptx):
    """The relation ids of the hidden slides, and how many slides there are."""
    targets = {}
    for element in re.findall(rb"<Relationship\b[^>]*>", pptx.read(RELATIONS)):
        values = dict(re.findall(rb"""\b(Id|Target)=["']([^"']*)["']""", element))
        targets[values.get(b"Id")] = values.get(b"Target", b"").decode()
    ids = re.findall(rb"""<(?:\w+:)?sldId\b[^>]*?\s\w+:id=["']([^"']+)["']""", pptx.read(PRESENTATION))
    names = set(pptx.namelist())
    paths = {i: targets[i].lstrip("/") if targets[i].startswith("/") else "ppt/" + targets[i] for i in ids if i in targets}
    return [i for i, path in paths.items() if path in names and is_hidden(pptx, path)], len(ids)


def without_hidden(pptx):
    """The presentation without its hidden slides, or None."""
    if max(pptx.getinfo(n).file_size for n in (PRESENTATION, RELATIONS)) > MAX_PART:
        return None
    hidden, count = hidden_slides(pptx)
    if not hidden or len(hidden) == count:
        return None
    xml = pptx.read(PRESENTATION)
    for i in hidden:
        xml = re.sub(rb"""<((?:\w+:)?)sldId\b[^>]*?\s\w+:id=["']%s["'][^>]*?(?:/>|>.*?</\1sldId>)""" % re.escape(i),
                     b"", xml, flags=re.S)
    return xml


def turned_tables(pptx):
    """The slides that have tables from right to left, with these tables turned around."""
    result = {}
    for item in pptx.infolist():
        if SLIDE.fullmatch(item.filename) and item.file_size <= MAX_PART:
            text = pptx.read(item)
            if RIGHT_TO_LEFT.search(text):
                word_pages.keep_prefixes(text)
                root = ElementTree.fromstring(text)
                if rtl_tables.turn_slide_tables(root):
                    result[item.filename] = word_pages.with_namespaces(root, text)
    return result


def attempt(step, pptx, usual):
    try:
        return step(pptx) or usual
    except Exception as problem:
        # Never the message, which may hold text of the document
        print(f"{step.__name__}: {type(problem).__name__}", file=sys.stderr, flush=True)
        return usual


def prepare(source: Path):
    """Whether the copy changed. A deck with only hidden slides keeps them."""
    try:
        with zipfile.ZipFile(source) as pptx:
            changed = attempt(turned_tables, pptx, {})
            presentation = attempt(without_hidden, pptx, None)
        if presentation:
            changed[PRESENTATION] = presentation
        word_pages.rewrite(source, changed)
        return bool(changed)
    except Exception as problem:
        print(f"slides not prepared: {type(problem).__name__}", file=sys.stderr, flush=True)
        return False
