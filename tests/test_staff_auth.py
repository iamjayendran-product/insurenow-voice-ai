"""Staff login in front of everything except the call page (the Railway setup has no proxy)."""
import base64
from datetime import date

import pytest
from fastapi.testclient import TestClient

from insurenow.api import DEFAULT_STATIC_DIR, create_app
from insurenow.config import Settings
from insurenow.store import SqliteClaimStore, seed_policies

BASE = dict(livekit_url="wss://lk.example.test", livekit_api_key="devkey", livekit_api_secret="s" * 40)
PUBLIC = ["/", "/index.html", "/app.js", "/render.js", "/config.js", "/style.css", "/glass.css", "/call.css",
          "/logo.svg", "/favicon.svg", "/mock.js", "/orb.js", "/og.jpg", "/token", "/healthz"]
PRIVATE = ["/admin.html", "/dashboard.html", "/claims", "/callbacks", "/metrics/summary", "/metrics/calls",
           "/metrics/calls/call_000000000001/content", "/evals/summary", "/dashboard.js", "/admin.js",
           "/call-detail.js", "/metrics/assistant", "/docs", "/openapi.json"]


def _client(**kw):
    store = SqliteClaimStore(":memory:", today=lambda: date(2026, 11, 10))
    seed_policies(store)
    return TestClient(create_app(Settings(**BASE, **kw), store, static_dir=DEFAULT_STATIC_DIR))


def _basic(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


@pytest.fixture
def locked():
    return _client(staff_user="staff", staff_password="correct horse", require_login=True)


@pytest.mark.parametrize("path", PUBLIC)
def test_public_paths_need_no_login(locked, path):
    assert locked.get(path).status_code == 200, path


@pytest.mark.parametrize("path", PRIVATE)
def test_private_paths_ask_for_login(locked, path):
    r = locked.get(path)
    assert r.status_code == 401, path
    assert r.headers["www-authenticate"].startswith("Basic")
    assert "transcript" not in r.text.lower()


@pytest.mark.parametrize("path", ["/claims", "/dashboard.html", "/metrics/summary"])
def test_correct_login_passes(locked, path):
    assert locked.get(path, headers=_basic("staff", "correct horse")).status_code != 401


@pytest.mark.parametrize("hdr", [_basic("staff", "wrong"), _basic("other", "correct horse"),
                                 {"Authorization": "Basic !!!notbase64"}, {"Authorization": "Bearer x"}])
def test_wrong_or_malformed_login_is_refused(locked, hdr):
    assert locked.get("/claims", headers=hdr).status_code == 401


def test_path_tricks_do_not_bypass_login(locked):
    # ("//claims" is not tested: the HTTP client reads it as host "claims" and requests "/")
    for path in ("/claims/", "/CLAIMS", "/index.html/../claims", "/%63laims"):
        assert locked.get(path).status_code in (401, 404), path


def test_login_required_but_not_configured_fails_closed():
    c = _client(require_login=True)
    assert c.get("/claims").status_code == 503
    assert c.get("/token").status_code == 200


def test_local_dev_without_login_is_open():
    assert _client().get("/claims").status_code == 200
