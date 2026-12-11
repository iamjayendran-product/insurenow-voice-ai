import pytest
from fastapi.testclient import TestClient

from insurenow.api import DEFAULT_STATIC_DIR, create_app
from insurenow.config import Settings, load_settings
from insurenow.ratelimit import SlidingWindow, client_ip
from insurenow.store import SqliteClaimStore

BASE = dict(livekit_url="wss://lk.example.test", livekit_api_key="devkey", livekit_api_secret="s" * 40)


def _client(**kw):
    return TestClient(create_app(Settings(**BASE, **kw), SqliteClaimStore(":memory:"), static_dir=DEFAULT_STATIC_DIR))


def test_per_ip_limit_then_429_with_retry_after():
    c = _client(token_per_ip=2)
    assert c.get("/token").status_code == 200
    assert c.get("/token").status_code == 200
    r = c.get("/token")
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


def test_other_ip_not_affected_and_spoofed_leading_xff_ignored():
    c = _client(token_per_ip=1)
    assert c.get("/token", headers={"x-forwarded-for": "1.1.1.1, 9.9.9.9"}).status_code == 200
    # a new fake leading entry does not buy a fresh allowance: the proxy-added last entry counts
    assert c.get("/token", headers={"x-forwarded-for": "2.2.2.2, 9.9.9.9"}).status_code == 429
    assert c.get("/token", headers={"x-forwarded-for": "8.8.8.8"}).status_code == 200


def test_global_limit():
    c = _client(token_per_ip=0, token_global=2)
    assert [c.get("/token", headers={"x-forwarded-for": f"3.3.3.{i}"}).status_code for i in range(3)] == [200, 200, 429]


def test_window_expires():
    t = [0.0]
    w = SlidingWindow(1, 10, clock=lambda: t[0])
    assert w.check("a") is None and w.check("a") is not None
    t[0] = 11
    assert w.check("a") is None


def test_client_ip():
    assert client_ip("1.1.1.1, 2.2.2.2", "p") == "2.2.2.2"
    assert client_ip(None, "p") == "p"


def test_settings_defaults_and_overrides():
    env = dict(LIVEKIT_URL="u", LIVEKIT_API_KEY="k", LIVEKIT_API_SECRET="s")
    s = load_settings(env)
    assert (s.token_per_ip, s.token_global, s.max_call_seconds) == (5, 60, 600)
    s = load_settings({**env, "MAX_CALL_SECONDS": "120", "TOKEN_RATE_PER_IP": "0"})
    assert (s.max_call_seconds, s.token_per_ip) == (120, 0)
    with pytest.raises(ValueError):
        load_settings({**env, "MAX_CALL_SECONDS": "abc"})
