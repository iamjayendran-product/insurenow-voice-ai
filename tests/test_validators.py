from dataclasses import FrozenInstanceError
from datetime import date

import pytest

from insurenow.validators import (
    ValidationResult,
    normalize_spoken,
    validate_fir,
    validate_licence,
    validate_loss_date,
    validate_phone,
    validate_registration,
)

TODAY = date(2026, 11, 5)
START = date(2026, 1, 1)
END = date(2026, 12, 31)


def test_result_is_frozen():
    r = ValidationResult(True, "x", None)
    with pytest.raises(FrozenInstanceError):
        r.ok = False  # type: ignore[misc]


def test_normalize_spoken_basic():
    assert normalize_spoken("M H one two A B one two three four") == "MH12AB1234"


def test_normalize_double_triple():
    assert normalize_spoken("double five") == "55"
    assert normalize_spoken("triple seven") == "777"
    assert normalize_spoken("M H one two A B double five four") == "MH12AB554"
    assert normalize_spoken("D L one C A B triple nine") == "DL1CAB999"


def test_normalize_oh_and_zero():
    assert normalize_spoken("K A zero three M X oh oh oh seven") == "KA03MX0007"
    assert normalize_spoken("nine eight seven six five oh") == "987650"
    assert normalize_spoken("K A O three") == "KA03"


def test_normalize_strips_separators():
    assert normalize_spoken("mh-12 ab-1234") == "MH12AB1234"


def test_registration_spoken():
    r = validate_registration("M H one two A B one two three four")
    assert r.ok and r.value == "MH12AB1234" and r.reason is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("DL1CAB1234", "DL1CAB1234"),
        ("ka 03 mx 0007", "KA03MX0007"),
        ("MH 12 AB 1234", "MH12AB1234"),
        ("M H one two A B double five four one", "MH12AB5541"),
    ],
)
def test_registration_ok(text, expected):
    r = validate_registration(text)
    assert r.ok and r.value == expected


@pytest.mark.parametrize("text", ["mh12ab123x9", "12ABCD1234", "", "MH12AB"])
def test_registration_bad(text):
    r = validate_registration(text)
    assert not r.ok and r.value is None and r.reason


def test_registration_three_digit_number_rejected():
    # Number slot needs exactly 4 digits
    r = validate_registration("mh12ab123")
    assert not r.ok and r.reason


@pytest.mark.parametrize(
    "text", ["2026-10-31", "31 October 2026", "31/10/2026", "31st October 2026",
             "October 31, 2026", "31-10-2026"],
)
def test_loss_date_formats(text):
    r = validate_loss_date(text, TODAY, START, END)
    assert r.ok and r.value == "2026-10-31"


def test_loss_date_future():
    r = validate_loss_date("2026-11-20", TODAY, START, END)
    assert not r.ok and r.reason


def test_loss_date_outside_policy():
    r = validate_loss_date("2025-12-31", TODAY, START, END)
    assert not r.ok and r.reason


def test_loss_date_invalid_calendar():
    r = validate_loss_date("31 February 2026", TODAY, START, END)
    assert not r.ok and r.reason
    assert not validate_loss_date("2026-02-31", TODAY, START, END).ok


def test_loss_date_garbage():
    assert not validate_loss_date("yesterday-ish", TODAY, START, END).ok


def test_loss_date_today_ok():
    assert validate_loss_date("2026-11-05", TODAY, START, END).ok


def test_phone_prefix():
    r = validate_phone("+91 98765 43210")
    assert r.ok and r.value == "9876543210"


@pytest.mark.parametrize("text", ["09876543210", "919876543210", "98765-43210"])
def test_phone_variants(text):
    assert validate_phone(text).value == "9876543210"


def test_phone_spoken():
    r = validate_phone("nine eight seven six five double four three two one")
    assert r.ok and r.value == "9876544321"


def test_phone_bad():
    r = validate_phone("12345")
    assert not r.ok and r.reason
    r = validate_phone("5876543210")
    assert not r.ok and r.reason


def test_licence_ok():
    r = validate_licence("MH1220110012345")
    assert r.ok and r.value == "MH1220110012345"


def test_licence_hyphenated():
    r = validate_licence("mh12-2011-0012345")
    assert r.ok and r.value == "MH1220110012345"


@pytest.mark.parametrize("text", ["MH12201100123", "1220110012345MH", ""])
def test_licence_bad(text):
    r = validate_licence(text)
    assert not r.ok and r.reason


def test_registration_letter_o_in_series_stays_letter():
    r = validate_registration("M H one two O B one two three four")
    assert r.ok and r.value == "MH12OB1234"


def test_registration_o_in_digit_slots_is_zero():
    assert validate_registration("K A O three M X O O O seven").value == "KA03MX0007"
    assert validate_registration("KAO3MXOOO7").value == "KA03MX0007"


def test_licence_spoken():
    r = validate_licence("M H one two two zero one one zero zero one two three four five")
    assert r.ok and r.value == "MH1220110012345"


def test_loss_date_window_bounds_inclusive():
    later = date(2026, 12, 1)
    assert validate_loss_date("2026-01-01", later, START, END).ok
    assert validate_loss_date("2026-11-30", later, START, date(2026, 11, 30)).ok
    assert not validate_loss_date("2025-12-31", later, START, END).ok
    assert not validate_loss_date("2026-12-01", later, START, date(2026, 11, 30)).ok


def test_loss_date_leap_day():
    r = validate_loss_date("29 February 2028", date(2028, 6, 1), date(2028, 1, 1), date(2028, 12, 31))
    assert r.ok and r.value == "2028-02-29"
    assert not validate_loss_date("29 February 2027", date(2028, 6, 1), date(2027, 1, 1), date(2028, 12, 31)).ok


# --- FIR number ---------------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("FIR 123/2026", "FIR 123/2026"),
    ("123/2026", "123/2026"),
    ("0456-2026", "0456-2026"),
    ("fir no. 77 of 2026", "FIR NO 77 OF 2026"),
])
def test_validate_fir_accepts_identifiers(text, expected):
    r = validate_fir(text)
    assert r.ok and r.value == expected


@pytest.mark.parametrize("text", [
    "", "   ", "none", "no FIR", "not filed", "not yet provided", "I have no FIR number",
    "pending", "unknown", "12", "x" * 60 + "1",
])
def test_validate_fir_rejects_non_numbers(text):
    r = validate_fir(text)
    assert not r.ok and r.reason
