"""Turn the heavy line work of a page, such as a pattern of thousands of dots, into a picture in the same place.

Text, photos and light drawings stay as they are, and so does the order in which everything is drawn.
"""
import hashlib
import re
import zlib

import numpy as np
import pymupdf

HEAVY = 15_000  # Compressed bytes of line work that are worth a picture
NAME = "PDFumiDrawing"
TOKEN = re.compile(rb"\(|%[^\r\n]*|/[^\s/<>\[\](){}%]*|<<|>>|<[^>]*>|[A-Za-z'\"][A-Za-z0-9*'\"]*")
IN_STRING = re.compile(rb"\\.|[()]", re.S)
END_OF_IMAGE = re.compile(rb"\sEI(?=[\s/]|$)")

PATH = {b"m", b"l", b"c", b"v", b"y", b"h", b"re"}
PAINT = {b"f", b"F", b"f*", b"S", b"s", b"B", b"B*", b"b", b"b*"}
SHOW = {b"Tj", b"TJ", b"'", b'"'}
DRAWN, STATE, OTHER = "drawn", "state", "other"


class Unreadable(ValueError):
    pass


class Item:
    """A part of the page: something drawn, a setting for what follows, or a group with parts of its own."""

    def __init__(self, kind, start, end, parts=None, matrix=None, setting=None):
        self.kind, self.start, self.end, self.parts, self.matrix = kind, start, end, parts, matrix
        self.setting = setting  # The bytes to keep when only the settings matter


def operators(data):
    """(operator, where its operands start, where it ends) for a whole page."""
    place = start = 0
    while found := TOKEN.search(data, place):
        token, place = found[0], found.end()
        if token == b"(":
            depth = 1
            while depth:
                inner = IN_STRING.search(data, place)
                if not inner:
                    raise Unreadable("a string without an end")
                depth += {b"(": 1, b")": -1}.get(inner[0], 0)
                place = inner.end()
        elif token[:1] in b"%/<>" or token in (b"true", b"false", b"null"):
            continue
        else:
            if token == b"BI":
                begin = re.compile(rb"\sID\s").search(data, place)
                end = END_OF_IMAGE.search(data, begin.end()) if begin else None
                if not end:
                    raise Unreadable("a picture without an end")
                place = end.end()
            yield token, start, place
            start = place


def numbers(data):
    return [float(n) for n in re.findall(rb"[-+.\d]+", data)]


def parts_of(data, plain):
    """The parts of a page. plain says for the name of a setting whether it draws in the ordinary way, or None."""
    root = Item(OTHER, 0, len(data), [], pymupdf.Identity)
    groups, matrix, normal, saved = [root], pymupdf.Matrix(1, 1), True, []
    path = clip = text = None

    def add(kind, start, end, setting=None):
        groups[-1].parts.append(Item(kind, start, end, matrix=pymupdf.Matrix(matrix), setting=setting))

    for name, start, end in operators(data):
        if text is not None:
            if name not in SHOW:
                text.append(data[start:end])
            if name == b"Tr" and int(numbers(data[start:end])[-1]) > 3:
                raise Unreadable("text as an edge")
            if name == b"ET":
                add(OTHER, began, end, b" ".join(text))
                text = None
            continue
        if name in PATH:
            path = start if path is None else path
        elif name in (b"W", b"W*"):
            clip = True
        elif name in PAINT or name == b"n":
            start = start if path is None else path
            if clip:
                # What is drawn and an edge at the same time is rare, so it stays
                add(OTHER, start, end, data[start:end] if name == b"n" else None)
                if name != b"n":
                    raise Unreadable("a drawing as an edge")
            elif name != b"n":
                add(DRAWN if normal else OTHER, start, end, b"")
            path = clip = None
        elif name == b"sh":
            add(DRAWN if normal else OTHER, start, end, b"")
        elif name == b"q":
            saved.append((matrix, normal))
            groups.append(Item(OTHER, start, end, [], pymupdf.Matrix(matrix), b""))
        elif name == b"Q":
            if len(groups) == 1:
                raise Unreadable("a group that never began")
            group = groups.pop()
            group.end = end
            # Edges inside a group end with it
            if any(p.kind == DRAWN for p in group.parts) and all(
                    p.kind != OTHER or (p.parts is None and p.setting and p.setting.rstrip().endswith(b"n")) for p in group.parts):
                group.kind = DRAWN
            groups[-1].parts.append(group)
            matrix, normal = saved.pop()
        elif name == b"BT":
            text, began = [data[start:end]], start
        elif name in (b"Do", b"BI", b"BMC", b"BDC", b"EMC", b"MP", b"DP", b"BX", b"EX"):
            add(OTHER, start, end, b"")
        else:
            if name == b"cm":
                matrix = pymupdf.Matrix(*numbers(data[start:end])[-6:]) * matrix
            elif name == b"gs":
                known = plain(re.findall(rb"/([^\s]+)", data[start:end])[-1].decode("latin1"))
                normal = normal if known is None else known
            add(STATE, start, end, data[start:end])
    if len(groups) > 1 or text is not None:
        raise Unreadable("a group that never ends")
    return root


