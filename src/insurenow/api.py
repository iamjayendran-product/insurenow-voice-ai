"""Token and admin API for the Arun demo.

There is NO authentication: this is a local demo. Do not expose it publicly.
Claim and callback lists are PII-masked. Nothing here logs request params,
tokens or field values.

Run: uvicorn insurenow.api:app_factory --factory
"""
from __future__ import annotations

import re
import secrets
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from livekit import api as lk

from .config import Settings, load_settings
from .pii import mask_pii_fields
from .store import ClaimStore, SqliteClaimStore, seed_policies

DEFAULT_STATIC_DIR = Path(__file__).resolve().parents[2] / "web"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_name(name: str | None) -> str:
    cleaned = _CONTROL.sub("", name or "").strip()[:40].strip()
    return cleaned or "Caller"


def create_app(
    settings: Settings | None = None,
    store: ClaimStore | None = None,
    static_dir: Path | str | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    if store is None:
        sqlite = SqliteClaimStore(settings.db_path)
        seed_policies(sqlite)
        store = sqlite
    app = FastAPI(title="Insure Now Arun API")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/token")
    def token(name: str | None = None) -> dict:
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
        return {"url": settings.livekit_url, "token": jwt, "room": room, "identity": identity}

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

    directory = Path(static_dir) if static_dir is not None else DEFAULT_STATIC_DIR
    if directory.is_dir():
        app.mount("/", StaticFiles(directory=directory, html=True), name="web")
    return app


def app_factory() -> FastAPI:
    return create_app()
