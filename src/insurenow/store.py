"""Claim store adapter (SQLite) and mock policy seed data. No logging: rows hold PII."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
from typing import Callable, Iterator, Protocol, Sequence

from insurenow.claim import CallbackRequest, ClaimDraft, Policy
from insurenow.telemetry import format_ts


class ClaimStore(Protocol):
    def get_policy(self, number: str) -> Policy | None: ...
    def find_policy_by_phone(self, phone: str) -> Policy | None: ...
    def find_policy_by_registration(self, registration: str) -> Policy | None: ...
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
                    status TEXT NOT NULL,
                    phone TEXT NOT NULL DEFAULT ''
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
                CREATE TABLE IF NOT EXISTS call_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    role TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_call_messages_call ON call_messages (call_id);
                CREATE TABLE IF NOT EXISTS call_fields (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    field TEXT NOT NULL,
                    value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_call_fields_call ON call_fields (call_id);
                CREATE TABLE IF NOT EXISTS eval_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    git_sha TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    model TEXT NOT NULL,
                    judge TEXT NOT NULL,
                    scenario_count INTEGER NOT NULL,
                    passed_count INTEGER NOT NULL,
                    field_accuracy REAL NOT NULL,
                    hard_gates_json TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    partial INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'live',
                    verdict TEXT NOT NULL DEFAULT 'failed'
                );
                CREATE TABLE IF NOT EXISTS eval_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL REFERENCES eval_runs (id),
                    scenario_id TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    scores_json TEXT NOT NULL,
                    failures_json TEXT NOT NULL,
                    outcome_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_eval_results_run ON eval_results (run_id);
                """
            )
            self._add_missing_columns(conn, "policies", (("phone", "TEXT NOT NULL DEFAULT ''"),))
            added = self._add_missing_columns(conn, "eval_runs", self._EVAL_RUN_ADDED_COLUMNS)
            if "verdict" in added:
                # Older rows stored the gate result as `passed`, so recompute a release
                # verdict conservatively. A replayed row is 'stale' (never a release).
                # Rows created before the `partial` column existed got partial = 0 by
                # default and cannot be proven full: as decided, only passed = 1 AND
                # source = 'live' AND partial = 0 maps to 'release'; everything else,
                # including known partial rows, maps to 'failed'.
                conn.execute(
                    "UPDATE eval_runs SET verdict = CASE WHEN source = 'replay' THEN 'stale'"
                    " WHEN passed = 1 AND source = 'live' AND partial = 0 THEN 'release' ELSE 'failed' END")
                conn.execute("UPDATE eval_runs SET passed = 0 WHERE verdict != 'release'")

    # Columns added to eval_runs after it first shipped (DBs created before keep working).
    _EVAL_RUN_ADDED_COLUMNS = (
        ("partial", "INTEGER NOT NULL DEFAULT 0"),
        ("source", "TEXT NOT NULL DEFAULT 'live'"),
        ("verdict", "TEXT NOT NULL DEFAULT 'failed'"),
    )
    EVAL_VERDICTS = ("release", "failed", "partial", "stale")

    @staticmethod
    def _add_missing_columns(conn: sqlite3.Connection, table: str,
                             columns: Sequence[tuple[str, str]]) -> list[str]:
        """ALTER TABLE ... ADD COLUMN for each missing column; returns the names added."""
        present = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        added = []
        for name, decl in columns:
            if name in present:
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                added.append(name)
            except sqlite3.OperationalError as e:  # another process added it first
                if "duplicate column" not in str(e).lower():
                    raise
        return added

    def _now(self) -> str:
        # Real wall-clock time on purpose: the injected clock only drives the
        # reference year; created_at is an audit timestamp.
        return datetime.now().isoformat(timespec="seconds")

    def add_policy(self, p: Policy) -> None:
        with self._tx(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO policies (policy_number, holder_name, vehicle_registration,"
                " start_date, end_date, status, phone) VALUES (?,?,?,?,?,?,?)",
                (p.policy_number, p.holder_name, p.vehicle_registration,
                 p.start_date.isoformat(), p.end_date.isoformat(), p.status, p.phone),
            )

    @staticmethod
    def _policy(r: sqlite3.Row) -> Policy:
        return Policy(r["policy_number"], r["holder_name"], r["vehicle_registration"],
                      date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"]), r["status"],
                      r["phone"] or "")

    def get_policy(self, number: str) -> Policy | None:
        with self._tx() as conn:
            r = conn.execute("SELECT * FROM policies WHERE policy_number = ?", (number,)).fetchone()
        return None if r is None else self._policy(r)

    def find_policy_by_phone(self, phone: str) -> Policy | None:
        digits = re.sub(r"\D", "", phone or "")[-10:]
        if len(digits) != 10:
            return None
        with self._tx() as conn:
            r = conn.execute("SELECT * FROM policies WHERE phone = ? ORDER BY policy_number LIMIT 1",
                             (digits,)).fetchone()
        return None if r is None else self._policy(r)

    def find_policy_by_registration(self, registration: str) -> Policy | None:
        plate = re.sub(r"[\s-]", "", registration or "").upper()
        if not plate:
            return None
        with self._tx() as conn:
            r = conn.execute(
                "SELECT * FROM policies WHERE REPLACE(REPLACE(UPPER(vehicle_registration), ' ', ''), '-', '') = ?"
                " ORDER BY policy_number LIMIT 1", (plate,)).fetchone()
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

    # ---- call content (transcripts, tool calls, claim values; kept apart from events) ----

    def add_message(self, call_id: str, ts: str, role: str, kind: str, text: str,
                    data: dict | None = None, busy_timeout_s: float = 10.0) -> None:
        with self._tx(write=True, timeout_s=busy_timeout_s) as conn:
            conn.execute("INSERT INTO call_messages (call_id, ts, role, kind, text, data) VALUES (?,?,?,?,?,?)",
                         (call_id, ts, role, kind, text, json.dumps(data or {})))

    def add_field_value(self, call_id: str, ts: str, field: str, value: str,
                        busy_timeout_s: float = 10.0) -> None:
        with self._tx(write=True, timeout_s=busy_timeout_s) as conn:
            conn.execute("INSERT INTO call_fields (call_id, ts, field, value) VALUES (?,?,?,?)",
                         (call_id, ts, field, value))

    def list_messages(self, call_id: str) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM call_messages WHERE call_id = ? ORDER BY id", (call_id,)).fetchall()
        return [{"id": r["id"], "call_id": r["call_id"], "ts": r["ts"], "role": r["role"], "kind": r["kind"],
                 "text": r["text"], "data": json.loads(r["data"])} for r in rows]

    def list_field_values(self, call_id: str) -> list[dict]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM call_fields WHERE call_id = ? ORDER BY id", (call_id,)).fetchall()
        return [{"call_id": r["call_id"], "ts": r["ts"], "field": r["field"], "value": r["value"]} for r in rows]

    # ---- eval runs (evals/; not part of ClaimStore) --------------------------------
    # The caller passes PII-free data (evals.runner outcomes are redacted and masked).

    _RUN_COLS = ("started_at", "finished_at", "git_sha", "prompt_hash", "model", "judge",
                 "scenario_count", "passed_count", "field_accuracy")

    def add_eval_run(self, run: dict) -> int:
        """Insert a run and its per-scenario results in one transaction; returns the run id.

        run: the _RUN_COLS keys, hard_gates (dict), verdict ('release' | 'failed' |
        'partial' | 'stale'; defaults to 'release' if passed else 'failed'), partial
        (bool, default False), source ('live' | 'replay', default 'live') and results:
        a list of {scenario_id, passed, scores (dict), failures (list), outcome (dict)}.
        The stored `passed` is the RELEASE verdict: 1 only when verdict is 'release'.
        """
        source = run.get("source") or "live"
        if source not in ("live", "replay"):
            raise ValueError("source must be 'live' or 'replay'")
        verdict = run.get("verdict") or ("release" if run.get("passed") else "failed")
        if verdict not in self.EVAL_VERDICTS:
            raise ValueError(f"verdict must be one of {', '.join(self.EVAL_VERDICTS)}")
        with self._tx(write=True) as conn:
            cur = conn.execute(
                f"INSERT INTO eval_runs ({', '.join(self._RUN_COLS)}, hard_gates_json, passed, partial, source,"
                f" verdict) VALUES ({','.join('?' * (len(self._RUN_COLS) + 5))})",
                (*(run[c] for c in self._RUN_COLS), json.dumps(run.get("hard_gates") or {}),
                 int(verdict == "release"), int(bool(run.get("partial"))), source, verdict),
            )
            run_id = int(cur.lastrowid)
            conn.executemany(
                "INSERT INTO eval_results (run_id, scenario_id, passed, scores_json, failures_json,"
                " outcome_json) VALUES (?,?,?,?,?,?)",
                [(run_id, r["scenario_id"], int(bool(r["passed"])), json.dumps(r.get("scores") or {}),
                  json.dumps(r.get("failures") or []), json.dumps(r.get("outcome") or {}))
                 for r in run.get("results") or []],
            )
        return run_id

    @classmethod
    def _eval_run(cls, r: sqlite3.Row) -> dict:
        d = {"id": r["id"], **{c: r[c] for c in cls._RUN_COLS}}
        d["hard_gates"] = json.loads(r["hard_gates_json"])
        d["passed"] = bool(r["passed"])
        d["partial"] = bool(r["partial"])
        d["source"] = r["source"]
        d["verdict"] = r["verdict"]
        return d

    def list_eval_runs(self, limit: int = 50, baseline_only: bool = False) -> list[dict]:
        """Run summaries, newest first (no per-scenario results).

        baseline_only: only live, full runs (the ones a new run is compared with).
        """
        where = " WHERE partial = 0 AND source = 'live'" if baseline_only else ""
        with self._tx() as conn:
            rows = conn.execute(f"SELECT * FROM eval_runs{where} ORDER BY id DESC LIMIT ?",
                                (int(limit),)).fetchall()
        return [self._eval_run(r) for r in rows]

    def get_eval_run(self, run_id: int) -> dict | None:
        """One run with its results (scores, failures and outcome decoded), or None."""
        with self._tx() as conn:
            r = conn.execute("SELECT * FROM eval_runs WHERE id = ?", (int(run_id),)).fetchone()
            if r is None:
                return None
            rows = conn.execute("SELECT * FROM eval_results WHERE run_id = ? ORDER BY id", (int(run_id),)).fetchall()
        run = self._eval_run(r)
        run["results"] = [{"scenario_id": x["scenario_id"], "passed": bool(x["passed"]),
                           "scores": json.loads(x["scores_json"]), "failures": json.loads(x["failures_json"]),
                           "outcome": json.loads(x["outcome_json"])} for x in rows]
        return run


# Demo policyholders: every one is active until 2099, and any one of the policy number, the
# registration or the mobile number finds it.
DEMO_POLICIES: tuple[Policy, ...] = (
    Policy("IN-AUTO-1001", "Rajesh Kumar", "MH12AB1234", date(2020, 1, 1), date(2099, 12, 31), "active", "9876501001"),
    Policy("IN-AUTO-1002", "Priya Nair", "KA03MN4567", date(2020, 1, 1), date(2099, 12, 31), "active", "9876501002"),
    Policy("IN-AUTO-1003", "Amit Sharma", "DL8CAF2468", date(2020, 1, 1), date(2099, 12, 31), "active", "9876501003"),
    Policy("IN-AUTO-1004", "Sunita Reddy", "TS09EK1357", date(2020, 1, 1), date(2099, 12, 31), "active", "9876501004"),
    Policy("IN-AUTO-1005", "Vikram Singh", "GJ01RT8642", date(2020, 1, 1), date(2099, 12, 31), "active", "9876501005"),
)

# Policies that exercise the refusal rules (expired, loss before the start date). The live app
# never seeds them; tests and evals do.
RESTRICTED_POLICIES: tuple[Policy, ...] = (
    Policy("IN-AUTO-9002", "Priya Nair", "KA03MN4568", date(2025, 1, 1), date(2025, 12, 31), "expired", "9876509002"),
    Policy("IN-AUTO-9005", "Vikram Singh", "GJ01RT8643", date(2026, 6, 1), date(2027, 5, 31), "active", "9876509005"),
)

SEED_POLICIES: tuple[Policy, ...] = DEMO_POLICIES + RESTRICTED_POLICIES

# Labels map via _SEED_LABELS.
# "mismatch": a normal active policy; tests supply a registration other than
# its own (e.g. MH01ZZ9999) to trigger the vehicle-mismatch reason.
_SEED_LABELS = {
    "valid": "IN-AUTO-1001",
    "expired": "IN-AUTO-9002",
    "mismatch": "IN-AUTO-1003",
    "theft": "IN-AUTO-1004",
    "out_of_period": "IN-AUTO-9005",
}


def get_seed_policy(label: str) -> Policy:
    number = _SEED_LABELS[label]
    return next(p for p in SEED_POLICIES if p.policy_number == number)


def seed_policies(store: SqliteClaimStore, *, demo_only: bool = False) -> None:
    for p in (DEMO_POLICIES if demo_only else SEED_POLICIES):
        store.add_policy(p)
