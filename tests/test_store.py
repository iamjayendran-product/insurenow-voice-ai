import json
import re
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


def test_theft_without_fir_missing():
    d = ClaimDraft(loss_type=LossType.THEFT, police_informed=False)
    assert "fir_number" in d.missing_fields()
    d2 = ClaimDraft(loss_type=LossType.OWN_DAMAGE)
    assert "fir_number" not in d2.missing_fields()
    d3 = ClaimDraft(loss_type=LossType.THEFT, fir_number="12/2026")
    assert "fir_number" not in d3.missing_fields()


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
    assert len(SEED_POLICIES) == 5
    assert len({p.policy_number for p in SEED_POLICIES}) == 5
    n = store._conn.execute("select count(*) from policies").fetchone()[0]
    assert n == 5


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
