"""Offline checks on the static demo UI served by the real web/ directory."""
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from insurenow.agent import STATE_TOPIC
from insurenow.api import DEFAULT_STATIC_DIR, create_app
from insurenow.config import Settings
from insurenow.store import SqliteClaimStore, seed_policies

WEB = Path(DEFAULT_STATIC_DIR)
JS_FILES = ["app.js", "orb.js", "render.js", "mock.js", "admin.js", "config.js",
            "dashboard.js", "dashboard-render.js", "dashboard-mock.js", "calls-logic.js", "call-detail.js", "call-tabs.js", "call-cost.js"]
HTML_FILES = ["index.html", "admin.html", "dashboard.html"]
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
    ("/dashboard.html", "text/html"), ("/dashboard.js", "javascript"), ("/dashboard-render.js", "javascript"),
    ("/dashboard-mock.js", "javascript"), ("/dashboard.css", "text/css"),
    ("/calls-logic.js", "javascript"), ("/call-detail.js", "javascript"), ("/call-tabs.js", "javascript"), ("/call-cost.js", "javascript"),
    ("/glass.css", "text/css"), ("/call.css", "text/css"), ("/logo.svg", "image/svg+xml"),
    ("/favicon.svg", "image/svg+xml"),
])
def test_assets_served(client, path, ctype):
    r = client.get(path)
    assert r.status_code == 200
    assert ctype in r.headers["content-type"]
    assert r.text.strip()


