"""
Finds the tables and paragraphs of a page. Ruling lines and filled areas show the cells of a table;
where they are missing, the alignment of the text does.
"""
import re
from bisect import bisect_right

from page_content import Line, Piece, trimmed

# In points: edges this close are the same edge
SNAP = 3
TOUCH = 3
MIN_CELL = 3.5
# More lines than this are a drawing, and looking for tables in it would take very long
MAX_LINES = 6000

BULLET = re.compile(r"^[•◦▪▫■□●○‣⁃∙·➢➤✓✔❖–—*o\-]$")
BULLET_START = re.compile(r"^([•◦▪▫■□●○‣⁃∙·➢➤✓✔❖]|[-–—*]\s|\(?(\d{1,2}|[a-zA-Z])[.)]\s)")
NUMBERED = re.compile(r"^\(?(\d{1,3}|[a-zA-Z]|[ivxIVX]{1,4})[.)]$")
CURRENCY_ONLY = re.compile(r"^(Rp\.?|IDR|US\$|USD|S\$|SGD|EUR|GBP|JPY|MYR|RM|[$€£¥])$", re.IGNORECASE)
VALUE = re.compile(r"^[-(]?\s*(Rp\.?|IDR|USD|[$€£¥])?\s*[-−]?[\d][\d.,/:-]*\s*(%|\)|CR|DB|DR|K|D)?$", re.IGNORECASE)


class Cell:
    __slots__ = ("row", "col", "rows", "cols", "x0", "y0", "x1", "y1", "lines", "fill", "borders")

    def __init__(self, row, col, rows, cols, box):
        self.row, self.col, self.rows, self.cols = row, col, rows, cols
        self.x0, self.y0, self.x1, self.y1 = box
        self.lines, self.fill, self.borders = [], None, {}


class Table:
    def __init__(self, xs, ys, cells, ruled):
        self.xs, self.ys, self.cells, self.ruled = xs, ys, cells, ruled
        self.top, self.bottom = ys[0], ys[-1]
        self.left, self.right = xs[0], xs[-1]


class Text:
    """A paragraph outside a table."""

    def __init__(self, lines, left, right, fill=None):
        self.lines, self.left, self.right, self.fill = lines, left, right, fill
        self.top = min(piece.y0 for line in lines for piece in line)
        self.bottom = max(piece.y1 for line in lines for piece in line)


def cluster(values, gap=SNAP):
    """The middle of each group of values that lie close together."""
    groups = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] <= gap:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group) / len(group) for group in groups]


def join_lines(lines):
    """Pieces of one ruling line, such as the borders of neighbouring cells, become one line."""
    joined = []
    for line in sorted(lines, key=lambda l: (round(l.at), l.start)):
        for index in range(len(joined) - 1, max(-1, len(joined) - 40), -1):
            other = joined[index]
            if (abs(other.at - line.at) <= 1 and line.start <= other.end + 1.5 and other.start <= line.end + 1.5
                    and other.color == line.color and abs(other.width - line.width) < 0.3
                    and other.drawn == line.drawn):
                joined[index] = other._replace(start=min(other.start, line.start), end=max(other.end, line.end))
                break
        else:
            joined.append(line)
    return joined


def covered(lines, at, start, end):
    """The line that runs along most of this edge, preferring a visible one."""
    best = None
    total = 0
    for line in lines:
        if abs(line.at - at) > SNAP:
            continue
        length = min(line.end, end) - max(line.start, start)
        if length <= 0:
            continue
        total += length if line.drawn else 0
        if best is None or (line.drawn, length) > (best[0].drawn, best[1]):
            best = (line, length)
    if best and max(best[1], total) >= 0.5 * (end - start):
        return best[0]
    return None


