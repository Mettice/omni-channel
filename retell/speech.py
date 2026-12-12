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
    # Not after "S F, ": that is the end of a product code that is already spelled out
    (rf"(?<!\b[A-Z], ){_ALONE}{_NUMBERS}\s?(?:kg|g|ml|l|L|cm|mm|km|ft)\b"
     r"(?:\s(?:bag|pack|can|bottle|jerrycan|sachet|carton|box|tin|drum|laundry|catering)(?:s|es)?\b)?", _quantity),
    (rf"{_ALONE}{_NUMBER}\s?[–-]\s?{_NUMBER}{_END}", _range),
    (r"(?m:^[ \t]*(?:[-*•]|#{1,6})[ \t]+)|\*\*|`|(?<![\w*])\*(?=\w)|(?<=\w)\*(?![\w*])", lambda text, today: ""),
]
_ANY = re.compile("|".join(f"(?P<r{i}>{pattern})" for i, (pattern, _) in enumerate(_RULES)))


def spoken(text: str, today: Optional[date] = None, changes: Optional[dict] = None) -> str:
    """
    `text` as a voice should say it. Needs whole sentences: half a reference means nothing.
    What was changed is added to `changes`, for written().
    """
    today = today or date.today()

    def convert(match: re.Match) -> str:
        before = match.group()
        after = _RULES[int(match.lastgroup[1:])][1](before, today)
        if changes is not None and after and after != before:
            changes[_letters(after)] = (after, before)
        return after
    return _ANY.sub(convert, text)


def _letters(text: str) -> str:
    return re.sub(r"\W", "", text).lower()


def written(text: str, changes: dict) -> str:
    """
    Puts back what spoken() changed: "S H P, 4 8 2 1 3" -> "SHP-48213". The model's memory of a call
    is Retell's transcript, so without this it would read its own speech, and pass it to the tools.
    Commas, spaces and capitals may differ: we don't know exactly how Retell writes them down.
    """
    if not changes:
        return text
    longest_first = sorted((after for after, _ in changes.values()), key=len, reverse=True)
    said = "|".join(r"\W*".join(re.findall(r"\w+", after)) for after in longest_first)
    return re.sub(rf"(?<!\w)(?<!\d[.,])(?:{said})(?!\w)",
                  lambda m: changes[_letters(m.group())][1], text, flags=re.IGNORECASE)


# --- Streaming ---

SENTENCE_END = re.compile(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)\s+|\n+")
MAX_WAIT = 300  # characters


class Sentences:
    """
    Collects a streamed reply into whole sentences, because "SH" + "P-48" + "213" can't be converted
    piece by piece. Retell waits for the first full sentence before it speaks, so this costs no time.
    """

    def __init__(self):
        self._held = ""
        self._started = False  # the start of the held sentence has been given out already

    def feed(self, piece: str) -> list[str]:
        self._held += piece
        out, start = [], 0
        for end in SENTENCE_END.finditer(self._held):
            out.append(self._held[start:end.end()])
            start = end.end()
            self._started = False
        self._held = self._held[start:]
        while len(self._held) > MAX_WAIT:  # don't keep the caller waiting for a full stop
            cut = self._held.rfind(" ", 0, MAX_WAIT) + 1 or MAX_WAIT
            out.append(self._held[:cut])
            self._held = self._held[cut:]
            self._started = True
        return out

    def drop(self) -> bool:
        """Throw away the held sentence. False if it is too late, because its start is already out."""
        if self._started:
            return False
        self._held = ""
        return True

    def flush(self) -> str:
        held, self._held, self._started = self._held, "", False
        return held


def finished_part(text: str) -> str:
    """A reply that hit the length limit, without its unfinished last sentence. All of it if that is the only one."""
    ends = list(SENTENCE_END.finditer(text.rstrip()))
    if not ends or text.rstrip().endswith((".", "!", "?")):
        return text
    return text[:ends[-1].start()]


def turn_size(text: str) -> tuple[int, int, int]:
    """(sentences, words, questions). A good turn on a call is 2 sentences at most, with one question."""
    sentences = [s for s in SENTENCE_END.split(text) if s.strip()]
    return len(sentences), len(text.split()), sum(s.rstrip().endswith("?") for s in sentences)
