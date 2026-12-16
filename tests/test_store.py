import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from insurenow.claim import CallbackRequest, ClaimDraft, LossType
from insurenow.store import SEED_POLICIES, SqliteClaimStore, get_seed_policy, seed_policies


@pytest.fixture
def store():
    s = SqliteClaimStore(":memory:", today=lambda: date(2026, 11, 10))
    seed_policies(s)
    return s


def test_seeded_valid_policy_found(store):
    p = store.get_policy(get_seed_policy("valid").policy_number)
    assert p is not None and p.status == "active"
    assert p == get_seed_policy("valid")


def test_unknown_policy_none(store):
    assert store.get_policy("NOPE-0000") is None


def test_save_claim_round_trip(store):
    d = ClaimDraft(policy_number="IN-AUTO-1001", loss_type=LossType.OWN_DAMAGE, drivable=True)
    ref = store.save_claim(d)
    assert re.match(r"^CLM-\d{4}-\d{6}$", ref)
    claims = store.list_claims()
    assert len(claims) == 1
    assert claims[0]["reference"] == ref
    assert claims[0]["policy_number"] == "IN-AUTO-1001"
    assert claims[0]["loss_type"] == "own_damage"
    assert "created_at" in claims[0]


def test_sequence_increments(store):
    assert store.save_claim(ClaimDraft()) == "CLM-2026-000001"
    assert store.save_claim(ClaimDraft()) == "CLM-2026-000002"


def test_fir_and_driver_details_are_optional():
    d = ClaimDraft(loss_type=LossType.THEFT, police_informed=False)
    assert not {"fir_number", "driver_name", "driver_licence", "driver_is_insured"} & set(d.missing_fields())
    assert "fir_number" in d.optional_gaps()                    # still asked, but never required
    assert "fir_number" not in ClaimDraft(loss_type=LossType.OWN_DAMAGE).optional_gaps()
    assert "fir_number" not in ClaimDraft(loss_type=LossType.THEFT, fir_number="12/2026").optional_gaps()


def test_false_boolean_is_answered():
    d = ClaimDraft(injuries=False)
    assert "injuries" not in d.missing_fields()
    assert "police_informed" in d.missing_fields()


def test_missing_fields_order_and_empty():
    from insurenow.claim import REQUIRED_ORDER
    assert ClaimDraft().missing_fields()[0] == REQUIRED_ORDER[0]
    full = ClaimDraft(
        policy_number="a", vehicle_registration="b", caller_name="c", caller_phone="d",
        loss_type=LossType.FIRE, loss_date="2026-01-01", loss_time="10:00", loss_place="x",
        narrative="n", driver_name="dn", driver_licence="dl", driver_is_insured=True,
        injuries=False, police_informed=False, drivable=False, vehicle_location="y",
    )
    assert full.missing_fields() == []


def test_callback_round_trip(store):
    cid = store.save_callback(CallbackRequest(reason="r", preferred_window="evening", phone="9876543210"))
    assert cid == "CB-000001"
    cbs = store.list_callbacks()
    assert len(cbs) == 1 and cbs[0]["id"] == cid and cbs[0]["reason"] == "r"
    assert cbs[0]["language"] == "en"


def test_seed_idempotent(store):
    seed_policies(store)
    seed_policies(store)
    assert len({p.policy_number for p in SEED_POLICIES}) == len(SEED_POLICIES) == 7
    assert len(store.list_policies()) == 7


def test_demo_seed_has_only_active_policies_until_2099():
    from insurenow.store import DEMO_POLICIES
    store = SqliteClaimStore(":memory:")
    seed_policies(store, demo_only=True)
    assert len(store.list_policies()) == len(DEMO_POLICIES) == 5
    assert all(p.status == "active" and p.end_date.year == 2099 and p.phone for p in store.list_policies())


def test_policy_is_found_by_phone_or_registration():
    store = SqliteClaimStore(":memory:")
    seed_policies(store, demo_only=True)
    assert store.find_policy_by_phone("98765 01001").policy_number == "IN-AUTO-1001"
    assert store.find_policy_by_phone("+91 9876501003").policy_number == "IN-AUTO-1003"
    assert store.find_policy_by_registration("mh 12 ab-1234").policy_number == "IN-AUTO-1001"
    assert store.find_policy_by_phone("9000000000") is None and store.find_policy_by_registration("ZZ99ZZ9999") is None