def find_groups(across, down, fills):
    """Lines and filled areas that touch each other, as lists of (across, down, fills)."""
    boxes = [(l.start, l.at, l.end, l.at) for l in across] + [(l.at, l.start, l.at, l.end) for l in down]
    boxes += [(f.x0, f.y0, f.x1, f.y1) for f in fills]
    parent = list(range(len(boxes)))

    def root(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    order = sorted(range(len(boxes)), key=lambda i: boxes[i][1])
    active = []
    for index in order:
        x0, y0, x1, y1 = boxes[index]
        active = [i for i in active if boxes[i][3] + TOUCH >= y0]
        for other in active:
            if boxes[other][0] - TOUCH <= x1 and x0 - TOUCH <= boxes[other][2]:
                parent[root(other)] = root(index)
        active.append(index)
    groups = {}
    for index in range(len(boxes)):
        group = groups.setdefault(root(index), ([], [], []))
        if index < len(across):
            group[0].append(across[index])
        elif index < len(across) + len(down):
            group[1].append(down[index - len(across)])
        else:
            group[2].append(fills[index - len(across) - len(down)])
    return list(groups.values())


def join_open_tables(groups, pieces):
    """Lines of the same length above each other, without vertical ones, belong to one table."""
    single, rest = [], []
    for group in groups:
        (single if not group[1] and not group[2] and len(cluster([l.at for l in group[0]])) == 1 else rest).append(group)
    single.sort(key=lambda g: g[0][0].at)
    open_tables = []
    for group in single:
        start, end = min(l.start for l in group[0]), max(l.end for l in group[0])
        for other in open_tables:
            if abs(other[0] - start) < 6 and abs(other[1] - end) < 6:
                other[2].extend(group[0])
                break
        else:
            open_tables.append([start, end, list(group[0])])
    for start, end, lines in open_tables:
        ats = cluster([l.at for l in lines])
        inside = [p for p in pieces if start - 3 <= p.x0 and p.x1 <= end + 3 and ats[0] <= p.middle <= ats[-1]]
        rows = text_rows(inside)
        if len(ats) > 1 and sum(len(row) > 1 for row in rows) >= max(1, len(rows) / 3):
            rest.append((lines, [], []))
    return rest


def text_rows(pieces):
    """Pieces that stand on the same line, from top to bottom and left to right."""
    rows = []
    for piece in sorted(pieces, key=lambda p: (p.base, p.x0)):
        for row in rows[-3:]:
            if abs(row[0].base - piece.base) <= 0.35 * min(row[0].size, piece.size) and not piece.turn and all(
                    piece.x0 >= other.x1 - 1 or piece.x1 <= other.x0 + 1 for other in row):
                row.append(piece)
                break
        else:
            rows.append([piece])
    rows = [sorted(row, key=lambda p: p.x0) for row in rows]
    return sorted(rows, key=lambda row: min(p.base for p in row))


def text_columns(rows):
    """Where columns of aligned text begin and end, from the lines that hold more than one piece."""
    columns = []
    for row in sorted((row for row in rows if len(row) > 1), key=len, reverse=True):
        for piece in row:
            touching = [c for c in columns if piece.x0 < c[1] + 1 and piece.x1 > c[0] - 1]
            if not touching:
                columns.append([piece.x0, piece.x1])
            elif len(touching) == 1:
                # A long value must not swallow the space of its neighbour
                others = [c for c in columns if c is not touching[0]]
                low = max((c[1] for c in others if c[1] <= touching[0][0]), default=float("-inf"))
                high = min((c[0] for c in others if c[0] >= touching[0][1]), default=float("inf"))
                touching[0][0] = max(min(touching[0][0], piece.x0), low)
                touching[0][1] = min(max(touching[0][1], piece.x1), high)
    return sorted(columns)


def edges_between(columns):
    return [(left[1] + right[0]) / 2 for left, right in zip(columns, columns[1:])]


def row_edges(pieces, xs, top, bottom):
    """
    Edges between the rows that share one box, as in a bank statement with only vertical lines.
    Lines of a wrapped paragraph also stand below each other, so more than that must show the rows.
    """
    rows = text_rows([p for p in pieces if not p.turn])
    if len(rows) < 2:
        return []
    by_column = {}
    for row in rows:
        for piece in row:
            by_column.setdefault(bisect_right(xs, (piece.x0 + piece.x1) / 2), []).append(piece)
    filled = [column for column in by_column.values() if len(column) > 1]
    if len(by_column) < 2 or not filled:
        return []
    values = [c for c in filled if all(VALUE.match(p.text.strip()) for p in c)]
    if not values:
        return []
    # Every value starts a row. Lines without one continue the row above.
    key = max(values, key=len)
    starts = sorted(p.base for p in key)
    edges = []
    for base in starts[1:]:
        row = next(r for r in rows if any(abs(p.base - base) < 1 for p in r))
        above = [p.y1 for r in rows if r[0].base < base - 1 for p in r]
        edges.append((max(above) + min(p.y0 for p in row)) / 2 if above else min(p.y0 for p in row))
    return [e for e in edges if top + MIN_CELL < e < bottom - MIN_CELL]


def with_ends(values, low, high):
    """Add the outer edges where no line marks them."""
    values = list(values)
    if not values or low < values[0] - 6:
        values.insert(0, low)
    if high > values[-1] + 6:
        values.append(high)
    return values


def build_table(group, pieces):
    across, down, fills = group
    fills = [f for f in fills if f.x1 - f.x0 > 6 and f.y1 - f.y0 > 4]
    if not across and not down and not fills:
        return None
    x_low = min([l.start for l in across] + [l.at for l in down] + [f.x0 for f in fills])
    x_high = max([l.end for l in across] + [l.at for l in down] + [f.x1 for f in fills])
    y_low = min([l.start for l in down] + [l.at for l in across] + [f.y0 for f in fills])
    y_high = max([l.end for l in down] + [l.at for l in across] + [f.y1 for f in fills])
    if x_high - x_low < 10 or y_high - y_low < 6:
        return None
    own = [p for p in pieces if x_low - 3 <= (p.x0 + p.x1) / 2 <= x_high + 3 and y_low - 2 <= p.middle <= y_high + 2]
    if not own:
        return None

    xs = cluster([l.at for l in down])
    ys = cluster([l.at for l in across])
    across, down = list(across), list(down)
    # Areas of colour next to each other also show cells, unless lines already do
    use_x, use_y = len(xs) < 3, len(ys) < 3
    for fill in fills:
        if use_x:
            down += [Line(x, fill.y0, fill.y1, 0, fill.color, False, False) for x in (fill.x0, fill.x1)]
        if use_y:
            across += [Line(y, fill.x0, fill.x1, 0, fill.color, False, False) for y in (fill.y0, fill.y1)]
    # A coloured band without a line along one side still ends there
    for fill in fills if not (use_x and use_y) else ():
        if fill.color == (255, 255, 255):
            continue
        if not use_y and near(fill.x0, xs) and near(fill.x1, xs):
            for y in (fill.y0, fill.y1):
                if not near(y, ys, 4) and y_low < y < y_high:
                    across.append(Line(y, fill.x0, fill.x1, 0, fill.color, False, False))
                    ys = sorted(ys + [y])
        if not use_x and near(fill.y0, ys) and near(fill.y1, ys):
            for x in (fill.x0, fill.x1):
                if not near(x, xs, 4) and x_low < x < x_high:
                    down.append(Line(x, fill.y0, fill.y1, 0, fill.color, False, False))
                    xs = sorted(xs + [x])
    if use_x:
        xs = add_far(xs, cluster([e for f in fills for e in (f.x0, f.x1)]), 6)
    if use_y:
        ys = add_far(ys, cluster([e for f in fills for e in (f.y0, f.y1)]), 4)
    xs, ys = with_ends(xs, x_low, x_high), with_ends(ys, y_low, y_high)
    if len(xs) < 2 or len(ys) < 2:
        return None

    # A frame around text, or a banner
    if len(xs) == 2 and len(ys) == 2 and len(text_rows(own)) > 4:
        return None

    real_x, real_y = list(xs), list(ys)
    few = len(xs) <= 3
    for left, right in zip(real_x, real_x[1:]):
        # Text that stands apart within the same box is a column without a line
        inside = [p for p in own if left - 2 <= p.x0 and p.x1 <= right + 2 and not p.turn]
        rows = [[p for p in row] for row in text_rows(inside)]
        several = sum(len(row) > 1 for row in rows)
        if several >= (1 if few else 2) and several >= len(rows) / 4:
            xs += [e for e in edges_between(text_columns(rows)) if left + MIN_CELL < e < right - MIN_CELL]
    xs.sort()
    for top, bottom in zip(real_y, real_y[1:]):
        inside = [p for p in own if top <= p.middle < bottom]
        ys += row_edges(inside, xs, top, bottom)
    ys.sort()

    cells = merge_cells(xs, ys, set(real_x), set(real_y), across, down, own)
    table = Table(xs, ys, cells, True)
    place_text(table, own)
    if not any(cell.lines for cell in cells):
        return None
    for cell in cells:
        cell.fill = fill_of(cell, fills)
        for name, lines, at, start, end in (
                ("top", across, cell.y0, cell.x0, cell.x1), ("bottom", across, cell.y1, cell.x0, cell.x1),
                ("left", down, cell.x0, cell.y0, cell.y1), ("right", down, cell.x1, cell.y0, cell.y1)):
            line = covered(lines, at, start, end)
            if line and line.drawn:
                cell.borders[name] = line
    return table


def near(value, others, distance=SNAP):
    return any(abs(value - other) <= distance for other in others)


def add_far(values, others, distance):
    result = list(values)
    for other in others:
        if all(abs(other - value) > distance for value in result):
            result.append(other)
    return sorted(result)


def fill_of(cell, fills):
    area = (cell.x1 - cell.x0) * (cell.y1 - cell.y0)
    color = None
    for fill in fills:
        wide = min(cell.x1, fill.x1) - max(cell.x0, fill.x0)
        high = min(cell.y1, fill.y1) - max(cell.y0, fill.y0)
        if wide > 0 and high > 0 and wide * high >= 0.5 * area:
            color = fill.color
    return None if color == (255, 255, 255) else color


def merge_cells(xs, ys, real_x, real_y, across, down, pieces):
    """Boxes of the grid without a line between them are one cell."""
    rows, cols = len(ys) - 1, len(xs) - 1
    parent = {(r, c): (r, c) for r in range(rows) for c in range(cols)}

    def root(box):
        while parent[box] != box:
            box = parent[box]
        return box

    in_row = [[p for p in pieces if ys[r] <= p.middle < ys[r + 1]] for r in range(rows)]
    for r in range(rows):
        own = in_row[r]
        walls = [c for c in range(1, cols) if xs[c] in real_x and covered(down, xs[c], ys[r], ys[r + 1])]
        for start, stop in zip([0] + walls, walls + [cols]):
            inside = [p for p in own if not p.turn and xs[start] - 2 <= (p.x0 + p.x1) / 2 < xs[stop] + 2]
            # Text in several columns of a row without lines stays in its columns
            apart = any(len(line) > 1 for line in text_rows(inside))
            for c in range(start + 1, stop):
                edge = xs[c]
                crossing = any(p.x0 < edge - 2 and p.x1 > edge + 2 for p in inside)
                if crossing or (edge in real_x and not apart):
                    parent[root((r, c))] = root((r, c - 1))
    for c in range(cols):
        for r in range(rows - 1):
            edge = ys[r + 1]
            if edge in real_y and not covered(across, edge, xs[c], xs[c + 1]):
                parent[root((r + 1, c))] = root((r, c))

    while True:
        spans = {}
        for (r, c) in parent:
            box = spans.setdefault(root((r, c)), [r, c, r, c])
            box[0], box[1], box[2], box[3] = min(box[0], r), min(box[1], c), max(box[2], r), max(box[3], c)
        changed = False
        for key, (r0, c0, r1, c1) in spans.items():
            if r0 == r1 and c0 == c1:
                continue
            for r in range(r0, r1 + 1):
                for c in range(c0, c1 + 1):
                    if root((r, c)) != root(key):
                        parent[root((r, c))] = root(key)
                        changed = True
        if not changed:
            break
    return [Cell(r0, c0, r1 - r0 + 1, c1 - c0 + 1, (xs[c0], ys[r0], xs[c1 + 1], ys[r1 + 1]))
            for r0, c0, r1, c1 in sorted(spans.values())]


def place_text(table, pieces):
    """Move the text into the cells. The pieces that were used are left without characters."""
    owner = {(r, c): cell for cell in table.cells
             for r in range(cell.row, cell.row + cell.rows) for c in range(cell.col, cell.col + cell.cols)}
    rows, cols = len(table.ys) - 1, len(table.xs) - 1
    found = {}
    for piece in pieces:
        row = min(max(bisect_right(table.ys, piece.middle) - 1, 0), rows - 1)
        parts = {}
        for char in piece.chars:
            if piece.turn:
                middle = (piece.x0 + piece.x1) / 2
            else:
                middle = (char[0] + char[1]) / 2
            col = min(max(bisect_right(table.xs, middle) - 1, 0), cols - 1)
            parts.setdefault(id(owner[row, col]), (owner[row, col], []))[1].append(char)
        for cell, chars in parts.values():
            chars = trimmed(chars)
            if chars:
                found.setdefault(id(cell), (cell, []))[1].append(piece.part(chars))
        piece.chars = []
    for cell, own in found.values():
        if own[0].turn:
            cell.lines = [[p] for p in sorted(own, key=lambda p: p.x0 if p.turn == 90 else -p.x0)]
        else:
            cell.lines = text_rows(own)


def join_marks(rows):
    """A bullet or a currency sign belongs to the text that follows it."""
    result = []
    for row in rows:
        joined = []
        for piece in row:
            last = joined[-1] if joined else None
            if last is not None:
                text = last.text.strip()
                bullet = BULLET.match(text) or (NUMBERED.match(text) and len(row) == 2)
                close = piece.x0 - last.x1 < 4 * piece.size
                if (bullet and close and len(joined) == 1) or (
                        CURRENCY_ONLY.match(text) and VALUE.match(piece.text.strip())):
                    space = (last.x1, last.x1 + piece.size * 0.3, " ", last.chars[-1][3])
                    joined[-1] = Piece(last.chars + [space] + piece.chars, min(last.y0, piece.y0),
                                       max(last.y1, piece.y1), piece.base, max(last.size, piece.size))
                    continue
            joined.append(piece)
        result.append(joined)
    return result


def first_word_width(piece):
    end = piece.x0
    for char in piece.chars:
        if char[2].isspace():
            break
        end = max(end, char[1])
        if ord(char[2][0]) > 0x2E7F:
            break  # Chinese and Japanese lines may break after any character
    return end - piece.x0


def continues(line, following, left, right):
    """Whether the next line only starts because the line above it was full."""
    last, first = line[-1], following[0]
    if BULLET_START.match(first.text) or abs(last.size - first.size) > 1:
        return False
    before, after = line[0].x0 - left, right - last.x1
    if before >= 40 or abs(before - after) < 3:
        before = 0  # The line stands in the middle, so the next word could have used the space on both sides
    free = (right - left) - (last.x1 - line[0].x0) - max(0, before)
    return free < first_word_width(first) + last.size * 0.3


def is_article(rows, columns):
    """Two or three columns of running text, as in a newspaper, are not a table."""
    several = [row for row in rows if len(row) > 1]
    if not 2 <= len(columns) <= 3 or len(several) < 4:
        return False
    for start, end in columns:
        own = [p for row in rows for p in row if start - 2 <= p.x0 and p.x1 <= end + 2]
        if len(own) < 4 or sum(len(p.text) for p in own) / len(own) < 25:
            return False
        full = sum(p.x1 > end - 0.15 * (end - start) for p in own)
        runs_on = sum(p.text.strip()[:1].islower() or ord(p.text.strip()[:1] or "a") > 0x2E7F for p in own[1:])
        if full < 0.5 * len(own) or runs_on < 0.35 * len(own):
            return False
    return True


def find_article(rows):
    """The first and last row of text that runs in columns, with the columns, or None."""
    several = [index for index, row in enumerate(rows) if len(row) > 1]
    if len(several) < 4:
        return None
    first, last = several[0], several[-1]
    region = rows[first:last + 1]
    columns = text_columns(region)
    fits = sum(any(c[0] - 3 <= p.x0 and p.x1 <= c[1] + 3 for c in columns) for row in region for p in row)
    if fits < sum(map(len, region)) or not is_article(region, columns):
        return None
    # A single line at the start or end may also stand in one of the columns
    while last + 1 < len(rows) and len(rows[last + 1]) == 1 and any(
            c[0] - 3 <= rows[last + 1][0].x0 and rows[last + 1][0].x1 <= c[1] + 3 for c in columns) and (
            rows[last + 1][0].base - rows[last][0].base < 1.6 * rows[last][0].size):
        last += 1
    while first and len(rows[first - 1]) == 1 and any(
            c[0] - 3 <= rows[first - 1][0].x0 and rows[first - 1][0].x1 <= c[1] + 3 for c in columns) and (
            rows[first][0].base - rows[first - 1][0].base < 1.6 * rows[first][0].size):
        first -= 1
    return first, last + 1, columns


def paragraphs(rows, left, right):
    """Join the lines of each paragraph."""
    result, lines = [], []
    for row in rows:
        if lines:
            last = lines[-1]
            pitch = row[0].base - last[0].base
            start = lines[0][0]
            indented = BULLET_START.match(start.text) and 0 < row[0].x0 - start.x0 < 45
            aligned = abs(row[0].x0 - last[0].x0) < 4 or indented or (
                len(lines) == 1 and 0 < last[0].x0 - row[0].x0 < 45) or centred(last, row)
            if not (pitch <= 1.7 * row[0].size and aligned and continues(last, row, min(left, row[0].x0), right)):
                result.append(Text(lines, left, right))
                lines = []
        lines.append(row)
    if lines:
        result.append(Text(lines, left, right))
    return result


def centred(one, two):
    return abs((one[0].x0 + one[-1].x1) - (two[0].x0 + two[-1].x1)) < 6


def aligned_table(rows):
    """A table that only the alignment of its text shows."""
    columns = text_columns(rows)
    edges = edges_between(columns)
    left, right = min(p.x0 for r in rows for p in r), max(p.x1 for r in rows for p in r)
    xs = [left - 2] + [e for e in edges] + [right + 2]
    pitches = sorted(b[0].base - a[0].base for a, b in zip(rows, rows[1:]))
    usual = pitches[len(pitches) // 2] if pitches else 0

    groups = []
    for row in rows:
        if groups:
            above = groups[-1][-1]
            pitch = row[0].base - above[0].base
            no_value = not any(VALUE.match(p.text.strip()) for p in row)
            misses_first = bisect_right(xs, (row[0].x0 + row[0].x1) / 2) > 1
            starts_first = bisect_right(xs, (above[0].x0 + above[0].x1) / 2) == 1 or len(groups[-1]) > 1
            fits = len(row) < max(len(r) for r in groups[-1]) or len(groups[-1]) > 1
            tight = pitch < 0.85 * usual
            if no_value and fits and pitch < 1.6 * row[0].size and (tight or (misses_first and starts_first)):
                groups[-1].append(row)
                continue
        groups.append([row])

    ys = [min(p.y0 for p in rows[0]) - 1]
    for above, below in zip(groups, groups[1:]):
        ys.append((max(p.y1 for r in above for p in r) + min(p.y0 for r in below for p in r)) / 2)
    ys.append(max(p.y1 for r in groups[-1] for p in r) + 1)
    ys = [max(y, ys[0] + i * 0.1) for i, y in enumerate(ys)]

    cells = []
    for number, group in enumerate(groups):
        covered_until = 0
        by_column = {}
        for row in group:
            for piece in row:
                start = max(bisect_right(xs, piece.x0 + 1) - 1, 0)
                stop = min(max(bisect_right(xs, piece.x1 - 1), start + 1), len(xs) - 1)
                by_column.setdefault(start, [stop, []])
                by_column[start][0] = max(by_column[start][0], stop)
                by_column[start][1].append(piece)
        for start in sorted(by_column):
            stop, own = by_column[start]
            later = [s for s in by_column if s > start]
            stop = min([stop] + later)
            start = max(start, covered_until)
            cell = Cell(number, start, 1, max(stop - start, 1), (xs[start], ys[number], xs[max(stop, start + 1)], ys[number + 1]))
            cell.lines = text_rows(own)
            covered_until = start + cell.cols
            cells.append(cell)
    return Table(xs, ys, cells, False)


def free_text(pieces):
    """Tables without lines, and paragraphs, from the text that is in no ruled table."""
    turned = [p for p in pieces if p.turn]
    rows = join_marks(text_rows([p for p in pieces if not p.turn]))
    elements = []
    if turned:
        elements += [Text([[p]], p.x0, p.x1) for p in turned]
    if not rows:
        return elements
    left = min(p.x0 for row in rows for p in row)
    right = max(p.x1 for row in rows for p in row)

    article = find_article(rows)
    if article:
        first, end, columns = article
        elements += aligned_or_plain(rows[:first], left, right)
        for start, stop in columns:
            own = [[p] for row in rows[first:end] for p in row if start - 3 <= p.x0 <= stop]
            elements += paragraphs(own, start, stop)
        return elements + aligned_or_plain(rows[end:], left, right)
    return elements + aligned_or_plain(rows, left, right)


def belongs_to_region(rows, end, region):
    """Whether a line with a single piece is part of the aligned table above it."""
    piece, last = rows[end][0], region[-1]
    columns = text_columns(region)
    touching = [c for c in columns if piece.x0 < c[1] + 2 and piece.x1 > c[0] - 2]
    if len(touching) > 1 or len(piece.text) > 60:
        return False
    # A heading within the table, with more rows of the same table below it
    for index in range(end + 1, min(end + 4, len(rows))):
        if rows[index][0].base - rows[index - 1][0].base > 2.5 * rows[index][0].size:
            break
        if len(rows[index]) > 1:
            both = text_columns(region + [rows[index]])
            return len(both) <= max(len(columns), len(rows[index]))
    near = piece.base - last[0].base < 1.6 * piece.size
    return bool(near and touching and touching[0] is not columns[0] and piece.x1 <= touching[0][1] + 30)


def aligned_or_plain(rows, left, right):
    elements = []
    index = 0
    plain = []
    while index < len(rows):
        if len(rows[index]) == 1:
            plain.append(rows[index])
            index += 1
            continue
        region = [rows[index]]
        end = index + 1
        while end < len(rows):
            row, last = rows[end], region[-1]
            if row[0].base - last[0].base > 4 * max(row[0].size, last[0].size):
                break
            if len(row) == 1 and not belongs_to_region(rows, end, region):
                break
            region.append(row)
            end += 1
        index = end
        elements += paragraphs(plain, left, right)
        plain = []
        if len(text_columns(region)) < 2:
            elements += paragraphs(region, left, right)
        else:
            elements.append(aligned_table(region))
    return elements + paragraphs(plain, left, right)


def page_layout(pieces, across, down, fills):
    """The tables and paragraphs of a page, from top to bottom."""
    across, down = join_lines(across), join_lines(down)
    tables = []
    if len(across) + len(down) + len(fills) <= MAX_LINES:
        groups = join_open_tables(find_groups(across, down, fills), pieces)
        # The small ones first, so a frame around a table does not take its text
        groups.sort(key=group_size)
        for group in groups:
            table = build_table(group, [p for p in pieces if p.chars])
            if table:
                tables.append(table)
    rest = free_text([p for p in pieces if p.chars])
    return sorted(tables + rest, key=lambda element: (element.top, getattr(element, "left", 0)))


def group_size(group):
    across, down, fills = group
    xs = [e for l in across for e in (l.start, l.end)] + [l.at for l in down] + [e for f in fills for e in (f.x0, f.x1)]
    ys = [e for l in down for e in (l.start, l.end)] + [l.at for l in across] + [e for f in fills for e in (f.y0, f.y1)]
    return (max(xs) - min(xs)) * (max(ys) - min(ys))
