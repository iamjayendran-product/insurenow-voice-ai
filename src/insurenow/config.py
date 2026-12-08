"""Environment-driven settings. Vendor selection (STT/TTS/LLM) lives here only."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class Settings:
    livekit_url: str
    livekit_api_key: str
    livekit_api_secret: str
    llm_model: str = "claude-haiku-5-5"
    stt_provider: str = "deepgram"
    tts_provider: str = "cartesia"
    db_path: str = "insurenow.db"
    record_calls: bool = True
    staff_user: str | None = None        # staff login for admin, dashboard and the data APIs
    staff_password: str | None = None
    require_login: bool = False          # True on Railway: without a login the private pages fail closed


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    return Settings(
        livekit_url=_required(env, "LIVEKIT_URL"),
        livekit_api_key=_required(env, "LIVEKIT_API_KEY"),
        livekit_api_secret=_required(env, "LIVEKIT_API_SECRET"),
        llm_model=env.get("LLM_MODEL") or "claude-haiku-5-5",
        stt_provider=env.get("STT_PROVIDER") or "deepgram",
        tts_provider=env.get("TTS_PROVIDER") or "cartesia",
        db_path=env.get("DB_PATH") or "insurenow.db",
        record_calls=(env.get("RECORD_CALLS") or "1").strip().lower() not in {"0", "false", "no", "off"},
        staff_user=env.get("STAFF_USER") or None,
        staff_password=env.get("STAFF_PASSWORD") or None,
        require_login=bool(env.get("RAILWAY_ENVIRONMENT"))
        or (env.get("REQUIRE_STAFF_LOGIN") or "").strip().lower() in {"1", "true", "yes", "on"},
    )
