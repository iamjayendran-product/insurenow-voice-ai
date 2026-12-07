from datetime import date, datetime, timezone

from insurenow.content import ContentRecorder
from insurenow.store import SqliteClaimStore

NOW = lambda: datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)  # noqa: E731


def _store():
    return SqliteClaimStore(":memory:", today=lambda: date(2026, 12, 7))


def test_disabled_recorder_writes_nothing():
    store = _store()
    rec = ContentRecorder(store, "call_a", enabled=False, clock=NOW)
    rec.message("user", "message", "hello")
    rec.field("caller_name", "Raj")
    rec.close()
    assert store.list_messages("call_a") == [] and store.list_field_values("call_a") == []


def test_recorder_writes_in_order_and_close_drains():
    store = _store()
    rec = ContentRecorder(store, "call_a", enabled=True, clock=NOW)
    for i in range(20):
        rec.message("user", "message", f"m{i}")
    rec.field("caller_name", "Raj")
    rec.close()
    assert [m["text"] for m in store.list_messages("call_a")] == [f"m{i}" for i in range(20)]
    assert store.list_field_values("call_a")[0]["value"] == "Raj"


def test_recorder_never_raises_on_store_error():
    class Broken:
        def add_message(self, *a, **k):
            raise RuntimeError("db gone")

        add_field_value = add_message

    rec = ContentRecorder(Broken(), "call_a", enabled=True, clock=NOW)
    rec.message("user", "message", "hello")
    rec.field("x", "y")
    rec.close()  # no exception


def test_recorder_ignores_calls_after_close():
    store = _store()
    rec = ContentRecorder(store, "call_a", enabled=True, clock=NOW)
    rec.close()
    rec.message("user", "message", "late")  # no exception, nothing written
    assert store.list_messages("call_a") == []