def test_share_preview_image_is_served_and_linked(client):
    html = client.get("/").text
    assert re.search(r'property="og:image" content="https://[^"]+/og\.jpg"', html)
    r = client.get("/og.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"


def test_index_references_assets(client):
    html = client.get("/").text
    assert 'href="style.css"' in html or 'href="/style.css"' in html
    assert re.search(r'<script[^>]+type="module"[^>]+src="/?app\.js"', html)


@pytest.mark.parametrize("name", HTML_FILES)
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


def test_every_web_js_file_is_checked():
    assert sorted(p.name for p in WEB.glob("*.js")) == sorted(JS_FILES)


def test_cdn_version_pinned_in_single_place():
    cfg = (WEB / "config.js").read_text()
    m = re.search(r'LIVEKIT_CLIENT_VERSION\s*=\s*"(\d+\.\d+\.\d+)"', cfg)
    assert m, "exact semver constant required"
    for name in JS_FILES:
        if name == "config.js":
            continue
        assert not re.search(r"livekit-client@", (WEB / name).read_text())
    assert "livekit-client@${LIVEKIT_CLIENT_VERSION}" in cfg


def test_api_not_shadowed(client):
    assert client.get("/claims").json() == []
    assert client.get("/callbacks").json() == []
    assert client.get("/healthz").json() == {"status": "ok"}
    assert "token" in client.get("/token").json()


def test_topics_match_backend():
    cfg = (WEB / "config.js").read_text()
    assert f'CLAIM_STATE_TOPIC = "{STATE_TOPIC}"' in cfg
    assert 'TRANSCRIPTION_TOPIC = "lk.transcription"' in cfg


def test_mock_and_live_share_render_functions():
    app, mock = (WEB / "app.js").read_text(), (WEB / "mock.js").read_text()
    assert "applyClaimState" in app and "from \"./render.js\"" in app
    # mock.js only produces payloads; app.js feeds both paths through the same sinks
    assert "playMock(mockMode, { ...sinks" in app
    assert "state: (s) => applyClaimState(panel, s)" in app
    assert "innerHTML" not in mock


def test_emergency_banner_is_assertive():
    assert 'role", "alert"' in (WEB / "render.js").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_logic_unit_tests():
    r = subprocess.run(["node", str(Path(__file__).parent / "web_logic.test.mjs")],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("name", ["index.html", "admin.html"])
def test_nav_links_to_dashboard(name):
    html = (WEB / name).read_text()
    assert '<a href="/dashboard.html">Dashboard</a>' in html
    assert "coming soon" not in html.lower()


def test_dashboard_page_references_and_nav(client):
    html = client.get("/dashboard.html").text
    assert re.search(r'<script[^>]+type="module"[^>]+src="dashboard\.js"', html)
    assert 'href="style.css"' in html and 'href="dashboard.css"' in html
    assert '<a href="/index.html">Call</a>' in html and '<a href="/admin.html">Admin</a>' in html
    assert 'href="/dashboard.html" aria-current="page"' in html
    # aria-live only on the status badge region
    assert html.count("aria-live") == 1 and 'id="status-region"' in html.split("aria-live")[0][-200:]
    for panel in ("kpis", "safety", "funnel", "latency", "quality", "escalations", "cost", "evals", "calls"):
        assert f'id="{panel}"' in html
    for opt in ("1h", "24h", "7d", "30d"):
        assert f'value="{opt}"' in html
    assert "<main" in html and "<header" in html and "<nav" in html


def test_dashboard_mock_and_live_share_renderer():
    js = (WEB / "dashboard.js").read_text()
    assert 'import { renderDashboard } from "./dashboard-render.js"' in js
    assert js.count("renderDashboard(") == 1  # one call site for both paths
    assert "./dashboard-mock.js" in js and "mockBundle" in js
    assert "setTimeout(loop" in js and "document.hidden" in js and "mine !== seq" in js
    assert "console." not in js and "console." not in (WEB / "dashboard-render.js").read_text()
    for path in ("/metrics/summary", "/metrics/funnel", "/metrics/latency", "/metrics/calls", "/evals/summary",
                 "/metrics/calls/"):
        assert path in js
    assert "fetch" not in (WEB / "dashboard-mock.js").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_dashboard_logic_unit_tests():
    r = subprocess.run(["node", str(Path(__file__).parent / "dashboard_logic.test.mjs")],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("name", HTML_FILES)
def test_pages_use_glass_theme_brand_and_logo(client, name):
    html = client.get("/" + name).text
    assert 'href="glass.css"' in html
    assert "theme-glass" in html
    assert "<h1>InsureNow <span>VoiceAI Agent</span></h1>" in html and "Insure Now" not in html
    assert 'class="logo"' in html and 'href="favicon.svg"' in html


def test_call_page_controls_are_icon_buttons_with_state_labels(client):
    html = client.get("/").text
    assert 'id="call-btn"' in html and 'aria-label="Start call"' in html
    assert 'id="mute-btn"' in html and 'aria-pressed="false"' in html
    assert 'id="orb"' in html and 'src="orb.js"' in html and 'id="caption"' in html
    css = client.get("/call.css").text
    assert "--start" in css and "--end" in css


def test_dashboard_has_overview_and_calls_views(client):
    html = client.get("/dashboard.html").text
    for ident in ("tab-overview", "tab-calls", "view-overview", "view-calls", "calls-layout", "call-filters",
                  "call-search", "call-list", "call-detail", "call-type", "assistant-strip"):
        assert f'id="{ident}"' in html, ident
    assert 'href="#/overview"' in html and 'href="#/calls"' in html
    assert html.count("aria-live") == 1          # only the overall-status region announces updates


def test_calls_view_wiring(client):
    js = client.get("/dashboard.js").text
    assert "parseRoute" in js and "hashchange" in js and "src.detail" in js
    assert "/metrics/calls/${encodeURIComponent(callId)}" in js
    assert "console." not in js and "console." not in client.get("/call-detail.js").text
    detail = client.get("/call-detail.js").text
    assert "innerHTML" not in detail and "innerHTML" not in client.get("/calls-logic.js").text   # DOM built, never HTML strings
    assert "fetch" not in client.get("/calls-logic.js").text


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_calls_logic_unit_tests():
    r = subprocess.run(["node", str(Path(__file__).parent / "calls_logic.test.mjs")],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr


def test_privacy_text_matches_what_is_stored(client):
    stale = ("never shown here", "or transcripts are shown")
    for path in ("/call-detail.js", "/dashboard-render.js", "/call-tabs.js"):
        text = client.get(path).text
        assert not any(p in text for p in stale), path
    assert "conversation text is saved" in client.get("/index.html").text
    assert "record_calls" in client.get("/app.js").text