def is_heavy(data, first, last):
    return last.end - first.start > HEAVY and len(zlib.compress(data[first.start:last.end], 1)) > HEAVY


def heavy_runs(group, data, before=()):
    """(settings before it, parts) for each run of line work that is worth a picture."""
    parts = group.parts

    def settings(number):
        return [*before, *(p.setting for p in parts[:number] if p.setting)]

    def checked(run):
        while run and parts[run[0]].kind != DRAWN:
            run = run[1:]
        while run and parts[run[-1]].kind != DRAWN:
            run = run[:-1]
        if run and is_heavy(data, parts[run[0]], parts[run[-1]]):
            yield settings(run[0]), parts[run[0]:run[-1] + 1]
    run, together = [], False
    for number, part in enumerate(parts):
        # A shape that is heavy by itself does not take the simple boxes and lines around it along
        alone = part.kind == DRAWN and is_heavy(data, part, part)
        if part.kind == OTHER or alone != together:
            yield from checked(run)
            run = []
        together = alone
        if part.kind != OTHER:
            run.append(number)
        elif part.parts is not None:
            yield from heavy_runs(part, data, [*settings(number), b"q"])
    yield from checked(run)


def ordinary(doc, page):
    """A function that says whether a named setting mixes colours in the ordinary way."""
    known = {}

    def plain(name):
        if name not in known:
            holder, path = resources(doc, page, "ExtGState")
            kind, value = doc.xref_get_key(holder, f"{path}{name}")
            read = (lambda key: doc.xref_get_key(int(value.split()[0]), key)[1]) if kind == "xref" \
                else (lambda key: doc.xref_get_key(holder, f"{path}{name}/{key}")[1])
            mode, mask = read("BM"), read("SMask")
            known[name] = False if mode not in ("null", "/Normal", "/Compatible") or mask not in ("null", "/None") \
                else True if mode != "null" or mask != "null" else None
        return known[name]
    return plain


def resources(doc, page, kind):
    """(object, start of the key) of a group of resources of a page."""
    if doc.xref_get_key(page.xref, "Resources")[0] == "null":
        above = page.xref
        while (up := doc.xref_get_key(above, "Parent"))[0] == "xref":
            above = int(up[1].split()[0])
            found = doc.xref_get_key(above, "Resources")
            if found[0] != "null":
                doc.xref_set_key(page.xref, "Resources", found[1])
                break
    holder, path = page.xref, "Resources/"
    found = doc.xref_get_key(holder, "Resources")
    if found[0] == "xref":
        holder, path = int(found[1].split()[0]), ""
    found = doc.xref_get_key(holder, path + kind)
    if found[0] == "xref":
        return int(found[1].split()[0]), ""
    return holder, f"{path}{kind}/"


