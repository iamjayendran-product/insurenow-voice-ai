"""The PII log filter strips framework `lk.pii.*` extras before any handler formats them."""

import io
import logging

import pytest

from insurenow import logging_setup
from insurenow.logging_setup import PiiFilter, install_pii_log_filter

PII = "{'value': '9876543210'}"


@pytest.fixture
def installed():
    install_pii_log_filter()
    yield
    logging_setup._uninstall_for_tests()


def _formatter_dumping_extras():
    class Dump(logging.Formatter):  # like livekit's ColoredFormatter: prints every extra
        def format(self, record):
            return f"{record.getMessage()} {record.__dict__}"

    return Dump()


def _capture(logger_name, installed_before_handler=True):
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(_formatter_dumping_extras())
    lg = logging.getLogger(logger_name)
    lg.addHandler(handler)
    lg.setLevel(logging.DEBUG)
    return lg, handler, buf


@pytest.mark.parametrize("name", ["livekit.agents", "livekit.agents.voice", "insurenow.x"])
def test_pii_extra_never_reaches_output(installed, name):
    lg, handler, buf = _capture(name)
    try:
        lg.debug("executing tool", extra={"lk.pii.arguments": PII, "function": "record_field"})
    finally:
        lg.removeHandler(handler)
    out = buf.getvalue()
    assert "9876543210" not in out
    assert "lk.pii" not in out
    assert "record_field" in out  # non-PII extras survive


def test_child_logger_records_reach_root_handler_stripped(installed):
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(_formatter_dumping_extras())
    root = logging.getLogger()
    root.addHandler(handler)  # added AFTER install, as the livekit CLI does
    old = root.level
    root.setLevel(logging.DEBUG)
    try:
        logging.getLogger("livekit.agents.voice").debug(
            "user transcript", extra={"lk.pii.user_transcript": "my number is 9876543210"}
        )
    finally:
        root.removeHandler(handler)
        root.setLevel(old)
    assert "9876543210" not in buf.getvalue()


def test_record_created_by_child_logger_has_no_pii_attribute(installed):
    lg = logging.getLogger("livekit.agents.voice")
    rec = lg.makeRecord(lg.name, logging.DEBUG, __file__, 1, "m", None, None,
                        extra={"lk.pii.arguments": PII, "function": "f"})
    assert not any(k.startswith("lk.pii.") for k in vars(rec))
    assert rec.function == "f"


def test_filter_strips_records_rebuilt_without_makerecord(installed):
    # Records forwarded from a job process are unpickled in the main process,
    # bypassing makeRecord; the handler filter still strips them.
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(_formatter_dumping_extras())
    logging.getLogger().addHandler(handler)
    try:
        rec = logging.makeLogRecord({"name": "livekit.agents", "msg": "m", "levelno": 10,
                                     "levelname": "DEBUG", "lk.pii.arguments": PII})
        logging.getLogger("livekit.agents").callHandlers(rec)
    finally:
        logging.getLogger().removeHandler(handler)
    assert "9876543210" not in buf.getvalue()


def test_install_is_idempotent(installed):
    install_pii_log_filter()
    handler = logging.StreamHandler(io.StringIO())
    logging.getLogger().addHandler(handler)
    try:
        assert sum(isinstance(f, PiiFilter) for f in handler.filters) == 1
    finally:
        logging.getLogger().removeHandler(handler)
