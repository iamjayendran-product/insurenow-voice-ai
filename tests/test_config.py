import dataclasses

import pytest

from insurenow.config import Settings, load_settings

CREDS = {
    "LIVEKIT_URL": "wss://example.livekit.cloud",
    "LIVEKIT_API_KEY": "key",
    "LIVEKIT_API_SECRET": "secret",
}


def test_load_settings_defaults():
    s = load_settings(CREDS)
    assert s.livekit_url == "wss://example.livekit.cloud"
    assert s.llm_model == "claude-haiku-5-5"
    assert s.stt_provider == "deepgram"
    assert s.tts_provider == "cartesia"
    assert s.db_path == "insurenow.db"


def test_overrides():
    s = load_settings({**CREDS, "LLM_MODEL": "m", "STT_PROVIDER": "a", "TTS_PROVIDER": "b", "DB_PATH": "x.db"})
    assert (s.llm_model, s.stt_provider, s.tts_provider, s.db_path) == ("m", "a", "b", "x.db")


@pytest.mark.parametrize("missing", list(CREDS))
def test_missing_livekit_credentials_raises(missing):
    env = {k: v for k, v in CREDS.items() if k != missing}
    with pytest.raises(ValueError, match=missing):
        load_settings(env)


def test_settings_frozen():
    s = load_settings(CREDS)
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.llm_model = "x"  # type: ignore[misc]
    assert isinstance(s, Settings)


def test_record_calls_defaults_on():
    assert load_settings(CREDS).record_calls is True


@pytest.mark.parametrize("raw", ["0", "false", "No", "OFF"])
def test_record_calls_can_be_disabled(raw):
    assert load_settings({**CREDS, "RECORD_CALLS": raw}).record_calls is False


def test_staff_login_defaults_off_locally():
    s = load_settings(CREDS)
    assert s.staff_user is None and s.staff_password is None and s.require_login is False


def test_staff_login_from_env_and_required_on_railway():
    s = load_settings({**CREDS, "STAFF_USER": "staff", "STAFF_PASSWORD": "pw", "RAILWAY_ENVIRONMENT": "production"})
    assert (s.staff_user, s.staff_password, s.require_login) == ("staff", "pw", True)
    assert load_settings({**CREDS, "REQUIRE_STAFF_LOGIN": "1"}).require_login is True
