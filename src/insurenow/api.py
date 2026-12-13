"""Token and admin API for the David demo.

There is NO authentication: this is a local demo. Do not expose it publicly.
Claim and callback lists are PII-masked. Nothing here logs request params,
tokens or field values.

Dashboard routes (/metrics/*, /evals/*; payloads built and sanitised in
dashboard.py) return only aggregated, masked or ID-level data. `since` is
ISO-8601 or relative (15m, 1h, 24h, 7d; default 24h); invalid parameters give
422 with a short message, store failures 503.

Run: uvicorn insurenow.api:app_factory --factory
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from livekit import api as lk

from . import dashboard as dash
from .config import Settings, load_settings
from .metrics import CostRates, Targets, load_cost_rates
from .pii import mask_pii_fields
from .ratelimit import SlidingWindow, client_ip
from .store import ClaimStore, SqliteClaimStore, seed_policies

DEFAULT_STATIC_DIR = Path(__file__).resolve().parents[2] / "web"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_name(name: str | None) -> str:
    cleaned = _CONTROL.sub("", name or "").strip()[:40].strip()
    return cleaned or "Caller"


# The only paths a caller needs: the call page, its assets, a room token and the health check.
# Everything else (admin, dashboard, claims, callbacks, /metrics/* with transcripts, /evals/*,
# the OpenAPI docs) is staff-only. Exact matches on the decoded path: anything unlisted is private.
PUBLIC_PATHS = frozenset({
    "/", "/index.html", "/app.js", "/render.js", "/config.js", "/mock.js", "/style.css", "/glass.css",
    "/call.css", "/orb.js", "/og.jpg", "/logo.svg", "/favicon.svg", "/token", "/healthz",
})


def _install_staff_login(app: FastAPI, settings: Settings) -> None:
    """HTTP Basic login for everything but PUBLIC_PATHS. On when a login is configured or
    required; required with none configured, private paths answer 503 (fail closed)."""
    user, password = settings.staff_user, settings.staff_password
    configured = bool(user and password)
    if not (configured or settings.require_login):
        return  # local development: open, as before
    expected = f"{user}:{password}".encode() if configured else b""

    @app.middleware("http")
    async def staff_login(request: Request, call_next):
        if request.scope.get("path") in PUBLIC_PATHS:
            return await call_next(request)
        if not configured:
            return JSONResponse({"detail": "Staff login is not configured"}, status_code=503)
        auth = request.headers.get("authorization", "")
        given = b""
        if auth[:6].lower() == "basic ":
            try:
                given = base64.b64decode(auth[6:].strip(), validate=True)
            except (binascii.Error, ValueError):
                given = b""
        if not given or not secrets.compare_digest(given, expected):
            return JSONResponse({"detail": "Login required"}, status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="InsureNow staff", charset="UTF-8"'})
        return await call_next(request)


def create_app(
    settings: Settings | None = None,
    store: ClaimStore | None = None,
    static_dir: Path | str | None = None,
    *,
    cost_rates: CostRates | None = None,
    targets: Targets | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """cost_rates default to the COST_* env vars (read once, here); targets to
    metrics.Targets(); clock (aware UTC "now") to the wall clock."""
    settings = settings or load_settings()
    rates = cost_rates if cost_rates is not None else load_cost_rates(os.environ)
    goals = targets if targets is not None else Targets()
    now = clock or (lambda: datetime.now(timezone.utc))
    if store is None:
        sqlite = SqliteClaimStore(settings.db_path)
        seed_policies(sqlite, demo_only=True)
        store = sqlite
    app = FastAPI(title="InsureNow API")
    _install_staff_login(app, settings)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    per_ip = SlidingWindow(settings.token_per_ip, settings.token_window_s)
    overall = SlidingWindow(settings.token_global, settings.token_window_s)

    @app.get("/token")
    def token(request: Request, name: str | None = None):
        ip = client_ip(request.headers.get("x-forwarded-for"),
                       request.client.host if request.client else None)
        wait = per_ip.check(ip)
        if wait is None:
            wait = overall.check("*")
        if wait is not None:
            return JSONResponse({"detail": "Too many calls started. Please try again later."},
                                status_code=429, headers={"Retry-After": str(int(wait))})
        room = f"claim-{secrets.token_hex(4)}"
        identity = f"caller-{secrets.token_hex(4)}"
        jwt = (
            lk.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
            .with_identity(identity)
            .with_name(_clean_name(name))
            .with_ttl(timedelta(minutes=15))
            .with_grants(lk.VideoGrants(
                room_join=True, room=room,
                can_publish=True, can_subscribe=True, can_publish_data=True,
            ))
            .to_jwt()
        )
        return {"url": settings.livekit_url, "token": jwt, "room": room, "identity": identity,
                "record_calls": settings.record_calls}

    def _listing(fetch) -> JSONResponse:
        try:
            rows = list(fetch())
        except Exception:
            return JSONResponse({"detail": "Store unavailable"}, status_code=503)
        return JSONResponse(mask_pii_fields(rows[::-1]))

    @app.get("/claims")
    def claims():
        return _listing(store.list_claims)

    @app.get("/callbacks")
    def callbacks():
        return _listing(store.list_callbacks)

    # ---- dashboard ---------------------------------------------------------------

    def _bad(e: dash.BadParam) -> JSONResponse:
        return JSONResponse({"detail": str(e)}, status_code=422)

    def _unavailable() -> JSONResponse:
        return JSONResponse({"detail": "Store unavailable"}, status_code=503)

    def _since(request: Request) -> tuple[datetime, datetime]:
        t = dash.utc(now())
        return dash.parse_since(request.query_params.get("since"), t), t

    @app.get("/metrics/summary")
    def metrics_summary(request: Request):
        try:
            since, t = _since(request)
        except dash.BadParam as e:
            return _bad(e)
        try:
            rows, truncated = dash.read_events(store, min(since, dash.month_start(t)))
            return JSONResponse(dash.summary_payload(rows, since, t, rates, goals, truncated))
        except Exception:
            return _unavailable()

    @app.get("/metrics/funnel")
    def metrics_funnel(request: Request):
        try:
            since, _ = _since(request)
        except dash.BadParam as e:
            return _bad(e)
        try:
            rows, _ = dash.read_events(store, since)
            return JSONResponse(dash.funnel_payload(rows, since))
        except Exception:
            return _unavailable()

    @app.get("/metrics/latency")
    def metrics_latency(request: Request):
        try:
            since, t = _since(request)
            bucket = dash.parse_bucket(request.query_params.get("bucket"))
        except dash.BadParam as e:
            return _bad(e)
        try:
            rows, _ = dash.read_events(store, since)
            return JSONResponse(dash.latency_payload(rows, since, t, bucket))
        except Exception:
            return _unavailable()

    @app.get("/metrics/assistant")
    def metrics_assistant():
        try:
            t = dash.utc(now())
            rows, _ = dash.read_events(store, t - timedelta(hours=24))
            return JSONResponse(dash.assistant_payload(rows, t - timedelta(hours=24), rates, settings.llm_model,
                                                       settings.stt_provider, settings.tts_provider))
        except Exception:
            return _unavailable()

    @app.get("/metrics/calls")
    def metrics_calls(request: Request):
        try:
            since, _ = _since(request)
            limit = dash.parse_int(request.query_params.get("limit"), "limit", 1, 200, 50)
        except dash.BadParam as e:
            return _bad(e)
        try:
            rows, _ = dash.read_events(store, since)
            return JSONResponse(dash.calls_payload(rows, since, limit, request.query_params.get("call_id")))
        except Exception:
            return _unavailable()

    @app.get("/metrics/calls/{call_id}")
    def metrics_call_detail(call_id: str):
        try:
            cid = dash.parse_call_id(call_id)
        except dash.BadParam as e:
            return _bad(e)
        try:
            payload = dash.call_detail_payload(cid, store.list_events(call_id=cid), rates)
        except Exception:
            return _unavailable()
        if payload is None:
            return JSONResponse({"detail": "Unknown call"}, status_code=404)
        return JSONResponse(payload)

    @app.get("/metrics/calls/{call_id}/content")
    def metrics_call_content(call_id: str):
        try:
            cid = dash.parse_call_id(call_id)
        except dash.BadParam as e:
            return _bad(e)
        try:
            payload = dash.content_payload(cid, store.list_events(call_id=cid),
                                           store.list_messages(cid), store.list_field_values(cid))
        except Exception:
            return _unavailable()
        if payload is None:
            return JSONResponse({"detail": "Unknown call"}, status_code=404)
        return JSONResponse(payload)

    @app.get("/metrics/calls/{call_id}/events")
    def metrics_call_events(call_id: str):
        try:
            cid = dash.parse_call_id(call_id)
        except dash.BadParam as e:
            return _bad(e)
        try:
            payload = dash.call_events_payload(cid, store.list_events(call_id=cid))
        except Exception:
            return _unavailable()
        if payload is None:
            return JSONResponse({"detail": "Unknown call"}, status_code=404)
        return JSONResponse(payload)

    @app.get("/evals/runs")
    def eval_runs(request: Request):
        try:
            limit = dash.parse_int(request.query_params.get("limit"), "limit", 1, 200, 50)
            baseline_only = dash.parse_flag(request.query_params.get("baseline_only"), "baseline_only")
        except dash.BadParam as e:
            return _bad(e)
        try:
            runs = store.list_eval_runs(limit=limit, baseline_only=baseline_only)
            return JSONResponse(mask_pii_fields([dash.clean_run(r) for r in runs]))
        except Exception:
            return _unavailable()

    @app.get("/evals/summary")
    def eval_summary():
        try:
            return JSONResponse(dash.eval_summary_payload(store))
        except Exception:
            return _unavailable()

    @app.get("/evals/runs/{run_id}")
    def eval_run(run_id: str):
        try:
            rid = dash.parse_run_id(run_id)
        except dash.BadParam as e:
            return _bad(e)
        try:
            run = store.get_eval_run(rid)
            if run is None:
                return JSONResponse({"detail": "Unknown eval run"}, status_code=404)
            return JSONResponse(dash.run_detail_payload(store, run))
        except Exception:
            return _unavailable()

    directory = Path(static_dir) if static_dir is not None else DEFAULT_STATIC_DIR
    if directory.is_dir():
        app.mount("/", StaticFiles(directory=directory, html=True), name="web")
    return app


def app_factory() -> FastAPI:
    return create_app()
