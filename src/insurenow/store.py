"""Claim store adapter (SQLite) and mock policy seed data. No logging: rows hold PII."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Callable, Protocol

from insurenow.claim import CallbackRequest, ClaimDraft, Policy


class ClaimStore(Protocol):
    def get_policy(self, number: str) -> Policy | None: ...
    def save_claim(self, draft: ClaimDraft) -> str: ...
    def save_callback(self, req: CallbackRequest) -> str: ...
    def list_claims(self) -> list[dict]: ...
    def list_callbacks(self) -> list[dict]: ...


class SqliteClaimStore:
    def __init__(self, path: str, today: Callable[[], date] = date.today):
        self._today = today
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        """Single place that creates tables; add new tables here."""
        self._conn.executescript(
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
            """
        )
        self._conn.commit()

    def _now(self) -> str:
        return datetime.now().isoformat(timespec="seconds")

    def add_policy(self, p: Policy) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO policies VALUES (?,?,?,?,?,?)",
            (p.policy_number, p.holder_name, p.vehicle_registration,
             p.start_date.isoformat(), p.end_date.isoformat(), p.status),
        )
        self._conn.commit()

    def get_policy(self, number: str) -> Policy | None:
        r = self._conn.execute("SELECT * FROM policies WHERE policy_number = ?", (number,)).fetchone()
        if r is None:
            return None
        return Policy(r["policy_number"], r["holder_name"], r["vehicle_registration"],
                      date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"]), r["status"])

    def save_claim(self, draft: ClaimDraft) -> str:
        cur = self._conn.execute(
            "INSERT INTO claims (reference, data, created_at) VALUES (?,?,?)",
            ("pending", json.dumps(draft.to_dict()), self._now()),
        )
        ref = f"CLM-{self._today().year}-{cur.lastrowid:06d}"
        self._conn.execute("UPDATE claims SET reference = ? WHERE seq = ?", (ref, cur.lastrowid))
        self._conn.commit()
        return ref

    def save_callback(self, req: CallbackRequest) -> str:
        data = {"reason": req.reason, "preferred_window": req.preferred_window, "phone": req.phone,
                "language": req.language, "call_id": req.call_id, "claim_snapshot": req.claim_snapshot}
        cur = self._conn.execute(
            "INSERT INTO callbacks (id, data, created_at) VALUES (?,?,?)",
            ("pending", json.dumps(data), self._now()),
        )
        cid = f"CB-{cur.lastrowid:06d}"
        self._conn.execute("UPDATE callbacks SET id = ? WHERE seq = ?", (cid, cur.lastrowid))
        self._conn.commit()
        return cid

    def list_claims(self) -> list[dict]:
        rows = self._conn.execute("SELECT reference, data, created_at FROM claims ORDER BY seq").fetchall()
        return [{"reference": r["reference"], **json.loads(r["data"]), "created_at": r["created_at"]} for r in rows]

    def list_callbacks(self) -> list[dict]:
        rows = self._conn.execute("SELECT id, data, created_at FROM callbacks ORDER BY seq").fetchall()
        return [{"id": r["id"], **json.loads(r["data"]), "created_at": r["created_at"]} for r in rows]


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
