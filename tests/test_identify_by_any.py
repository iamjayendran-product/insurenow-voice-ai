"""Any one of the policy number, the registration or the mobile number gets a caller through."""
from datetime import date

import pytest

from insurenow.flow import ClaimFlow, Step
from insurenow.store import SqliteClaimStore, seed_policies


def make(lenient=False):
    store = SqliteClaimStore(":memory:")
    seed_policies(store, demo_only=True)
    f = ClaimFlow(store, date(2026, 12, 13), lenient=lenient)
    f.mark_consent_given()
    assert f.record("injuries", "no").ok
    return f


@pytest.mark.parametrize("field, value", [
    ("policy_number", "IN-AUTO-1001"),
    ("vehicle_registration", "M H 1 2 A B 1 2 3 4"),
    ("caller_phone", "98765 01001"),
])
def test_one_identifier_fills_in_the_rest(field, value):
    f = make()
    assert f.current_step() is Step.POLICY
    r = f.record(field, value)
    assert r.ok, r.reason
    assert (f.draft.policy_number, f.draft.vehicle_registration, f.draft.caller_phone) == (
        "IN-AUTO-1001", "MH12AB1234", "9876501001")
    assert f.next_prompt_hint().lower().count("name") == 1     # only the caller's name is left
    assert f.record("caller_name", "Victor").ok
    assert f.current_step() is Step.LOSS


def test_first_hint_asks_for_just_one():
    hint = make().next_prompt_hint().lower()
    assert "any one" in hint and "do not ask for the other two" in hint


def test_identifier_that_is_not_on_file_still_gets_through():
    f = make()
    assert f.record("vehicle_registration", "ZZ99ZZ9999").ok     # unknown plate: kept as given
    assert f.record("caller_name", "Victor").ok
    assert f.current_step() is Step.LOSS


def test_demo_mode_accepts_a_well_formed_unknown_policy_number():
    f = make(lenient=True)
    assert f.record("policy_number", "IN-AUTO-4321").ok
    assert f.draft.policy_number == "IN-AUTO-4321"
    assert f.record("caller_name", "Victor").ok
    assert f.current_step() is Step.LOSS


def test_strict_mode_still_rejects_an_unknown_policy_number():
    f = make(lenient=False)
    r = f.record("policy_number", "IN-AUTO-4321")
    assert not r.ok and "registration number or the mobile number" in r.reason


def test_demo_mode_rejects_a_malformed_policy_number():
    f = make(lenient=True)
    assert not f.record("policy_number", "banana").ok


def test_demo_mode_keeps_a_different_registration():
    f = make(lenient=True)
    f.record("policy_number", "IN-AUTO-1003")
    assert f.record("vehicle_registration", "MH01ZZ9999").ok
    assert f.draft.vehicle_registration == "MH01ZZ9999"
