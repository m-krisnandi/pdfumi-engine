"""Turns text into numbers and dates, but only where the meaning is certain."""
import datetime
import re

CURRENCY = r"(?:Rp\.?|IDR|US\$|USD|S\$|SGD|EUR|GBP|JPY|MYR|RM|[$€£¥￥])"
NUMBER = re.compile(
    rf"^(?P<open>\()?(?P<sign>[-−])?\s*(?P<currency>{CURRENCY})?(?P<space>\s*)(?P<sign2>[-−])?"
    r"(?P<digits>\d[\d.,]*)\s*(?P<percent>%)?(?P<close>\))?$",
    re.IGNORECASE,
)
GROUPED = {
    ",": re.compile(r"^\d{1,3}(?:\.\d{3})+(?:,\d+)?$"),  # 1.250.000,50
    ".": re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$"),  # 1,250,000.50
}
# Longer runs of digits are identifiers, and Excel only keeps 15 digits
MAX_PLAIN_DIGITS = 11
MAX_DIGITS = 15

SLASHED = re.compile(r"^(\d{1,2})([/.-])(\d{1,2})\2(\d{4})$")
ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
NAMED = re.compile(r"^(\d{1,2})([ -])([A-Za-z]{3,9})\2(\d{4})$")
# The names as Excel writes them, by its code of the language
MONTHS = {
    "409": "January February March April May June July August September October November December".split(),
    "421": "Januari Februari Maret April Mei Juni Juli Agustus September Oktober November Desember".split(),
}


def decimal_separator(texts):
    """
    Which of , and . marks decimals in this document, or None when nothing shows it.
    Only then is it known whether 1.250 means 1250 or 1.25.
    """
    votes = {",": 0, ".": 0}
    for text in texts:
        for token in re.findall(rf"{CURRENCY}?\s*\d[\d.,]*\d", text, re.IGNORECASE):
            digits = re.sub(r"^\D+", "", token)
            if re.match(r"\s*(Rp|IDR)", token, re.IGNORECASE) and "." in digits:
                votes[","] += 1
            if re.match(r"\s*(JPY|[¥￥])", token, re.IGNORECASE) and GROUPED["."].match(digits):
                votes["."] += 1  # Yen have no decimals
            for separator, group in ((",", "."), (".", ",")):
                if GROUPED[separator].match(digits) and (digits.count(group) > 1 or separator in digits):
                    votes[separator] += 1
                # 12,5 or 0,125, but not 1,250
                elif re.match(rf"^(?:\d+\{separator}(?:\d{{1,2}}|\d{{4,}})|0\{separator}\d+)$", digits):
                    votes[separator] += 1
    if votes[","] == votes["."]:
        if votes[","]:
            return None
        # Japan writes 25,000 for a large number and never marks decimals with a comma
        japanese = any(re.search(r"[\u3041-\u30ff]", text) for text in texts)
        return "." if japanese and any("," in text for text in texts) else by_round_amounts(texts)
    return max(votes, key=votes.get)


def by_round_amounts(texts):
    """
    The decimal separator of a document with nothing but numbers such as 45.000, 87.500 and 2.250. Amounts of money
    mostly end in zeros, while measurements with three decimals end in any digit.
    """
    for separator, group in ((",", "."), (".", ",")):
        found = {t.strip() for t in texts if re.fullmatch(rf"[1-9]\d{{0,2}}\{group}\d{{3}}", t.strip())}
        if len(found) >= 4 and sum(t.endswith("0") for t in found) >= 0.9 * len(found) and (
                sum(t.endswith("00") for t in found) >= 0.5 * len(found)):
            return separator
    return None

def parse_number(text, separator):
    """Return (value, Excel number format), or None for anything that is not surely a number."""
    match = NUMBER.match(text.strip())
    if not match or bool(match["open"]) != bool(match["close"]):
        return None
    digits = match["digits"]
    if digits[-1] in ".,":
        return None

    grouped = False
    if "." in digits or "," in digits:
        if separator is None:
            return None
        if GROUPED[separator].match(digits):
            grouped = True
        elif not re.match(rf"^\d+\{separator}\d+$", digits):
            return None  # A date, an IP address, a section number
        group = "." if separator == "," else ","
        whole, _, fraction = digits.replace(group, "").partition(separator)
    else:
        whole, fraction = digits, ""
    if len(whole) > 1 and whole[0] == "0":
        return None  # A phone number or a code
    if not grouped and len(whole) > MAX_PLAIN_DIGITS or len(whole + fraction) > MAX_DIGITS:
        return None

    value = float(f"{whole}.{fraction}") if fraction else int(whole)
    if match["sign"] or match["sign2"] or match["open"]:
        value = -value
    pattern = ("#,##0" if grouped else "0") + (f".{'0' * len(fraction)}" if fraction else "")
    if match["percent"]:
        value /= 100
        pattern += "%"
    if match["currency"]:
        pattern = f'"{match["currency"]}{" " if match["space"] else ""}"{pattern}'
    if match["open"]:
        pattern = f"{pattern};({pattern})"
    elif not grouped and pattern == "0":
        pattern = "General"
    return value, pattern


def day_comes_first(texts):
    """Whether 03/04/2026 is 3 April in this document; None when nothing shows it."""
    first = second = False
    for match in filter(None, map(SLASHED.match, texts)):
        first |= int(match[1]) > 12
        second |= int(match[3]) > 12
    return None if first == second else first


def parse_date(text, day_first):
    """Return (date, Excel number format), or None when the text is not surely a date."""
    text = text.strip()
    try:
        if match := ISO.match(text):
            return datetime.date(*map(int, match.groups())), "yyyy-mm-dd"
        if (match := SLASHED.match(text)) and day_first is not None:
            one, mark, two, year = match.groups()
            day, month = (one, two) if day_first else (two, one)
            parts = ["d" * len(day), "m" * len(month)]
            if len(one) != len(two):
                return None
            pattern = f"\\{mark}".join(parts if day_first else parts[::-1]) + f"\\{mark}yyyy"
            return datetime.date(int(year), int(month), int(day)), pattern
        if match := NAMED.match(text):
            day, mark, name, year = match.groups()
            for language, names in MONTHS.items():
                for month, full in enumerate(names, start=1):
                    if name in (full, full[:3]):
                        letters = "mmmm" if name == full and len(full) > 3 else "mmm"
                        pattern = f"[$-{language}]{'d' * len(day)}\\{mark}{letters}\\{mark}yyyy"
                        return datetime.date(int(year), month, int(day)), pattern
    except ValueError:
        pass
    return None
