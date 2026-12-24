"""Leaves the hidden slides out of the converter's own copy of a .pptx, because x2t prints them like all others."""
import re
import shutil
import sys
import zipfile
from pathlib import Path

PRESENTATION = "ppt/presentation.xml"
RELATIONS = "ppt/_rels/presentation.xml.rels"
ROOT_TAG = re.compile(rb"<(?:\w+:)?sld\b[^>]*>")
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


def prepare(source: Path):
    """Whether slides were left out. A deck with only hidden slides stays as it is."""
    changed = source.with_suffix(".shown")
    try:
        with zipfile.ZipFile(source) as pptx:
            if max(pptx.getinfo(n).file_size for n in (PRESENTATION, RELATIONS)) > MAX_PART:
                return False
            hidden, count = hidden_slides(pptx)
            if not hidden or len(hidden) == count:
                return False
            xml = pptx.read(PRESENTATION)
            for i in hidden:
                xml = re.sub(rb"""<((?:\w+:)?)sldId\b[^>]*?\s\w+:id=["']%s["'][^>]*?(?:/>|>.*?</\1sldId>)""" % re.escape(i),
                             b"", xml, flags=re.S)
            with zipfile.ZipFile(changed, "w", zipfile.ZIP_DEFLATED) as copy:
                for item in pptx.infolist():
                    if item.filename == PRESENTATION:
                        copy.writestr(item, xml)
                    else:
                        with pptx.open(item) as original, copy.open(item, "w") as place:
                            shutil.copyfileobj(original, place)
        changed.replace(source)
        return True
    except Exception as problem:
        # Never the message, which may hold text of the document
        print(f"hidden slides not left out: {type(problem).__name__}", file=sys.stderr, flush=True)
        return False