def add_picture(doc, pixels, known):
    """The object of a picture from (height, width, 4) values, or None when nothing can be seen."""
    alpha = pixels[:, :, 3]
    seen = alpha > 0
    colours = pixels[:, :, :3].astype(np.float32)
    colours = np.clip(np.round(colours / np.maximum(alpha, 1)[:, :, None] * 255), 0, 255).astype(np.uint8)
    strong = colours[alpha > 128] if (alpha > 128).any() else colours[seen]
    usual = np.median(strong, axis=0).astype(np.uint8)
    if np.abs(strong.astype(int) - usual).max() <= 3:
        colours = np.broadcast_to(usual, (1, 1, 3))  # One colour everywhere, and the shape is in the edge
    else:
        colours[~seen] = usual

    def store(values, space, extra=""):
        height, width = values.shape[:2]
        data = values.tobytes()
        key = (hashlib.sha1(data).digest(), width, height, extra)
        if key not in known:
            xref = known[key] = doc.get_new_xref()
            doc.update_object(xref, f"<</Type/XObject/Subtype/Image/Width {width}/Height {height}/ColorSpace/{space}"
                                    f"/BitsPerComponent 8{extra}>>")
            doc.update_stream(xref, data)
        return known[key]
    edge = "" if (alpha == 255).all() else f"/SMask {store(alpha, 'DeviceGray')} 0 R"
    return store(np.ascontiguousarray(colours), "DeviceRGB", edge)


def draw(doc, page, settings, parts, data, dpi):
    """(values, place on the page) of a run of line work."""
    whole = page.get_contents()
    try:
        xref = doc.get_new_xref()
        doc.update_object(xref, "<<>>")
        doc.update_stream(xref, b"\n".join([*settings, data[parts[0].start:parts[-1].end]]))
        page.set_contents(xref)
        pixmap = doc[page.number].get_pixmap(dpi=dpi, alpha=True, annots=False, colorspace=pymupdf.csRGB)
    finally:
        doc.xref_set_key(page.xref, "Contents", "[" + " ".join(f"{x} 0 R" for x in whole) + "]")
        doc.update_stream(xref, b" ")
    pixels = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width, 4)
    rows, columns = (np.flatnonzero(pixels[:, :, 3].any(axis=axis)) for axis in (1, 0))
    if not len(rows):
        return None, None
    top, bottom, left, right = rows[0], rows[-1] + 1, columns[0], columns[-1] + 1
    zoom = dpi / 72
    place = pymupdf.Rect(left / zoom, top / zoom, right / zoom, bottom / zoom) * ~page.transformation_matrix
    return pixels[top:bottom, left:right], place


def flatten(doc, dpi_of):
    """Replaces the heavy line work of all pages. Returns the pages that changed."""
    changed, known, usual = [], {}, None
    for page in doc:
        data = page.read_contents()
        if len(data) < HEAVY or len(zlib.compress(data, 1)) < HEAVY or page.rotation \
                or doc.xref_get_key(page.xref, "UserUnit")[0] != "null":
            continue
        try:
            runs = list(heavy_runs(parts_of(data, ordinary(doc, page)), data))
        except (Unreadable, IndexError, ValueError):
            continue
        pieces, done = [], 0
        for settings, parts in runs:
            pixels, place = draw(doc, page, settings, parts, data, round(dpi_of(page)))
            pieces.append(data[done:parts[0].start])
            if pixels is not None:
                picture = add_picture(doc, pixels, known)
                holder, path = resources(doc, page, "XObject")
                doc.xref_set_key(holder, f"{path}{NAME}{picture}", f"{picture} 0 R")
                if usual is None:
                    usual = doc.get_new_xref()
                    doc.update_object(usual, "<</Type/ExtGState/ca 1/CA 1/BM/Normal/SMask/None>>")
                holder, path = resources(doc, page, "ExtGState")
                doc.xref_set_key(holder, f"{path}{NAME}", f"{usual} 0 R")
                back = ~parts[0].matrix if abs(parts[0].matrix.a * parts[0].matrix.d - parts[0].matrix.b * parts[0].matrix.c) > 1e-12 else None
                if back is None:
                    pieces.append(data[parts[0].start:parts[-1].end])
                    done = parts[-1].end
                    continue
                pieces.append(("\nq /%s gs %s cm %.4f 0 0 %.4f %.4f %.4f cm /%s%d Do Q\n" % (
                    NAME, " ".join(f"{n:.8f}" for n in back), place.width, place.height, place.x0, min(place.y0, place.y1),
                    NAME, picture)).encode())
            pieces.append(b"\n" + b"\n".join(p.setting for p in parts if p.kind == STATE) + b"\n")
            done = parts[-1].end
        if runs:
            xref = doc.get_new_xref()
            doc.update_object(xref, "<<>>")
            doc.update_stream(xref, b"".join(pieces) + data[done:])
            page.set_contents(xref)
            changed.append(page.number)
    return changed
