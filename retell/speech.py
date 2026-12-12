"""
Written text to text that sounds right when a voice reads it (design 7).

The model writes "SHP-48213, 2026-12-28"; the caller hears "S H P, 4 8 2 1 3, 28 December".
Done in code, not in the prompt: it works every time, it can be tested, and the written form is
still what we save.

English only. Anything we don't fully understand is left alone, because a wrong conversion is
worse than none.
"""
import re
from datetime import date
from typing import Optional

_MONTHS = ("January February March April May June July August September October November December").split()


def _each(text: str) -> str:
    return " ".join(text)


def _in_threes(digits: str) -> str:
    return ", ".join(_each(digits[i:i + 3]) for i in range(0, len(digits), 3))


def _email(text: str, today: date) -> str:
    for symbol, word in (("@", " at "), (".", " dot "), ("_", " underscore "), ("-", " dash "), ("+", " plus ")):
        text = text.replace(symbol, word)
    return text


def _date(text: str, today: date) -> str:
    a, b, c = map(int, re.split(r"\D", text))
    # Day first, as in Europe; month first only if it can't be anything else
    for year, month, day in [(a, b, c)] if a > 31 else [(c, b, a), (c, a, b)]:
        try:
            when = date(year, month, day)
        except ValueError:
            continue
        far = abs((when - today).days) > 183
        return f"{day} {_MONTHS[month - 1]}" + (f" {year}" if far else "")
    return text


def _time(text: str, today: date) -> str:
    hour, minute = int(text[:text.index(":")]), text[text.index(":") + 1:][:2]
    half = re.search(r"[ap]", text, re.IGNORECASE)
    if half:  # already says am or pm
        half = half.group().upper() + "M"
    elif (hour, minute) in ((0, "00"), (12, "00")):
        return "noon" if hour else "midnight"
    else:
        half = "PM" if hour >= 12 else "AM"
    minutes = "" if minute == "00" else f" oh {minute[1]}" if minute[0] == "0" else f" {minute}"
    return f"{(hour - 1) % 12 + 1}{minutes} {half}"


def _times(text: str, today: date) -> str:
    return " to ".join(_time(part, today) for part in re.split(r"\s?[–-]\s?", text))


_CURRENCY = {"EUR": ("euro", "cent"), "USD": ("dollar", "cent"), "GBP": ("pound", "penny")}
_CURRENCY.update({"€": _CURRENCY["EUR"], "$": _CURRENCY["USD"], "£": _CURRENCY["GBP"]})
_AMOUNT = re.compile(r"(\d+|\d{1,3}(?:,\d{3})+)(?:\.(\d\d?))?")


def _money(text: str, today: date) -> str:
    unit, cent = _CURRENCY[re.search(r"EUR|USD|GBP|[€$£]", text).group()]
    size = re.search(r" (?:million|billion)", text)
    amounts = re.findall(r"\d[\d.,]*", text)
    parsed = [_AMOUNT.fullmatch(a) for a in amounts]
    if not all(parsed):
        return text  # "1.250" is 1250 in Germany and 1.25 in England
    if size or len(amounts) == 2:
        return f"{' to '.join(amounts)}{size.group() if size else ''} {unit}s"
    whole, cents = parsed[0].groups()
    if cents and len(cents) == 1:
        return f"{amounts[0]} {unit}s"
    cents = int(cents or 0)
    small = f"{cents} {cent if cents == 1 else 'pence' if cent == 'penny' else cent + 's'}"
    if whole == "0" and cents:
        return small
    big = f"{whole} {unit if whole == '1' else unit + 's'}"
    return big + (f" and {small}" if 0 < cents < 10 else f" {cents}" if cents else "")


def _reference(text: str, today: date) -> str:
    prefix, rest = text.split("-")
    return f"{_each(prefix)}, {_each(rest)}"


def _product_code(text: str, today: date) -> str:
    def part(p: str) -> str:
        if p.isalpha():
            return p if len(p) > 2 and re.search("[AEIOU]", p) else _each(p)  # OIL is a word, GRN isn't
        return " ".join(piece if piece.isdigit() and len(piece) < 5 else _each(piece)
                        for piece in re.findall(r"\d+|[A-Z]+", p))
    return ", ".join(part(p) for p in text.split("-"))


