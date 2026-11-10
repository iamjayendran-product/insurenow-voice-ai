"""Offline checks on the static demo UI served by the real web/ directory."""
import re
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from insurenow.api import DEFAULT_STATIC_DIR, create_app
from insurenow.config import Settings
from insurenow.store import SqliteClaimStore, seed_policies

WEB = Path(DEFAULT_STATIC_DIR)
JS_FILES = ["app.js", "render.js", "mock.js", "admin.js", "config.js"]
SETTINGS = Settings("wss://lk.example.test", "devkey", "s" * 40)


@pytest.fixture
def client():
    store = SqliteClaimStore(":memory:", today=lambda: date(2026, 11, 10))
    seed_policies(store)
    return TestClient(create_app(SETTINGS, store))


@pytest.mark.parametrize("path,ctype", [
    ("/", "text/html"), ("/index.html", "text/html"), ("/admin.html", "text/html"),
    ("/style.css", "text/css"), ("/app.js", "javascript"), ("/render.js", "javascript"),
    ("/mock.js", "javascript"), ("/admin.js", "javascript"), ("/config.js", "javascript"),
])
def test_assets_served(client, path, ctype):
    r = client.get(path)
    assert r.status_code == 200
    assert ctype in r.headers["content-type"]
    assert r.text.strip()


def test_index_references_assets(client):
    html = client.get("/").text
    assert 'href="style.css"' in html or 'href="/style.css"' in html
    assert re.search(r'<script[^>]+type="module"[^>]+src="/?app\.js"', html)


@pytest.mark.parametrize("name", ["index.html", "admin.html"])
def test_no_inline_handlers_or_scripts(name):
    html = (WEB / name).read_text()
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, re.S | re.I):
        assert "src=" in m.group(1) and not m.group(2).strip()


@pytest.mark.parametrize("name", JS_FILES)
def test_js_has_no_innerhtml(name):
    src = (WEB / name).read_text()
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", src)
    assert "localStorage" not in src


def test_cdn_version_pinned_in_single_place():
    cfg = (WEB / "config.js").read_text()
    m = re.search(r'LIVEKIT_CLIENT_VERSION\s*=\s*"(\d+\.\d+\.\d+)"', cfg)
    assert m, "exact semver constant required"
    for name in JS_FILES:
        if name == "config.js":
            continue
        assert not re.search(r"livekit-client@", (WEB / name).read_text())
    assert "livekit-client@${" in cfg or "livekit-client@" + m.group(1) in cfg


def test_api_not_shadowed(client):
    assert client.get("/claims").json() == []
    assert client.get("/callbacks").json() == []
    assert client.get("/healthz").json() == {"status": "ok"}
    assert "token" in client.get("/token").json()
