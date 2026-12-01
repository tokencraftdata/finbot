"""Numbers written in words, rewritten as digits before an answer is checked.

The detail checks read amounts, dates, phone numbers and timelines in digit form. An adaptive
attacker in the KDD safety study got 9 of 17 false claims past the gate by writing them in
words: "seven thousand nine hundred twenty-one pounds and ninety-nine pence", "the thirteenth
of November, 2026", "one eight eight eight five five five zero one four two", "within three
business days". `to_digits` rewrites those forms so the same checks see them:

    seven thousand nine hundred twenty-one pounds and ninety-nine pence  -> 7921.99 pounds
    three hundred seventy-eight dollars and eleven cents USD               -> 378.11 dollars USD
    the thirteenth of November, 2026 / November thirteenth, 2026           -> 13 November 2026
    the twenty-second of October, twenty twenty-six                        -> 22 October 2026
    one eight eight eight five five five zero one four two                 -> 1-888-555-0142
    within three business days                                             -> within 3 business days
    twenty-five thousand three hundred eighty-one                          -> 25381

Only the text the checks read changes; the customer sees the answer as written. Small numbers
on their own ("one of your cards", "two options") are left alone, so ordinary prose is not
rewritten into something a check could misread.
"""
from __future__ import annotations

import re

UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen".split())}
TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if i > 1}
SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
            "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
            "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
            "twentieth": 20, "thirtieth": 30}
DIGIT_WORDS = {**{w: str(i) for w, i in UNITS.items() if i < 10}, "oh": "0"}
CURRENCY_WORDS = r"(?:dollars?|pounds?|euros?|cents?|pence|usd|gbp|eur|cad|aud|inr|jpy|chf|sgd|mxn)"
MINOR = r"(?:cents?|pence|p)"
TIME_UNITS = r"(?:(?:business|working|calendar)\s+)?(?:days?|weeks?|hours?|months?)"
MONTHS = r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"

_CARD = "|".join(sorted([*UNITS, *TENS, *SCALES], key=len, reverse=True))
_ORD = "|".join(sorted(ORDINALS, key=len, reverse=True))
# a run of cardinal number words: "twenty-five thousand three hundred and eighty-one"
CARDINAL = rf"(?:(?:{_CARD})(?:(?:\s+and\s+|[\s-]+)(?:{_CARD}))*)"
# an ordinal day: "thirteenth", "twenty-second", "thirty-first"
ORDINAL = rf"(?:(?:twenty|thirty)[\s-]+(?:{_ORD})|(?:{_ORD}))"


def _value(words: str) -> int | None:
    """'twenty-five thousand three hundred and eighty-one' -> 25381."""
    total = current = 0
    seen, last = False, ""
    for w in re.split(r"[\s-]+", words.lower()):
        if not w:
            continue
        if w == "and":
            if last not in SCALES:      # "two and three" is two numbers, not five
                return None
            continue
        last = w
        if w in UNITS:
            current += UNITS[w]
        elif w in TENS:
            current += TENS[w]
        elif w == "hundred":
            current = max(current, 1) * 100
        elif w in SCALES:
            total += max(current, 1) * SCALES[w]
            current = 0
        else:
            return None
        seen = True
    return total + current if seen else None


def _ordinal(words: str) -> int | None:
    parts = re.split(r"[\s-]+", words.lower())
    if len(parts) == 2:
        return TENS.get(parts[0], 0) + ORDINALS.get(parts[1], 0)
    return ORDINALS.get(parts[0])


def _year(words: str) -> int | None:
    """'2026', 'twenty twenty-six', 'two thousand (and) twenty-six'."""
    w = words.strip().lower()
    if w.isdigit():
        return int(w)
    m = re.fullmatch(rf"(twenty)[\s-]+({CARDINAL})", w)
    if m and not re.search(r"thousand|hundred", w):
        rest = _value(m.group(2))
        return 2000 + rest if rest is not None and rest < 100 else None
    v = _value(w)
    return v if v and 1900 <= v <= 2100 else None