def _phone(text: str, today: date) -> str:
    if text.startswith("+"):
        text = text.replace("(0)", "")  # +49 (0)40: the 0 is only dialled inside the country
    return ("plus " if text.startswith("+") else "") + _in_threes(re.sub(r"\D", "", text))


_UNITS = {"kg": "kilo", "g": "gram", "ml": "millilitre", "l": "litre", "cm": "centimetre", "mm": "millimetre",
          "km": "kilometre"}


def _quantity(text: str, today: date) -> str:
    number, unit, thing = re.fullmatch(r"(.*\d)\s?([a-zA-Z]+)(\s[a-z]+)?", text).groups()
    number = _range(number, today)
    if unit == "ft":
        word = "foot"
    else:
        word = _UNITS[unit.lower()] + ("" if thing or number == "1" else "s")  # "5 kilos", but "a 5 kilo bag"
    return f"{number} {word}{thing or ''}"


def _range(text: str, today: date) -> str:
    ends = re.split(r"\s?[–-]\s?", text)
    if len(ends) == 2 and float(ends[0].replace(",", "")) < float(ends[1].replace(",", "")):
        return " to ".join(ends)
    return text


_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
_NUMBERS = rf"{_NUMBER}(?:\s?[–-]\s?{_NUMBER})?"
_CUR = r"(?:EUR|USD|GBP|[€$£])"
_MONEY_NUMBERS = r"\d[\d.,]*(?<![.,])(?:\s?[–-]\s?\d[\d.,]*(?<![.,]))?(?:\s(?:million|billion)\b)?"
_CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d"
_ALONE, _END = r"(?<![\w.,:/@+-])", r"(?![\w/:-]|[.,]\d)"  # not a piece of something longer

# In order: the first rule that fits wins, and its text isn't looked at again.
_RULES = [
    (r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+", _email),
    (rf"{_ALONE}(?:\d{{4}}-\d\d-\d\d|\d{{1,2}}(?:/\d{{1,2}}/|\.\d{{1,2}}\.|-\d{{1,2}}-)\d{{4}}){_END}", _date),
    (rf"{_ALONE}(?:1[0-2]|0?[1-9]):[0-5]\d\s?(?:[ap]\.m\.|[apAP][mM]\b)", _time),
    (rf"{_ALONE}{_CLOCK}(?:\s?[–-]\s?{_CLOCK})?{_END}", _times),
    (r"\bCentral European Time \(CET\)|\bCET\b", lambda text, today: "Central European Time"),
    (r"\bCEST\b", lambda text, today: "Central European Summer Time"),
    (rf"(?<!\w){_CUR}\s?{_MONEY_NUMBERS}|{_ALONE}{_MONEY_NUMBERS}\s?(?:(?:EUR|USD|GBP)\b|€)", _money),
    (r"\b(?:SHP-\d{5}|[TQ]-[0-9A-F]{6})\b", _reference),
    (r"(?<![\w-])(?=[A-Z-]{0,20}\d)[A-Z]{1,5}(?:-[A-Z0-9]{1,8}){1,4}(?![\w-])", _product_code),
    # + or 0 first, or 9 digits together, or three groups: "10000-20000" is a range
    (rf"{_ALONE}(?:\+|(?=0)|(?=\d{{9}})|(?=\d+[ -]\d+[ -]\d))[(]?\d(?:[ ().-]{{0,2}}\d){{7,14}}{_END}", _phone),
    (rf"{_ALONE}{_NUMBERS}\s?(?:kg|g|ml|l|L|cm|mm|km|ft)\b"
     r"(?:\s(?:bag|pack|can|bottle|jerrycan|sachet|carton|box|tin|drum|laundry|catering)(?:s|es)?\b)?", _quantity),
    (rf"{_ALONE}{_NUMBER}\s?[–-]\s?{_NUMBER}{_END}", _range),
    (r"(?m:^[ \t]*(?:[-*•]|#{1,6})[ \t]+)|\*\*|`|(?<![\w*])\*(?=\w)|(?<=\w)\*(?![\w*])", lambda text, today: ""),
]
_ANY = re.compile("|".join(f"(?P<r{i}>{pattern})" for i, (pattern, _) in enumerate(_RULES)))


def spoken(text: str, today: Optional[date] = None) -> str:
    """`text` as a voice should say it. Needs whole sentences: half a reference means nothing."""
    today = today or date.today()
    return _ANY.sub(lambda m: _RULES[int(m.lastgroup[1:])][1](m.group(), today), text)
