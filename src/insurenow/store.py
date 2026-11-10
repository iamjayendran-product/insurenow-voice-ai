"""Claim store adapter (SQLite) and mock policy seed data. No logging: rows hold PII."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
from typing import Callable, Iterator, Protocol, Sequence

from insurenow.claim import CallbackRequest, ClaimDraft, Policy
from insurenow.telemetry import format_ts


class ClaimStore(Protocol):
    def get_policy(self, number: str) -> Policy | None: ...
    def save_claim(self, draft: ClaimDraft) -> str: ...
    def save_callback(self, req: CallbackRequest) -> str: ...
    def list_claims(self) -> list[dict]: ...
    def list_callbacks(self) -> list[dict]: ...


class SqliteClaimStore:
    """File DBs: one short-lived connection per operation (safe across threads and
    processes, WAL + busy timeout). ":memory:": one shared connection behind a lock
    (a per-call connection would be a fresh empty DB)."""

    def __init__(self, path: str, today: Callable[[], date] = date.today):
        self._today = today
        self._path = path
        self._lock = threading.RLock()
        self._shared: sqlite3.Connection | None = None
        if path == ":memory:":
            self._shared = self._connect()
        self._init_schema()

    def _connect(self, timeout_s: float = 10.0) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=timeout_s, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(timeout_s * 1000)}")
        return conn

    @contextmanager
    def _tx(self, write: bool = False, timeout_s: float = 10.0) -> Iterator[sqlite3.Connection]:
        """Yield a connection; writes run in BEGIN IMMEDIATE with rollback on error."""
        if self._shared is not None:
            with self._lock:
                yield from self._run(self._shared, write)
        else:
            conn = self._connect(timeout_s)
            try:
                yield from self._run(conn, write)
            finally:
                conn.close()

    @staticmethod
    def _run(conn: sqlite3.Connection, write: bool):
        if not write:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            if self._shared is not None:
                self._shared.close()
                self._shared = None

    def _init_schema(self) -> None:
        """Single place that creates tables; add new tables here."""
        with self._tx() as conn:
            if self._shared is None:
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policies (
                    policy_number TEXT PRIMARY KEY,
                    holder_name TEXT NOT NULL,
                    vehicle_registration TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS claims (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS callbacks (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    type TEXT NOT NULL,
                    step TEXT,
                    field TEXT,
                    data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_call ON events (call_id);
                CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events (type, ts);
                """
            )

    def _now(self) -> str:
        # Real wall-clock time on purpose: the injected clock only drives the
        # reference year; created_at is an audit timestamp.
        return datetime.now().isoformat(timespec="seconds")

    def add_policy(self, p: Policy) -> None:
        with self._tx(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO policies (policy_number, holder_name, vehicle_registration,"
                " start_date, end_date, status) VALUES (?,?,?,?,?,?)",
                (p.policy_number, p.holder_name, p.vehicle_registration,
                 p.start_date.isoformat(), p.end_date.isoformat(), p.status),
            )

    @staticmethod
    def _policy(r: sqlite3.Row) -> Policy:
        return Policy(r["policy_number"], r["holder_name"], r["vehicle_registration"],
                      date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"]), r["status"])

    def get_policy(self, number: str) -> Policy | None:
        with self._tx() as conn:
            r = conn.execute("SELECT * FROM policies WHERE policy_number = ?", (number,)).fetchone()
        return None if r is None else self._policy(r)

    def list_policies(self) -> list[Policy]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM policies ORDER BY policy_number").fetchall()
        return [self._policy(r) for r in rows]

    def save_claim(self, draft: ClaimDraft) -> str:
        year = self._today().year
        prefix = f"CLM-{year}-"
        with self._tx(write=True) as conn:
            n = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(reference, ?) AS INTEGER)), 0) FROM claims"
                " WHERE reference LIKE ?",
                (len(prefix) + 1, prefix + "%"),
            ).fetchone()[0] + 1
            ref = f"{prefix}{n:06d}"
            conn.execute(
                "INSERT INTO claims (reference, data, created_at) VALUES (?,?,?)",
                (ref, json.dumps(draft.to_dict()), self._now()),
            )
        return ref

    def save_callback(self, req: CallbackRequest) -> str:
        data = {"reason": req.reason, "preferred_window": req.preferred_window, "phone": req.phone,
                "language": req.language, "call_id": req.call_id, "claim_snapshot": req.claim_snapshot}
        with self._tx(write=True) as conn:
            n = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(id, 4) AS INTEGER)), 0) FROM callbacks"
            ).fetchone()[0] + 1
            cid = f"CB-{n:06d}"
            conn.execute(
                "INSERT INTO callbacks (id, data, created_at) VALUES (?,?,?)",
                (cid, json.dumps(data), self._now()),
            )
        return cid

    def list_claims(self) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute("SELECT reference, data, created_at FROM claims ORDER BY seq").fetchall()
        return [{"reference": r["reference"], **json.loads(r["data"]), "created_at": r["created_at"]} for r in rows]

    def list_callbacks(self) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute("SELECT id, data, created_at FROM callbacks ORDER BY seq").fetchall()
        return [{"id": r["id"], **json.loads(r["data"]), "created_at": r["created_at"]} for r in rows]

    # ---- telemetry events (masked by the sink; not part of ClaimStore) ---------

    def add_event(self, event: dict, busy_timeout_s: float = 10.0) -> None:
        """Insert one event dict (Event.to_dict() shape; ts is a UTC ISO string).
        SqliteEventSink calls it from its writer thread with a short busy timeout."""
        with self._tx(write=True, timeout_s=busy_timeout_s) as conn:
            conn.execute(
                "INSERT INTO events (call_id, ts, type, step, field, data) VALUES (?,?,?,?,?,?)",
                (event["call_id"], event["ts"], event["type"], event.get("step"),
                 event.get("field"), json.dumps(event.get("data") or {})),
            )

    def list_events(
        self,
        since: datetime | None = None,
        call_id: str | None = None,
        types: Sequence[str] | None = None,
    ) -> list[dict]:
        """Events in insertion order; `since` is inclusive (ts >= since)."""
        where, args = [], []
        if since is not None:
            if since.tzinfo is None:
                raise ValueError("since must be timezone-aware")
            where.append("ts >= ?")
            args.append(format_ts(since))  # same fixed-width form the sink writes
        if call_id is not None:
            where.append("call_id = ?")
            args.append(call_id)
        if types is not None:
            types = list(types)
            if not types:
                return []
            where.append(f"type IN ({','.join('?' * len(types))})")
            args.extend(types)
        sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id"
        with self._tx() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [{"id": r["id"], "call_id": r["call_id"], "ts": r["ts"], "type": r["type"],
                 "step": r["step"], "field": r["field"], "data": json.loads(r["data"])} for r in rows]


