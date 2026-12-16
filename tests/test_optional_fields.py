"""Driver details and the FIR number are optional: the caller may skip them and still log the claim."""
from datetime import date

from insurenow.flow import ClaimFlow, Step
from insurenow.store import SqliteClaimStore, seed_policies

OPTIONAL = ("driver_name", "driver_licence", "driver_is_insured", "fir_number")


def flow_until_narrative(loss="theft"):
    store = SqliteClaimStore(":memory:")
    seed_policies(store, demo_only=True)
    f = ClaimFlow(store, date(2026, 12, 13), lenient=True)
    f.mark_consent_given()
    for field, value in [
        ("injuries", "no"), ("policy_number", "IN-AUTO-1001"), ("caller_name", "Victor"),
        ("loss_type", loss), ("loss_date", "2026-12-10"), ("loss_time", "evening"),
        ("loss_place", "Pune"), ("narrative", "car stolen"),
    ]:
        assert f.record(field, value).ok, field
    return f


def finish(f, skip_fir=True):
    assert f.current_step() is Step.NARRATIVE
    for field in ("driver_name", "driver_licence", "driver_is_insured"):
        assert f.skip(field).ok
    assert f.record("police_informed", "no").ok
    if skip_fir:
        assert f.skip("fir_number").ok
    for field, value in (("drivable", "no"), ("vehicle_location", "Pune")):
        assert f.record(field, value).ok
    assert f.current_step() is Step.CONFIRM


def test_claim_is_logged_with_everything_optional_skipped():
    f = flow_until_narrative()
    finish(f)
    f.read_back()
    ref = f.confirm_and_submit()
    assert ref.startswith("CLM-")
    assert f.draft.driver_name is None and f.draft.fir_number is None
    assert "surveyor will collect the missing details" in f.next_prompt_hint()


def test_optional_details_are_still_asked_and_say_they_can_be_skipped():
    f = flow_until_narrative()
    assert f.current_step() is Step.NARRATIVE
    assert "skip_field" in f.next_prompt_hint()


def test_required_fields_cannot_be_skipped():
    f = flow_until_narrative()
    for name in ("caller_name", "loss_type", "drivable"):
        r = f.skip(name)
        assert not r.ok and "required" in r.reason


def test_given_values_are_kept_and_a_skipped_one_can_be_added_later():
    f = flow_until_narrative("own_damage")
    assert f.record("driver_name", "Victor").ok
    for field in ("driver_licence", "driver_is_insured"):
        assert f.skip(field).ok
    assert f.record("police_informed", "no").ok
    for field, value in (("drivable", "yes"), ("vehicle_location", "home")):
        assert f.record(field, value).ok
    assert f.current_step() is Step.CONFIRM
    assert f.record("driver_licence", "MH1220200001234").ok       # given later, before submitting
    assert f.draft.driver_licence == "MH1220200001234"
    f.read_back()
    assert f.confirm_and_submit().startswith("CLM-")


def test_a_bad_optional_value_never_escalates_it_is_skipped_after_three_tries():
    f = flow_until_narrative("own_damage")
    for _ in range(3):
        r = f.record("driver_licence", "abc")
    assert not r.ok and "optional" in r.reason
    assert f.escalation_reason is None
    assert f.current_step() is Step.NARRATIVE                      # moves on to the next detail
    assert "driver_licence" not in f.next_prompt_hint()


import pytest

from insurenow.flow import wants_speed


@pytest.mark.parametrize("text", [
    "it's urgent", "please hurry", "I'm in a hurry", "can you speed it up", "speed up please",
    "make it quick", "do it quickly", "ASAP", "I need this faster",
])
def test_wants_speed(text):
    assert wants_speed(text)


@pytest.mark.parametrize("text", [
    "I'm not in a hurry", "no rush", "it's not urgent", "no need to hurry",
    "a speeding truck hit me", "my name is Victor", "the quick brown",
])
def test_does_not_want_speed(text):
    assert not wants_speed(text)


