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
    endpointing_min_delay: float = 0.3   # s of silence before the agent decides the caller has finished (LiveKit's default is 0.5)
    vad_min_silence: float = 0.3         # s of silence before the voice detector ends a speech segment (0.55 is its default)
    deepgram_tts_model: str = "aura-2-apollo-en"   # the voice when TTS_PROVIDER=deepgram
    timezone: str = "Asia/Kolkata"       # what "today" means on a call (the caller's zone, not the server's)
    token_per_ip: int = 5                # /token requests allowed per IP per token_window_s (0 = off)
    token_global: int = 60               # /token requests allowed overall per token_window_s (0 = off)
    token_window_s: int = 600
    strict_policy_check: bool = False    # demo mode (default): accept policy details that are not on file
    max_call_seconds: int = 600          # the worker ends a call after this long (0 = no cap)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _float(env: Mapping[str, str], name: str, default: float, low: float, high: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    return min(high, max(low, value))


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None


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
        endpointing_min_delay=_float(env, "ENDPOINTING_MIN_DELAY", 0.3, 0.1, 2.0),
        vad_min_silence=_float(env, "VAD_MIN_SILENCE", 0.3, 0.1, 1.0),
        deepgram_tts_model=env.get("DEEPGRAM_TTS_MODEL") or "aura-2-apollo-en",
        timezone=env.get("TIMEZONE") or "Asia/Kolkata",
        token_per_ip=_int(env, "TOKEN_RATE_PER_IP", 5),
        token_global=_int(env, "TOKEN_RATE_GLOBAL", 60),
        token_window_s=_int(env, "TOKEN_RATE_WINDOW_S", 600) or 600,
        max_call_seconds=_int(env, "MAX_CALL_SECONDS", 600),
        strict_policy_check=(env.get("STRICT_POLICY_CHECK") or "").strip().lower() in {"1", "true", "yes", "on"},
        require_login=bool(env.get("RAILWAY_ENVIRONMENT"))
        or (env.get("REQUIRE_STAFF_LOGIN") or "").strip().lower() in {"1", "true", "yes", "on"},
    )
