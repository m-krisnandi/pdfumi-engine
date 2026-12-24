"""Store letter shapes once when a PDF holds many small parts of the same font, as design programs write them.

Every font keeps its own names, widths and text. Only the file with the shapes is shared.
"""
import io
import struct

import pymupdf
from fontTools.ttLib import TTFont

SAME = ("cvt ", "fpgm", "prep")  # Tables that change how a shape is drawn
CHECKED = 40  # Dots per inch of the pages that are compared afterwards


class Part:
    """The shapes in one font file, by glyph number."""

    def __init__(self, data):
        font = TTFont(io.BytesIO(data), lazy=True)
        read = font.reader
        self.tables = {tag: read[tag] for tag in read.keys()}
        long = struct.unpack(">h", self.tables["head"][50:52])[0]
        places = self.tables["loca"]
        count = struct.unpack(">H", self.tables["maxp"][4:6])[0]
        places = struct.unpack(f">{count + 1}{'L' if long else 'H'}", places[:(count + 1) * (4 if long else 2)])
        shapes = self.tables["glyf"]
        scale = 1 if long else 2
        self.shapes = {n: shapes[a * scale:b * scale] for n, (a, b) in enumerate(zip(places, places[1:])) if b > a}
        measured = struct.unpack(">H", self.tables["hhea"][34:36])[0]
        widths = self.tables["hmtx"]
        last = widths[4 * measured - 4:4 * measured - 2]
        self.widths = {n: widths[4 * n:4 * n + 4] if n < measured
                       else last + widths[4 * measured + 2 * (n - measured):][:2].ljust(2, b"\0") for n in self.shapes}
        self.kind = self.tables["head"][18:20], *(self.tables.get(tag) for tag in SAME)
        self.count = count

    def agrees(self, other):
        return self.kind == other.kind and all(other.shapes.get(n, shape) == shape and other.widths.get(n, self.widths[n]) == self.widths[n]
                                               for n, shape in self.shapes.items())

    def add(self, other):
        self.shapes.update(other.shapes)
        self.widths.update(other.widths)
        if other.count > self.count:
            self.count = other.count
        # The limits that a reader makes room for
        self.tables["maxp"] = self.tables["maxp"][:4] + b"".join(
            max(self.tables["maxp"][n:n + 2], other.tables["maxp"][n:n + 2]) for n in range(4, len(self.tables["maxp"]), 2))

    def file(self):
        places, shapes = [0], bytearray()
        for n in range(self.count):
            shapes += self.shapes.get(n, b"")
            shapes += b"\0" * (-len(shapes) % 4)
            places.append(len(shapes))
        tables = {tag: data for tag, data in self.tables.items() if tag in ("head", "hhea", "maxp", *SAME)}
        tables["glyf"], tables["loca"] = bytes(shapes), struct.pack(f">{len(places)}L", *places)
        tables["hmtx"] = b"".join(self.widths.get(n, b"\0\0\0\0") for n in range(self.count))
        tables["head"] = tables["head"][:50] + struct.pack(">h", 1) + tables["head"][52:]
        tables["hhea"] = tables["hhea"][:34] + struct.pack(">H", self.count)
        start, result = 12 + 16 * len(tables), b""
        power = 1 << (len(tables).bit_length() - 1)
        index = struct.pack(">4sHHHH", b"\0\1\0\0", len(tables), power * 16, power.bit_length() - 1, (len(tables) - power) * 16)
        for tag, data in sorted(tables.items()):
            padded = data + b"\0" * (-len(data) % 4)
            total = sum(struct.unpack(f">{len(padded) // 4}L", padded)) & 0xffffffff
            index += struct.pack(">4sLLL", tag.encode(), total, start + len(result), len(data))
            result += padded
        return index + result


def share(source):
    """The PDF with shared shapes, or the same bytes when that wins nothing or changes how a page looks."""
    with pymupdf.open(stream=source, filetype="pdf") as doc:
        groups, files = {}, {}
        for xref in range(1, doc.xref_length()):
            # Other fonts find their shapes through a table inside the file
            if doc.xref_get_key(xref, "Subtype")[1] != "/CIDFontType2":
                continue
            kind, value = doc.xref_get_key(xref, "FontDescriptor")
            holder = int(value.split()[0]) if kind == "xref" else xref
            path = "FontFile2" if kind == "xref" else "FontDescriptor/FontFile2"
            kind, value = doc.xref_get_key(holder, path)
            if kind == "xref":
                files.setdefault(int(value.split()[0]), []).append((holder, path, doc.xref_get_key(xref, "BaseFont")[1].split("+")[-1]))
        if len(files) < 2:
            return source
        for file, users in files.items():
            try:
                part = Part(doc.xref_stream(file))
            except Exception:  # A damaged font stays as it is
                continue
            for group in groups.setdefault(users[0][2], []):
                if part.agrees(group[0]):
                    group[0].add(part)
                    group[1].append(file)
                    break
            else:
                groups[users[0][2]].append((part, [file]))
        for part, members in (group for found in groups.values() for group in found):
            if len(members) < 2:
                continue
            data = part.file()
            doc.update_stream(members[0], data)
            doc.xref_set_key(members[0], "Length1", str(len(data)))
            for file in members[1:]:
                for holder, path, _ in files[file]:
                    doc.xref_set_key(holder, path, f"{members[0]} 0 R")
        result = doc.tobytes(garbage=3, deflate=True, use_objstms=1)
    if len(result) >= len(source):
        return source
    with pymupdf.open(stream=source, filetype="pdf") as before, pymupdf.open(stream=result, filetype="pdf") as after:
        for old, new in zip(before, after):
            if old.get_pixmap(dpi=CHECKED).samples != new.get_pixmap(dpi=CHECKED).samples or old.get_text() != new.get_text():
                return source
    return result