def test_hurry_skips_every_optional_detail_and_the_claim_is_placed():
    f = flow_until_narrative()
    assert f.current_step() is Step.NARRATIVE
    assert f.skip_optional().ok
    assert f.current_step() is Step.POLICE                  # driver details are not asked
    assert f.record("police_informed", "no").ok
    assert f.current_step() is Step.VEHICLE                 # and neither is the FIR for a theft
    for field, value in (("drivable", "no"), ("vehicle_location", "Pune")):
        assert f.record(field, value).ok
    f.read_back()
    assert f.confirm_and_submit().startswith("CLM-")
    assert "surveyor will collect the missing details" in f.next_prompt_hint()


def test_hurry_still_requires_the_required_details():
    f = flow_until_narrative()
    f.skip_optional()
    f.record("police_informed", "no")
    assert not f.draft.missing_fields() == []               # drivable and location still missing
    with pytest.raises(ValueError):
        f.confirm_and_submit()


# ---- dates without a year ---------------------------------------------------

from insurenow.validators import validate_loss_date

TODAY = date(2026, 12, 16)
START, END = date(2020, 1, 1), date(2099, 12, 31)


@pytest.mark.parametrize("text, expected", [
    ("5 December", "2026-12-05"),
    ("5th of December", "2026-12-05"),
    ("December 5", "2026-12-05"),
    ("5 Dec", "2026-12-05"),
    ("05/12", "2026-12-05"),
    ("16 December", "2026-12-16"),          # today counts
    ("20 December", "2025-12-20"),          # not yet this year: rolls back to last year
    ("29 February", "2024-02-29"),          # the latest leap year that is not in the future
    ("5 December 2025", "2025-12-05"),      # a year, when given, is still honoured
    ("2026-12-05", "2026-12-05"),
])
def test_dates_without_a_year(text, expected):
    r = validate_loss_date(text, TODAY, START, END)
    assert r.ok and r.value == expected, r


def test_a_garbled_date_still_fails_and_does_not_ask_for_the_year():
    r = validate_loss_date("sometime", TODAY, START, END)
    assert not r.ok and "31 October" in r.reason and "2026" not in r.reason


def test_the_loss_date_prompt_does_not_ask_for_the_year():
    f = flow_until_narrative()
    from insurenow.flow import _ASK
    assert "year" in _ASK["loss_date"].lower() and "not ask" in _ASK["loss_date"].lower()


# ---- "today", "yesterday", weekdays ------------------------------------------
# TODAY is Wednesday 16 December 2026.

@pytest.mark.parametrize("text, expected", [
    ("today", "2026-12-16"),
    ("this morning", "2026-12-16"),
    ("just now", "2026-12-16"),
    ("yesterday", "2026-12-15"),
    ("yesterday evening", "2026-12-15"),
    ("last night", "2026-12-15"),
    ("the day before yesterday", "2026-12-14"),
    ("2 days ago", "2026-12-14"),
    ("three days ago", "2026-12-13"),
    ("a week ago", "2026-12-09"),
    ("last Friday", "2026-12-11"),
    ("on Monday", "2026-12-14"),
    ("Wednesday", "2026-12-09"),            # today is a Wednesday: the one before
])
def test_relative_dates(text, expected):
    r = validate_loss_date(text, TODAY, START, END)
    assert r.ok and r.value == expected, r


def test_relative_dates_respect_the_policy_period():
    r = validate_loss_date("yesterday", TODAY, date(2026, 12, 16), END)
    assert not r.ok and "outside" in r.reason


def test_today_follows_the_callers_zone_not_the_servers():
    from datetime import datetime, timezone
    from unittest.mock import patch

    from insurenow import clock

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc).astimezone(tz)   # 01:30 IST on the 16th

    with patch.object(clock, "datetime", Fixed):
        assert clock.local_today("Asia/Kolkata") == date(2026, 12, 16)
        assert clock.local_today("UTC") == date(2026, 12, 15)
