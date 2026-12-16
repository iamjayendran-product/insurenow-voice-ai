"""Pure validators for claim fields. No I/O and no logging (inputs can be PII)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
_REPEATERS = {"double": 2, "triple": 3}


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    value: str | None = None
    reason: str | None = None


def _fail(reason: str) -> ValidationResult:
    return ValidationResult(False, None, reason)


def _ok(value: str) -> ValidationResult:
    return ValidationResult(True, value, None)


def normalize_spoken(text: str, *, lone_o_as_zero: bool = True) -> str:
    """Turn dictated letters/digits into plain upper-case text.

    "M H one two A B double five four" -> "MH12AB554".
    """
    tokens = [t for t in re.split(r"[\s\-,]+", text.strip()) if t]
    out: list[str] = []
    repeat = 1
    for tok in tokens:
        low = tok.lower()
        if low in _REPEATERS:
            repeat = _REPEATERS[low]
            continue
        piece = _DIGIT_WORDS.get(low, tok.upper())
        out.append(piece * repeat)
        repeat = 1
    # A lone "O" next to digits is a zero ("K A O three" -> KA03). Callers with
    # a positional grammar (registrations) disable this and decide themselves.
    for i, piece in enumerate(out):
        if lone_o_as_zero and piece == "O":
            prev_digit = i > 0 and out[i - 1][-1:].isdigit()
            next_digit = i + 1 < len(out) and out[i + 1][:1].isdigit()
            if prev_digit or next_digit:
                out[i] = "0"
    return "".join(out)


_REG_RE = re.compile(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}")
# Letter O is accepted as a zero only in the two digit slots.
_REG_LENIENT_RE = re.compile(r"([A-Z]{2})([\dO]{1,2})([A-Z]{1,3})([\dO]{4})")


def validate_registration(text: str) -> ValidationResult:
    value = re.sub(r"[^A-Z0-9]", "", normalize_spoken(text, lone_o_as_zero=False))
    if _REG_RE.fullmatch(value):
        return _ok(value)
    m = _REG_LENIENT_RE.fullmatch(value)
    if m:
        state, dist, series, num = m.groups()
        return _ok(state + dist.replace("O", "0") + series + num.replace("O", "0"))
    return _fail(
        "That does not look like a vehicle registration number. "
        "It should be like M H 1 2 A B 1 2 3 4."
    )


_DATE_FORMATS = (
    "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %B %Y", "%d %b %Y",
    "%B %d %Y", "%b %d %Y", "%d/%m/%y",
)


# Without a year: the current year is assumed, and a day that has not come yet this year rolls back
# to the previous one (an incident is never in the future).
_DATE_FORMATS_NO_YEAR = ("%d %B", "%d %b", "%B %d", "%b %d", "%d/%m", "%d-%m", "%d.%m")


def _parse_without_year(cleaned: str, today: date) -> date | None:
    for fmt in _DATE_FORMATS_NO_YEAR:
        for year in range(today.year, today.year - 5, -1):   # a few years back covers 29 February
            try:
                d = datetime.strptime(f"{cleaned} {year}", f"{fmt} %Y").date()
            except ValueError:
                continue
            if d <= today:
                return d
    return None


_NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                 "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAYS_AGO_RE = re.compile(r"\b(\d{1,2}|a|an|one|two|three|four|five|six|seven|eight|nine|ten)\s+days?\s+ago\b")
_WEEKDAY_RE = re.compile(r"(?:(?:on|last|this past|past|the)\s+)*(" + "|".join(_WEEKDAYS) + r")")


def _parse_relative(text: str, today: date) -> date | None:
    """"today", "yesterday", "the day before yesterday", "3 days ago", "a week ago", "last Friday".
    A weekday means its latest occurrence before today."""
    t = re.sub(r"[,.]", " ", text.lower())
    t = re.sub(r"\s+", " ", t).strip()
    if "day before yesterday" in t:
        return today - timedelta(days=2)
    if re.search(r"\b(yesterday|last night)\b", t):
        return today - timedelta(days=1)
    if re.search(r"\b(today|tonight|this (morning|afternoon|evening)|just now)\b", t):
        return today
    m = _DAYS_AGO_RE.search(t)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _NUMBER_WORDS[m.group(1)]
        return today - timedelta(days=n)
    if re.search(r"\b(a|one) week ago\b", t):
        return today - timedelta(days=7)
    m = _WEEKDAY_RE.fullmatch(t)
    if m:
        back = (today.weekday() - _WEEKDAYS.index(m.group(1))) % 7 or 7
        return today - timedelta(days=back)
    return None


def validate_loss_date(
    text: str, today: date, policy_start: date, policy_end: date
) -> ValidationResult:
    cleaned = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", text.strip(), flags=re.I)
    cleaned = re.sub(r"\bof\b", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"[,]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    parsed: date | None = None
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(cleaned, fmt).date()
            break
        except ValueError:
            continue
    if parsed is None:
        parsed = _parse_without_year(cleaned, today)
    if parsed is None:
        parsed = _parse_relative(text, today)
    if parsed is None:
        return _fail("I could not understand that date. Please say it like 31 October, or say yesterday.")
    if parsed > today:
        return _fail("That date is in the future. Please give the date the incident happened.")
    if parsed < policy_start or parsed > policy_end:
        return _fail("That date is outside your policy period.")
    return _ok(parsed.isoformat())


def validate_phone(text: str) -> ValidationResult:
    digits = re.sub(r"[^0-9]", "", normalize_spoken(text))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if re.fullmatch(r"[6-9]\d{9}", digits):
        return _ok(digits)
    return _fail("That does not sound like a 10 digit mobile number starting with 6, 7, 8 or 9.")


_LICENCE_RE = re.compile(r"[A-Z]{2}\d{2}\d{4}\d{7}")


def validate_licence(text: str) -> ValidationResult:
    value = re.sub(r"[^A-Z0-9]", "", normalize_spoken(text))
    if _LICENCE_RE.fullmatch(value):
        return _ok(value)
    return _fail(
        "A driving licence number has 15 characters: two letters, then 13 digits."
    )


_FIR_CHARS_RE = re.compile(r"[A-Z0-9][A-Z0-9 /\-]*")


def validate_fir(text: str) -> ValidationResult:
    """An FIR number is an identifier such as 'FIR 123/2026': it must contain a digit.

    Free-text non-answers ("none", "not filed", "I have no FIR") carry no digit and
    are rejected, so they can never stand in for the number a theft claim needs.
    """
    def clean(raw: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[.,]", "", raw.upper())).strip()

    value = clean(text or "")
    if not any(c.isdigit() for c in value):
        value = clean(normalize_spoken(text or ""))  # "one two three slash 2026"
    if 3 <= len(value) <= 40 and any(c.isdigit() for c in value) and _FIR_CHARS_RE.fullmatch(value):
        return _ok(value)
    return _fail(
        "That does not look like an FIR number. It is the number on the police report, "
        "for example 123/2026. If the caller has no FIR yet, record police_informed as no "
        "and do not record an FIR number."
    )