# Mock policyholders. Labels map via _SEED_LABELS.
# "mismatch": a normal active policy; tests supply a registration other than
# its own (e.g. MH01ZZ9999) to trigger the vehicle-mismatch reason.
SEED_POLICIES: tuple[Policy, ...] = (
    Policy("IN-AUTO-1001", "Rajesh Kumar", "MH12AB1234", date(2026, 1, 1), date(2026, 12, 31), "active"),
    Policy("IN-AUTO-1002", "Priya Nair", "KA03MN4567", date(2025, 1, 1), date(2025, 12, 31), "expired"),
    Policy("IN-AUTO-1003", "Amit Sharma", "DL8CAF2468", date(2026, 1, 1), date(2026, 12, 31), "active"),
    Policy("IN-AUTO-1004", "Sunita Reddy", "TS09EK1357", date(2026, 1, 1), date(2026, 12, 31), "active"),
    Policy("IN-AUTO-1005", "Vikram Singh", "GJ01RT8642", date(2026, 6, 1), date(2027, 5, 31), "active"),
)

_SEED_LABELS = {
    "valid": "IN-AUTO-1001",
    "expired": "IN-AUTO-1002",
    "mismatch": "IN-AUTO-1003",
    "theft": "IN-AUTO-1004",
    "out_of_period": "IN-AUTO-1005",
}


def get_seed_policy(label: str) -> Policy:
    number = _SEED_LABELS[label]
    return next(p for p in SEED_POLICIES if p.policy_number == number)


def seed_policies(store: SqliteClaimStore) -> None:
    for p in SEED_POLICIES:
        store.add_policy(p)
