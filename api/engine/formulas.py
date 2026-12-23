"""
Rebuilds the formulas of a table from its numbers. A PDF only holds the results, so a formula is written only when
the numbers of the document prove it, and only when it gives exactly the number that the PDF shows.
"""
import re
from collections import namedtuple
from decimal import ROUND_HALF_UP, Decimal

# value is a Decimal with the decimals that the document shows; percent tells whether it is shown as one
Number = namedtuple("Number", "value places bold percent year")

TOTAL = re.compile(
    r"^\W*(grand\s*|sub\s*-?\s*)?(total|jumlah|jml|sum)\b|\b(sub\s*-?\s*total|grand\s+total)\b|"
    r"合計|小計|総計|总计|小计|合计|합계|소계|총계|المجموع|الإجمالي|اجمالي|รวม|စုစုပေါင်း", re.IGNORECASE)
LESS = re.compile(r"\b(diskon|discount|potongan|rabat|less)\b|割引|値引|خصم", re.IGNORECASE)
MIN_ROWS = 3
MIN_DIGITS = 8  # Small numbers often agree by chance
MAX_COLUMNS = 30
MAX_TERMS = 60


def letters(column):
    text = ""
    while column:
        column, rest = divmod(column - 1, 26)
        text = chr(65 + rest) + text
    return text


def name(cell):
    return f"{letters(cell[1])}{cell[0]}"


def rounded(value, places):
    """As Excel's ROUND does it."""
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def digits(number):
    return len(str(abs(number.value)).replace(".", "").strip("0"))


def find_formulas(numbers, texts, others):
    """
    {cell: formula} for a table. Numbers and texts are {(row, column): Number or text}; others are the cells that
    Excel also counts as numbers, such as dates.
    """
    columns = sorted({c for _, c in numbers})
    if len(columns) > MAX_COLUMNS or len(numbers) < 3:
        return {}
    by_row = {}
    for (row, _), text in texts.items():
        by_row.setdefault(row, []).append(text)
    labels = {row: " ".join(found) for row, found in by_row.items()}
    totals = {row for row, found in by_row.items() if any(TOTAL.search(t) and len(t) < 60 for t in found)}
    # A heading may also say Total, above a column; the rows below it are not totals
    totals = {row for row in totals if any((row, c) in numbers and not numbers[row, c].year for c in columns)}
    result = column_totals(numbers, others, labels, totals, columns)
    result.update(row_formulas(numbers, totals, columns, result))
    return result


# ---------------------------------------------------------------- sums of the rows above

def column_totals(numbers, others, labels, totals, columns):
    result = {}
    last = max(row for row, _ in numbers)
    first = min([row for row, _ in numbers] + list(labels))
    for column in columns:
        # The numbers above that no total has counted yet, as (row, is a total, starts a part)
        open_items, fresh = [], True
        for row in range(first, last + 1):
            number = numbers.get((row, column))
            if number is None:
                fresh = fresh or bool(labels.get(row))
                continue
            if number.year:
                open_items, fresh = [], True
                continue
            items = proved_sum(numbers, column, row, open_items, labels, totals)
            if items:
                result[row, column] = sum_formula(numbers, others, column, items)
                open_items = open_items[:len(open_items) - len(items)]
            open_items.append((row, bool(items) or row in totals, fresh and not items))
            fresh = False
    return result


def proved_sum(numbers, column, row, open_items, labels, totals):
    """The items above, as (row, sign), whose sum this number is; or None."""
    number = numbers[row, column]
    by_look = row not in totals and number.bold
    if row not in totals and not by_look or not number.value:
        return None
    for start in range(len(open_items) - 1):
        item_row, was_total, starts = open_items[start]
        if start and not starts and not was_total and not open_items[start - 1][1]:
            continue
        own = open_items[start:]
        if by_look and (len(own) < MIN_ROWS or any(numbers[i[0], column].bold for i in own)):
            continue
        signs = [-1 if LESS.search(labels.get(i[0], "")) and numbers[i[0], column].value > 0 else 1 for i in own]
        for tried in ([1] * len(own), signs) if -1 in signs else (signs,):
            values = [numbers[i[0], column].value * sign for i, sign in zip(own, tried)]
            if sum(v != 0 for v in values) >= 2 and sum(values) == number.value:
                return [(i[0], sign) for i, sign in zip(own, tried)]
    return None


def sum_formula(numbers, others, column, items):
    rows = [row for row, _ in items]
    cells = [(row, column) for row in rows]
    if all(sign == 1 for _, sign in items):
        between = [r for r in range(rows[0], rows[-1] + 1)
                   if r not in rows and ((r, column) in numbers or (r, column) in others)]
        if not between and len(rows) > 1:
            return f"SUM({name(cells[0])}:{name(cells[-1])})"
        if len(rows) <= MAX_TERMS:
            return f"SUM({','.join(map(name, cells))})"
        return None
    if len(rows) > MAX_TERMS:
        return None
    text = "".join(("+" if sign == 1 else "-") + name(cell) for cell, (_, sign) in zip(cells, items))
    return text.lstrip("+")


# ---------------------------------------------------------------- the same calculation in every row

def row_formulas(numbers, totals, columns, taken):
    result = {}
    for index, column in enumerate(columns):
        rows = [r for (r, c) in numbers if c == column and r not in totals and (r, c) not in taken
                and not numbers[r, c].year]
        rows.sort()
        if len(rows) < MIN_ROWS:
            continue
        make = proved_rule(numbers, rows, columns[:index], column)
        for row in rows if make else ():
            result[row, column] = make(row)
    return result