def test_covers_reasons():
    valid = get_seed_policy("valid")
    assert valid.covers(date(2026, 5, 1), valid.vehicle_registration) == (True, None)
    ok, reason = get_seed_policy("expired").covers(date(2026, 5, 1), get_seed_policy("expired").vehicle_registration)
    assert not ok and "expired" in reason
    op = get_seed_policy("out_of_period")
    ok, reason = op.covers(date(2026, 3, 1), op.vehicle_registration)
    assert not ok and "period" in reason
    ok, reason = valid.covers(date(2026, 5, 1), "MH01ZZ9999")
    assert not ok and "vehicle" in reason


def test_to_dict_json_safe():
    d = ClaimDraft(loss_type=LossType.GLASS, injuries=False)
    out = json.loads(json.dumps(d.to_dict()))
    assert out["loss_type"] == "glass" and out["injuries"] is False


def test_covers_boundaries():
    p = get_seed_policy("valid")
    reg = p.vehicle_registration
    assert p.covers(p.start_date, reg)[0]
    assert p.covers(p.end_date, reg)[0]
    from datetime import timedelta
    assert not p.covers(p.start_date - timedelta(days=1), reg)[0]
    assert not p.covers(p.end_date + timedelta(days=1), reg)[0]


def test_covers_precedence_period_before_vehicle():
    p = get_seed_policy("out_of_period")
    ok, reason = p.covers(date(2026, 3, 1), "MH01ZZ9999")
    assert not ok and "period" in reason


def test_covers_normalises_registration():
    p = get_seed_policy("valid")
    assert p.covers(date(2026, 5, 1), "mh-12 ab-1234")[0]


def test_whitespace_strings_are_missing():
    d = ClaimDraft(policy_number="   ", loss_place="")
    m = d.missing_fields()
    assert "policy_number" in m and "loss_place" in m


def test_per_year_sequence():
    today = [date(2026, 12, 31)]
    s = SqliteClaimStore(":memory:", today=lambda: today[0])
    assert s.save_claim(ClaimDraft()) == "CLM-2026-000001"
    assert s.save_claim(ClaimDraft()) == "CLM-2026-000002"
    today[0] = date(2027, 1, 1)
    assert s.save_claim(ClaimDraft()) == "CLM-2027-000001"
    assert s.save_callback(CallbackRequest("r", "w", "p")) == "CB-000001"
    today[0] = date(2028, 1, 1)
    assert s.save_callback(CallbackRequest("r", "w", "p")) == "CB-000002"


@pytest.mark.parametrize("kind", ["file", "memory"])
def test_threaded_use(kind, tmp_path):
    path = str(tmp_path / "t.db") if kind == "file" else ":memory:"
    s = SqliteClaimStore(path, today=lambda: date(2026, 1, 1))
    seed_policies(s)

    def work(i):
        assert s.get_policy("IN-AUTO-1001") is not None
        return s.save_claim(ClaimDraft(caller_name=f"c{i}")), s.save_callback(
            CallbackRequest("r", "w", "p"))

    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(work, range(40)))
    assert len({r[0] for r in res}) == 40
    assert len({r[1] for r in res}) == 40
    assert len(s.list_claims()) == 40
    s.close()


def test_two_stores_same_file(tmp_path):
    path = str(tmp_path / "shared.db")
    a, b = SqliteClaimStore(path), SqliteClaimStore(path)
    r1, r2 = a.save_claim(ClaimDraft()), b.save_claim(ClaimDraft())
    assert r1 != r2


def test_messages_roundtrip(store):
    store.add_message("call_a", "2026-12-07T10:00:00+00:00", "user", "message", "my plate is MH12AB1234")
    store.add_message("call_a", "2026-12-07T10:00:01+00:00", "assistant", "tool_call", "record_field", {"field": "x"})
    store.add_message("call_b", "2026-12-07T10:00:02+00:00", "user", "message", "other call")
    rows = store.list_messages("call_a")
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert rows[0]["text"] == "my plate is MH12AB1234"
    assert rows[1]["data"] == {"field": "x"} and rows[1]["kind"] == "tool_call"


def test_field_values_roundtrip_latest_last(store):
    store.add_field_value("call_a", "2026-12-07T10:00:00+00:00", "caller_name", "Raj")
    store.add_field_value("call_a", "2026-12-07T10:00:05+00:00", "caller_name", "Rajesh")
    rows = store.list_field_values("call_a")
    assert [r["value"] for r in rows] == ["Raj", "Rajesh"]
    assert store.list_field_values("call_zzz") == []


def test_content_tables_isolated_from_events(store):
    store.add_message("call_a", "2026-12-07T10:00:00+00:00", "user", "message", "hello")
    store.add_field_value("call_a", "2026-12-07T10:00:00+00:00", "caller_name", "Raj")
    assert store.list_events() == []
