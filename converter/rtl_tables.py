"""Turns tables that run from right to left around in the converter's own copy, because x2t draws the first column on
the left. The first cell of a row becomes the last one, with its borders and its share of the width."""
import copy

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
OPPOSITE = {"left": "right", "right": "left", "start": "end", "end": "start"}
OFF = ("0", "false", "off")


def turn_word_tables(root, styles=None):
    """Whether tables of this part of a Word document changed. Its styles may get copies for them."""
    changed = False
    for table in root.iter(W + "tbl"):
        settings = table.find(W + "tblPr")
        visual = settings.find(W + "bidiVisual") if settings is not None else None
        if visual is None or visual.get(W + "val") in OFF:
            continue
        settings.remove(visual)
        turn_word_table(table, settings, styles)
        changed = True
    return changed


def number(parent, tag, usual=0):
    found = parent.find(W + tag) if parent is not None else None
    return int(found.get(W + "val", usual)) if found is not None else usual


def reverse(parent, tags):
    """Turn around the order of these children, which keep their places among the others."""
    places = [n for n, child in enumerate(parent) if child.tag in tags]
    for place, child in zip(places, [parent[n] for n in reversed(places)]):
        parent[place] = child


def swap_names(parent, *names):
    for name in names:
        borders = parent.find(W + name) if parent is not None else None
        if borders is None:
            continue
        for child in borders:
            side = child.tag.removeprefix(W)
            child.tag = W + OPPOSITE.get(side, side)
        # Word wants the sides in this order
        order = ["top", "left", "start", "bottom", "right", "end"]
        borders[:] = sorted(borders, key=lambda child: order.index(child.tag.removeprefix(W)) if child.tag.removeprefix(W) in order else 9)


def turn_word_table(table, settings, styles):
    grid = table.find(W + "tblGrid")
    columns = len(grid.findall(W + "gridCol")) if grid is not None else 0
    if grid is not None:
        reverse(grid, {W + "gridCol"})
    # The side at which it stands is the one where its rows start
    place = settings.find(W + "jc")
    if place is None:
        place = settings.makeelement(W + "jc", {W + "val": "left"})
        after = ("tblStyle", "tblpPr", "tblOverlap", "tblStyleRowBandSize", "tblStyleColBandSize", "tblW")
        at = max((n for n, child in enumerate(settings) if child.tag.removeprefix(W) in after), default=-1)
        settings.insert(at + 1, place)
    place.set(W + "val", {"left": "right", "start": "right", "right": "left", "end": "left"}.get(place.get(W + "val"), place.get(W + "val")))
    swap_names(settings, "tblBorders", "tblCellMar")
    for look in settings.findall(W + "tblLook"):
        first, last = look.get(W + "firstColumn"), look.get(W + "lastColumn")
        if first is not None and last is not None:
            look.set(W + "firstColumn", last)
            look.set(W + "lastColumn", first)
        elif look.get(W + "val"):
            bits = int(look.get(W + "val"), 16)
            look.set(W + "val", f"{bits & ~0x180 | (bits & 0x80) << 1 | (bits & 0x100) >> 1:04X}")
    style = settings.find(W + "tblStyle")
    if style is not None and styles is not None:
        style.set(W + "val", turned_style(styles, style.get(W + "val")))
    for row in table.findall(W + "tr"):
        cells = [cell for child in row for cell in ([child] if child.tag == W + "tc" else child.iter(W + "tc") if child.tag == W + "sdt" else [])]
        own = row.find(W + "trPr")
        before, after = number(own, "gridBefore"), number(own, "gridAfter")
        used = before + after + sum(number(cell.find(W + "tcPr"), "gridSpan", 1) for cell in cells)
        after += max(columns - used, 0)
        if before or after:
            if own is None:
                own = row.makeelement(W + "trPr", {})
                row.insert(next((n + 1 for n, child in enumerate(row) if child.tag == W + "tblPrEx"), 0), own)
            widths = {name: own.find(W + name) for name in ("wBefore", "wAfter")}
            for name in ("gridBefore", "gridAfter", "wBefore", "wAfter"):
                for old in own.findall(W + name):
                    own.remove(old)
            new = [own.makeelement(W + name, {W + "val": str(count)}) for name, count in (("gridBefore", after), ("gridAfter", before)) if count]
            for name, old in (("wBefore", widths["wAfter"]), ("wAfter", widths["wBefore"])):
                if old is not None:
                    old.tag = W + name
                    new.append(old)
            own[:0] = new
        reverse(row, {W + "tc", W + "sdt"})
        for cell in cells:
            swap_names(cell.find(W + "tcPr"), "tcBorders", "tcMar")


def turned_style(styles, name):
    """The name of a copy of this style for a table that was turned around."""
    new = name + "PDFumiTurned"
    if any(style.get(W + "styleId") == new for style in styles.iter(W + "style")):
        return new
    style = next((style for style in styles.iter(W + "style") if style.get(W + "styleId") == name), None)
    if style is None:
        return name
    made = copy.deepcopy(style)
    made.set(W + "styleId", new)
    made.attrib.pop(W + "default", None)
    title = made.find(W + "name")
    if title is not None:
        title.set(W + "val", new)
    based = made.find(W + "basedOn")
    if based is not None and based.get(W + "val") != name:
        based.set(W + "val", turned_style(styles, based.get(W + "val")))
    swaps = {"firstCol": "lastCol", "neCell": "nwCell", "seCell": "swCell"}
    swaps |= {other: one for one, other in swaps.items()}
    for part in made.iter(W + "tblStylePr"):
        part.set(W + "type", swaps.get(part.get(W + "type"), part.get(W + "type")))
    for part in made.iter():
        if part.tag in (W + "tblPr", W + "tcPr"):
            swap_names(part, "tblBorders", "tblCellMar", "tcBorders", "tcMar")
    styles.append(made)
    return new


def turn_slide_tables(root):
    """Whether tables of this slide changed."""
    changed = False
    for table in root.iter(A + "tbl"):
        settings = table.find(A + "tblPr")
        if settings is None or settings.get("rtl", "0") in OFF:
            continue
        del settings.attrib["rtl"]
        first, last = settings.attrib.pop("firstCol", None), settings.attrib.pop("lastCol", None)
        for name, value in (("lastCol", first), ("firstCol", last)):
            if value is not None:
                settings.set(name, value)
        grid = table.find(A + "tblGrid")
        if grid is not None:
            grid[:] = [*reversed(grid.findall(A + "gridCol")), *(child for child in grid if child.tag != A + "gridCol")]
        for row in table.findall(A + "tr"):
            # The cells that a wide cell covers come after it
            groups = []
            for cell in row.findall(A + "tc"):
                if cell.get("hMerge", "0") not in OFF and groups:
                    groups[-1].append(cell)
                else:
                    groups.append([cell])
                look = cell.find(A + "tcPr")
                left, right = (look.find(A + side) if look is not None else None for side in ("lnL", "lnR"))
                for line, side in ((left, "lnR"), (right, "lnL")):
                    if line is not None:
                        line.tag = A + side
                if left is not None and right is not None:
                    a, b = list(look).index(left), list(look).index(right)
                    look[a], look[b] = right, left
            others = [child for child in row if child.tag != A + "tc"]
            row[:] = [cell for group in reversed(groups) for cell in group] + others
        changed = True
    return changed
