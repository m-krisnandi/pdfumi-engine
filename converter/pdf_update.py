"""Reads the PDFs that x2t writes, and adds changed objects at their end, as an update of the file."""
import re
import zlib


class Pdf:
    def __init__(self, path):
        self.path, self.data = path, path.read_bytes()
        self.places = {}
        self.start = int(re.findall(rb"startxref\s+(\d+)", self.data)[-1])
        start, trailer = self.start, None
        while start is not None:
            head, rows = self.stream_at(start)
            trailer = trailer or head
            widths = [int(n) for n in re.search(rb"/W \[ (\d+) (\d+) (\d+) \]", head).groups()]
            index = [int(n) for n in re.search(rb"/Index \[([\d ]+)\]", head)[1].split()]
            at = 0
            for first, count in zip(index[::2], index[1::2]):
                for number in range(first, first + count):
                    kind, place = rows[at:at + widths[0]], rows[at + widths[0]:at + widths[0] + widths[1]]
                    if int.from_bytes(kind, "big") == 1:
                        self.places.setdefault(number, int.from_bytes(place, "big"))
                    at += sum(widths)
            before = re.search(rb"/Prev (\d+)", head)
            start = int(before[1]) if before else None
        self.size = int(re.search(rb"/Size (\d+)", trailer)[1])
        self.trailer = b"\n".join(found[0] for found in (re.search(rb"/%s \d+ 0 R" % key, trailer) for key in (b"Root", b"Info")) if found)

    def object(self, number):
        """What stands before the stream or the end of the object."""
        start = self.places[number]
        start = re.compile(rb"\s*%d 0 obj\s*" % number).match(self.data, start).end()
        return self.data[start:re.compile(rb"\bstream\r?\n|\bendobj\b").search(self.data, start).start()]

    def stream(self, number):
        return self.stream_at(self.places[number])[1]

    def stream_at(self, place):
        start = re.compile(rb"\bstream\r?\n").search(self.data, place)
        head = self.data[place:start.start()]
        if b"/FlateDecode" not in head or b"/DecodeParms" in head:
            raise ValueError("not a stream that x2t writes")
        return head, zlib.decompressobj().decompress(self.data[start.end():])

    def update(self, objects):
        """Add these objects: {number: bytes, or (bytes,) for the content of a stream}."""
        added, rows, index = b"\n", b"", b""
        for number, content in sorted(objects.items()):
            rows += bytes([1]) + (len(self.data) + len(added)).to_bytes(5, "big") + b"\0\0"
            index += b"%d 1 " % number
            if isinstance(content, tuple):
                packed = zlib.compress(content[0])
                content = b"<<\n/Filter /FlateDecode\n/Length %d\n>>\nstream\r\n" % len(packed) + packed + b"\nendstream"
            added += b"%d 0 obj\n" % number + content.strip() + b"\nendobj\n"
        start = len(self.data) + len(added)
        packed = zlib.compress(rows + bytes([1]) + start.to_bytes(5, "big") + b"\0\0")
        added += (b"%d 0 obj\n<<\n/Type /XRef\n/Filter /FlateDecode\n/Index [ %s%d 1 ]\n/W [ 1 5 2 ]\n/Size %d\n%s\n/Prev %d\n"
                  b"/Length %d\n>>\nstream\r\n") % (self.size, index, self.size, self.size + 1, self.trailer, self.start, len(packed))
        added += packed + b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % start
        with open(self.path, "ab") as file:
            file.write(added)