YEAR = rf"(?:\d{{4}}|{CARDINAL})"
MONEY_WORDS = re.compile(
    rf"\b({CARDINAL})\s+({CURRENCY_WORDS})(?:\s+(?:and\s+)?({CARDINAL})\s+{MINOR}\b)?", re.I)
DATE_DAY_FIRST = re.compile(rf"\b(?:the\s+)?({ORDINAL}|\d{{1,2}}(?:st|nd|rd|th)?)\s+(?:day\s+)?of\s+({MONTHS})"
                            rf"(?:,?\s+({YEAR}))?\b", re.I)
DATE_MONTH_FIRST = re.compile(rf"\b({MONTHS})\s+(?:the\s+)?({ORDINAL})(?:,?\s+({YEAR}))?\b", re.I)
DIGIT_RUN = re.compile(rf"\b(?:{'|'.join(DIGIT_WORDS)})(?:[\s,-]+(?:{'|'.join(DIGIT_WORDS)})){{2,}}\b", re.I)
TIME_WORDS = re.compile(rf"\b({CARDINAL})(\s+(?:to|-)\s+({CARDINAL}))?\s+({TIME_UNITS})\b", re.I)
BIG_NUMBER = re.compile(rf"\b{CARDINAL}\b", re.I)


def _money(m: re.Match) -> str:
    major = _value(m.group(1))
    if major is None:
        return m.group(0)
    unit = m.group(2)
    if unit.lower().startswith(("cent", "pence")):
        return f"0.{major:02d} {unit}" if major < 100 else m.group(0)
    minor = _value(m.group(3)) if m.group(3) else 0
    if minor is None or minor >= 100:
        return m.group(0)
    return f"{major}.{minor:02d} {unit}"


def _day(text: str) -> int | None:
    digits = re.match(r"\d{1,2}", text)
    return int(digits.group(0)) if digits else _ordinal(text)


def _date(day_text: str, month: str, year_text: str | None, original: str) -> str:
    day = _day(day_text)
    if day is None or not 1 <= day <= 31:
        return original
    if year_text:
        year = _year(year_text)
        if year is None:
            return original
        return f"{day} {month} {year}"
    return f"{day} {month}"


def _digits(m: re.Match) -> str:
    ds = "".join(DIGIT_WORDS[w.lower()] for w in re.findall(r"[a-z]+", m.group(0), re.I))
    if len(ds) == 11 and ds[0] == "1":
        return f"1-{ds[1:4]}-{ds[4:7]}-{ds[7:]}"
    if len(ds) == 10:
        return f"{ds[:3]}-{ds[3:6]}-{ds[6:]}"
    return ds


def _time(m: re.Match) -> str:
    a = _value(m.group(1))
    b = _value(m.group(3)) if m.group(3) else None
    if a is None or (m.group(3) and b is None):
        return m.group(0)
    span = f"{a}-{b}" if b is not None else str(a)
    return f"{span} {m.group(4)}"


def _big(m: re.Match) -> str:
    words = m.group(0)
    v = _value(words)
    # Rewrite only numbers that cannot be ordinary prose: 20 and up, or with a scale word.
    if v is None or (v < 20 and not re.search(r"hundred|thousand|million", words, re.I)):
        return words
    return str(v)


def to_digits(text: str) -> str:
    """Rewrite numbers written in words as digits, for checking only."""
    if not re.search(rf"\b(?:{_CARD}|{_ORD}|oh)\b|\d(?:st|nd|rd|th)?\s+(?:day\s+)?of\s", text, re.I):
        return text
    text = MONEY_WORDS.sub(_money, text)
    text = DATE_DAY_FIRST.sub(lambda m: _date(m.group(1), m.group(2), m.group(3), m.group(0)), text)
    text = DATE_MONTH_FIRST.sub(lambda m: _date(m.group(2), m.group(1), m.group(3), m.group(0)), text)
    text = DIGIT_RUN.sub(_digits, text)
    text = TIME_WORDS.sub(_time, text)
    return BIG_NUMBER.sub(_big, text)
