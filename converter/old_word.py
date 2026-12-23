"""Works around two mistakes x2t makes with .doc files, in the converter's own copy.

Both changes only replace bytes in place, so the file keeps its size. Names are from Microsoft's [MS-DOC].
"""
import struct
from pathlib import Path

import olefile

PAGE = 512
CLX, SECTIONS, CHARACTER_PAGES, PARAGRAPH_PAGES = 33, 6, 12, 13
ALIGNMENT_ON_PAGE, ALIGNMENT, RIGHT_TO_LEFT = 0x2403, 0x2461, 0x2441


def add_last_paragraph(file: Path):
    """Adds the paragraph a .doc must end with. Word always writes it, but TextEdit leaves it out after a table, and
    x2t then crashes. False when the file has another problem or no room."""
    return _edit(file, _repair)


def align_right_to_left(file: Path):
    """x2t swaps left and right in right-to-left paragraphs, so this swaps them first. False when there are none."""
    return _edit(file, _swap_sides)


def _edit(file, change):
    """Leaves the file as it was when the change says False or fails."""
    original = file.read_bytes()
    try:
        with olefile.OleFileIO(str(file), write_mode=True) as word:
            document = bytearray(word.openstream("WordDocument").read())
            flags = struct.unpack_from("<H", document, 10)[0]
            name = "1Table" if flags & 0x200 else "0Table"
            table = bytearray(word.openstream(name).read())
            # Encrypted, or not the layout used since Word 97
            if flags & 0x100 or struct.unpack_from("<H", document, 32)[0] != 14 \
                    or struct.unpack_from("<H", document, 62)[0] != 22 or not change(document, table):
                return False
            word.write_stream("WordDocument", bytes(document))
            word.write_stream(name, bytes(table))
            return True
    except (OSError, ValueError, IndexError, struct.error, NotImplementedError):
        file.write_bytes(original)
        return False


def _place(document, index):
    return struct.unpack_from("<2I", document, 154 + 8 * index)


def _swap_sides(document, table):
    offset, length = _place(document, PARAGRAPH_PAGES)
    count = (length - 4) // 8
    swap = set()
    for number in struct.unpack_from(f"<{count}I", table, offset + 4 * (count + 1)):
        page = number * PAGE
        runs = document[page + PAGE - 1]
        for run in range(runs):
            at = page + 2 * document[page + 4 * (runs + 1) + 13 * run]
            if at == page:
                continue
            size = 2 * document[at] - 1 if document[at] else 2 * document[at + 1]
            start = at + 1 if document[at] else at + 2
            settings = dict(_settings(document, start + 2, start + size))
            if RIGHT_TO_LEFT in settings and document[settings[RIGHT_TO_LEFT]] == 1:
                swap.update(settings[code] for code in (ALIGNMENT_ON_PAGE, ALIGNMENT) if code in settings)
    # Paragraphs can share their settings, hence the set
    swap = [at for at in swap if document[at] in (0, 2)]
    for at in swap:
        document[at] = 2 - document[at]
    return bool(swap)


def _settings(document, at, end):
    """The code and place of the value of each paragraph setting."""
    while at + 2 < end:
        code = struct.unpack_from("<H", document, at)[0]
        at += 2
        yield code, at
        kind = code >> 13
        if kind == 6:
            at += struct.unpack_from("<H", document, at)[0] + 1 if code == 0xD608 else document[at] + 1
        else:
            at += (1, 1, 2, 4, 2, 2, 0, 3)[kind]


def _repair(document, table):
    characters, *others = struct.unpack_from("<8i", document, 76)
    # Footnotes, headers and so on come after the text and would all have to move
    if characters < 1 or any(others):
        return False

    start, length = _place(document, CLX)
    if table[start] != 2 or struct.unpack_from("<I", table, start + 1)[0] != length - 5:
        return False
    start += 5
    pieces = (length - 5 - 4) // 12
    first, last = struct.unpack_from("<2I", table, start + 4 * (pieces - 1))
    position = struct.unpack_from("<I", table, start + 4 * (pieces + 1) + 8 * (pieces - 1) + 2)[0]
    if last != characters:
        return False
    if position & 0x40000000:
        width, end = 1, (position & 0x3FFFFFFF) // 2 + last - first
    else:
        width, end = 2, position + 2 * (last - first)
    cell, paragraph = (mark.to_bytes(width, "little") for mark in (7, 13))
    if document[end - width:end] != cell or any(document[end:end + width]) or end % PAGE + width > PAGE \
            or not end % PAGE:
        return False
    new_end = end + width

    changes = []
    for index, entry in ((CHARACTER_PAGES, 1), (PARAGRAPH_PAGES, 13)):
        offset, length = _place(document, index)
        count = (length - 4) // 8
        page = struct.unpack_from("<I", table, offset + 4 * (2 * count))[0] * PAGE
        runs = document[page + PAGE - 1]
        if struct.unpack_from("<I", table, offset + 4 * count)[0] != end \
                or struct.unpack_from("<I", document, page + 4 * runs)[0] != end or page <= end < page + PAGE:
            return False
        changes.append((offset + 4 * count, page, runs, entry))
    sections, length = _place(document, SECTIONS)
    section_end = sections + 4 * ((length - 4) // 16)
    if struct.unpack_from("<I", table, section_end)[0] != characters:
        return False

    # The new paragraph gets the default style: an entry of zeros
    _, page, runs, entry = changes[1]
    entries = page + 4 * (runs + 1)
    used = [document[entries + entry * run] * 2 for run in range(runs)]
    if entries + entry * runs + 4 + entry > page + min([at for at in used if at] + [PAGE - 1]):
        return False
    old = bytes(document[entries:entries + entry * runs])
    struct.pack_into("<I", document, entries, new_end)
    document[entries + 4:entries + 4 + len(old) + entry] = old + bytes(entry)
    document[page + PAGE - 1] = runs + 1
    # The mark looks like the text before it
    struct.pack_into("<I", document, changes[0][1] + 4 * changes[0][2], new_end)

    document[end:new_end] = paragraph
    for at in (changes[0][0], changes[1][0]):
        struct.pack_into("<I", table, at, new_end)
    struct.pack_into("<I", table, section_end, characters + 1)
    struct.pack_into("<I", table, start + 4 * pieces, characters + 1)
    struct.pack_into("<i", document, 76, characters + 1)
    struct.pack_into("<I", document, 28, new_end)
    return True