def proved_rule(numbers, rows, before, column):
    """A function that gives the formula of a row, when one rule holds in every row of this column."""
    full = [c for c in before if all((r, c) in numbers and not numbers[r, c].year for r in rows)]
    if len(full) < 1:
        return None
    plain = [c for c in full if not any(numbers[r, c].percent for r in rows)]
    rates = [c for c in full if all(numbers[r, c].percent or not numbers[r, c].value for r in rows)
             and any(numbers[r, c].percent for r in rows)]

    def value(row, c):
        return numbers[row, c].value

    def holds(calculate, telling):
        """Whether the rule gives the shown number in every row, with enough rows that show it."""
        support = set()
        size = 0
        for row in rows:
            shown = numbers[row, column]
            if rounded(calculate(row), shown.places) != shown.value:
                return False
            if shown.value and telling(row):
                support.add(shown.value)
                size += digits(shown)
        return len(support) >= MIN_ROWS and size >= MIN_DIGITS

    def written(calculate, text):
        def make(row):
            formula = text(row)
            shown = numbers[row, column]
            return formula if calculate(row) == shown.value else f"ROUND({formula},{shown.places})"
        return make

    def at(row, c):
        return name((row, c))

    # Quantity x price, also with a percentage
    for i, a in enumerate(full):
        for b in full[i + 1:]:
            def product(row):
                return value(row, a) * value(row, b)
            if holds(product, lambda row: all(abs(value(row, c)) not in (0, 1) for c in (a, b))):
                return written(product, lambda row: f"{at(row, a)}*{at(row, b)}")
    for rate in rates:
        for sign, mark in ((-1, "-"), (1, "+")):
            for a in plain:
                def changed(row):
                    return value(row, a) * (1 + sign * value(row, rate))
                if holds(changed, lambda row: value(row, a) and value(row, rate)):
                    return written(changed, lambda row: f"{at(row, a)}*(1{mark}{at(row, rate)})")
            for i, a in enumerate(plain):
                for b in plain[i + 1:]:
                    def both(row):
                        return value(row, a) * value(row, b) * (1 + sign * value(row, rate))
                    if holds(both, lambda row: value(row, rate) and all(abs(value(row, c)) not in (0, 1) for c in (a, b))):
                        return written(both, lambda row: f"{at(row, a)}*{at(row, b)}*(1{mark}{at(row, rate)})")

    # Sums and differences are never rounded, so they must agree exactly
    for start in range(len(plain) - 1):
        own = plain[start:]
        if [c for c in before if c >= own[0]] != own:
            continue  # A column in between that is not part of the sum

        def total(row):
            return sum(value(row, c) for c in own)
        if holds(total, lambda row: sum(value(row, c) != 0 for c in own) > 1) and all(
                total(row) == value(row, column) for row in rows):
            return lambda row: f"SUM({at(row, own[0])}:{at(row, own[-1])})"
    for a in plain:
        for b in plain:
            if a == b:
                continue

            def difference(row):
                return value(row, a) - value(row, b)
            if holds(difference, lambda row: value(row, a) and value(row, b)) and all(
                    difference(row) == value(row, column) for row in rows):
                return lambda row: f"{at(row, a)}-{at(row, b)}"
    return None


# ---------------------------------------------------------------- the check before anything is written

def evaluate(formula, value_of):
    """Calculate one of the formulas that this module writes."""
    match = re.fullmatch(r"ROUND\((.*),(\d+)\)", formula)
    if match:
        return rounded(evaluate(match[1], value_of), int(match[2]))
    match = re.fullmatch(r"SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)", formula)
    if match:
        one, two = column_number(match[1]), column_number(match[3])
        return sum((value_of((r, c)) for r in range(int(match[2]), int(match[4]) + 1) for c in range(one, two + 1)), Decimal(0))
    match = re.fullmatch(r"SUM\(([A-Z\d,]+)\)", formula)
    if match:
        return sum((value_of(place(part)) for part in match[1].split(",")), Decimal(0))
    if not re.fullmatch(r"[A-Z\d+*()\-]+", formula):
        raise ValueError(formula)
    result, sign = Decimal(0), 1
    for term in re.findall(r"[+-]|(?:[A-Z]+\d+|\(1[+-][A-Z]+\d+\)|\*)+", formula):
        if term in "+-":
            sign = -1 if term == "-" else 1
            continue
        product = Decimal(1)
        for factor in term.split("*"):
            inner = re.fullmatch(r"\(1([+-])([A-Z]+\d+)\)", factor)
            product *= 1 + (-1 if inner[1] == "-" else 1) * value_of(place(inner[2])) if inner else value_of(place(factor))
        result, sign = result + sign * product, 1
    return result


def column_number(text):
    number = 0
    for letter in text:
        number = number * 26 + ord(letter) - 64
    return number


def place(text):
    match = re.fullmatch(r"([A-Z]+)(\d+)", text)
    return int(match[2]), column_number(match[1])


def checked(formulas, numbers, others):
    """Only the formulas that give the number of the PDF, when Excel calculates the whole sheet anew."""
    known = {}

    def value_of(cell):
        if cell in others:
            raise ValueError("a date")
        if cell not in numbers:
            return Decimal(0)
        if cell not in good:
            return numbers[cell].value
        if cell not in known:
            known[cell] = None  # A formula that leads back to itself
            known[cell] = evaluate(good[cell], value_of)
        if known[cell] is None:
            raise ValueError("a circle")
        return known[cell]

    good = {cell: formula for cell, formula in formulas.items() if formula}
    for _ in range(3):
        known.clear()
        wrong = []
        for cell in sorted(good):
            try:
                if value_of(cell) != numbers[cell].value:
                    wrong.append(cell)
            except (ValueError, RecursionError):
                wrong.append(cell)
        if not wrong:
            return good
        for cell in wrong:
            del good[cell]
    return {}
