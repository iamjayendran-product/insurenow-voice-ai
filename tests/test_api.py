import base64
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from insurenow.api import create_app
from insurenow.claim import CallbackRequest, ClaimDraft, LossType
from insurenow.config import Settings
from insurenow.store import SqliteClaimStore, seed_policies

SETTINGS = Settings("wss://lk.example.test", "devkey", "s" * 40)


@pytest.fixture
def store():
    s = SqliteClaimStore(":memory:", today=lambda: date(2026, 11, 10))
    seed_policies(s)
    return s


@pytest.fixture
def client(store, tmp_path):
    return TestClient(create_app(SETTINGS, store, static_dir=tmp_path / "nope"))


def claims_of(token):
    seg = token.split(".")[1]
    seg += "=" * (-len(seg) % 4)
    return json.loads(base64.urlsafe_b64decode(seg))


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_token(client):
    r = client.get("/token", params={"name": "Rajesh"})
    assert r.status_code == 200
    b = r.json()
    assert b["url"] == SETTINGS.livekit_url
    assert len(b["token"].split(".")) == 3
    assert b["room"].startswith("claim-") and len(b["room"]) == 14
    assert b["identity"].startswith("caller-") and len(b["identity"]) == 15
    c = claims_of(b["token"])
    assert c["video"]["room"] == b["room"]
    assert c["video"]["roomJoin"] is True
    assert c["sub"] == b["identity"]
    assert c["name"] == "Rajesh"
    assert c["exp"] - c["nbf"] == 15 * 60


def test_fresh_room_each_call(client):
    a = client.get("/token").json()
    b = client.get("/token").json()
    assert a["room"] != b["room"] and a["identity"] != b["identity"]


@pytest.mark.parametrize("name", ["", "   ", None])
def test_blank_name_defaults(client, name):
    params = {} if name is None else {"name": name}
    assert claims_of(client.get("/token", params=params).json()["token"])["name"] == "Caller"


def test_long_and_control_names(client):
    c = claims_of(client.get("/token", params={"name": "x" * 500}).json()["token"])
    assert len(c["name"]) == 40
    c = claims_of(client.get("/token", params={"name": "A\x00\x07b\nc\x7f"}).json()["token"])
    assert c["name"] == "Abc"
    c = claims_of(client.get("/token", params={"name": "\x01\x02"}).json()["token"])
    assert c["name"] == "Caller"


def test_claims_masked(client, store):
    store.save_claim(ClaimDraft(
        policy_number="IN-AUTO-1001", caller_phone="9876543210", caller_name="Rajesh Kumar",
        driver_licence="MH1220110012345", loss_type=LossType.OWN_DAMAGE, narrative="Hit a pole"))
    store.save_claim(ClaimDraft(policy_number="IN-AUTO-1002"))
    r = client.get("/claims")
    assert r.status_code == 200
    for raw in ("9876543210", "MH1220110012345", "IN-AUTO-1001", "Rajesh Kumar"):
        assert raw not in r.text
    rows = r.json()
    assert len(rows) == 2
    assert rows[0]["policy_number"] == "********1002"  # newest first
    assert rows[1]["caller_phone"] == "******3210"
    assert rows[1]["driver_licence"].endswith("2345")
    assert rows[1]["policy_number"].endswith("1001")
    assert rows[1]["narrative"] == "Hit a pole"


def test_callbacks_masked(client, store):
    store.save_callback(CallbackRequest(
        reason="unclear", preferred_window="evening", phone="9876543210", language="hi",
        call_id="c1", claim_snapshot={"caller_phone": "9876543210", "policy_number": "IN-AUTO-1001"}))
    r = client.get("/callbacks")
    assert r.status_code == 200
    assert "9876543210" not in r.text and "IN-AUTO-1001" not in r.text
    row = r.json()[0]
    assert row["phone"] == "******3210"
    assert row["claim_snapshot"]["caller_phone"] == "******3210"
    assert row["reason"] == "unclear"


def test_store_failure_503(tmp_path):
    class Broken:
        def list_claims(self):
            raise RuntimeError("secret 9876543210")

        list_callbacks = list_claims

    c = TestClient(create_app(SETTINGS, Broken(), static_dir=tmp_path / "nope"))
    for path in ("/claims", "/callbacks"):
        r = c.get(path)
        assert r.status_code == 503
        assert "9876543210" not in r.text


def test_static_skipped_when_absent(store, tmp_path):
    c = TestClient(create_app(SETTINGS, store, static_dir=tmp_path / "missing"))
    assert c.get("/").status_code == 404
    assert c.get("/healthz").status_code == 200


def test_static_mounted_when_present(store, tmp_path):
    (tmp_path / "index.html").write_text("<h1>hi</h1>")
    c = TestClient(create_app(SETTINGS, store, static_dir=tmp_path))
    assert "<h1>hi</h1>" in c.get("/").text
    assert c.get("/healthz").json() == {"status": "ok"}
    assert c.get("/claims").status_code == 200
