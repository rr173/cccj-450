"""SQLite schema, connection and transaction helpers for one cabinet node.

Each cabinet (甲柜 A / 乙柜 B) owns its own database file and service, so the
two cabinets can be stopped independently.  All mutating operations run in a
single ``BEGIN IMMEDIATE`` transaction guarded in the HTTP layer by a process
lock; the schema itself also relies on SQLite's writer lock.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

-- Local view of every rack this cabinet has ever held or tracked.
CREATE TABLE IF NOT EXISTS racks (
    code              TEXT PRIMARY KEY,
    home_cabinet      TEXT NOT NULL,           -- 唯一起始归属 (A/B), 永不改变
    location_cabinet  TEXT NOT NULL,           -- 当前物理所在柜
    status            TEXT NOT NULL
                      CHECK (status IN ('available','on_loan',
                                        'receive_pending','transferred_out')),
    inspection        TEXT CHECK (inspection IN ('passed','pending')),
    current_loan_no   TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- Loans are created at the lending (original) cabinet and live there
-- authoritatively.  A re-lend at the receiving cabinet creates a new row in
-- that cabinet's own database; the old loan row stays queryable forever.
CREATE TABLE IF NOT EXISTS loans (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no           TEXT NOT NULL UNIQUE,
    rack_code         TEXT NOT NULL,
    borrower          TEXT NOT NULL,
    lender_cabinet    TEXT NOT NULL,
    return_cabinet    TEXT NOT NULL,           -- 有效归还柜; 改回办妥后改回借出柜
    status            TEXT NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active','closed_local','closed_cross')),
    request_id        TEXT NOT NULL UNIQUE,
    agreement_no      TEXT,
    credential_id     TEXT,
    credential_token  TEXT,
    note              TEXT,
    created_at        TEXT NOT NULL,
    borrowed_at       TEXT NOT NULL,
    closed_at         TEXT,
    close_detail_json TEXT
);
CREATE INDEX IF NOT EXISTS loans_by_rack ON loans(rack_code);
CREATE INDEX IF NOT EXISTS loans_by_status ON loans(status);

-- Cross-cabinet return agreements.  At the lender this is the origin record;
-- at the receiver the same row is the incoming mirror (pushed while online, or
-- materialised from a carried credential / cancellation message).
CREATE TABLE IF NOT EXISTS agreements (
    agreement_no      TEXT PRIMARY KEY,
    loan_no           TEXT NOT NULL,
    rack_code         TEXT NOT NULL,
    lender_cabinet    TEXT NOT NULL,
    receiver_cabinet  TEXT NOT NULL,
    credential_id     TEXT NOT NULL UNIQUE,
    status            TEXT NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active','change_pending','cancelled',
                                        'received','settled')),
    request_id        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    cancelled_at      TEXT,
    received_at       TEXT,
    settled_at        TEXT,
    inspection        TEXT CHECK (inspection IN ('passed','pending')),
    receipt_no        TEXT,
    return_cabinet    TEXT,
    detail_json       TEXT
);
CREATE INDEX IF NOT EXISTS agreements_by_loan ON agreements(loan_no);
CREATE INDEX IF NOT EXISTS agreements_by_rack ON agreements(rack_code);

-- Applications to cancel a cross arrangement and return to the original cab.
CREATE TABLE IF NOT EXISTS changebacks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    change_no     TEXT NOT NULL UNIQUE,
    agreement_no  TEXT NOT NULL,
    loan_no       TEXT NOT NULL,
    rack_code     TEXT NOT NULL,
    request_id    TEXT NOT NULL UNIQUE,
    reason        TEXT,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','completed','failed')),
    detail_json   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    resolved_at   TEXT
);
CREATE INDEX IF NOT EXISTS changebacks_by_agreement ON changebacks(agreement_no);

-- 收架验收记录 (local returns and cross-cabinet receipts share the table).
CREATE TABLE IF NOT EXISTS receipts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no     TEXT NOT NULL UNIQUE,
    request_id     TEXT NOT NULL UNIQUE,
    cabinet        TEXT NOT NULL,
    rack_code      TEXT NOT NULL,
    loan_no        TEXT,
    agreement_no   TEXT,
    credential_id  TEXT,
    inspection     TEXT NOT NULL CHECK (inspection IN ('passed','pending')),
    inspector      TEXT,
    note           TEXT,
    duplicate_of   TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS receipts_by_rack ON receipts(rack_code);
CREATE INDEX IF NOT EXISTS receipts_by_agreement ON receipts(agreement_no);

-- 复检记录.
CREATE TABLE IF NOT EXISTS inspections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT NOT NULL UNIQUE,
    rack_code   TEXT NOT NULL,
    result      TEXT NOT NULL CHECK (result IN ('passed','pending')),
    inspector   TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inspections_by_rack ON inspections(rack_code);

-- Idempotency for every clerk-facing write request (keyed per cabinet DB).
CREATE TABLE IF NOT EXISTS idempotency (
    request_id    TEXT PRIMARY KEY,
    operation     TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    status_code   INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Dedup for cabinet-to-cabinet internal calls keyed by message_id.
CREATE TABLE IF NOT EXISTS internal_inbox (
    message_id    TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    status_code   INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Persistent outbox: cross-cabinet messages survive restarts and peer downtime.
CREATE TABLE IF NOT EXISTS outbox (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id    TEXT NOT NULL UNIQUE,
    kind          TEXT NOT NULL,
    target_cabinet TEXT NOT NULL,
    path          TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued','sent','failed')),
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_queue ON outbox(status, id);

-- Append-only audit trail.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    cabinet     TEXT NOT NULL,
    rack_code   TEXT,
    ref         TEXT,
    detail_json TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_rack ON events(rack_code, id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path, timeout=15.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """Single serialised write transaction (BEGIN IMMEDIATE)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def next_sequence(conn: sqlite3.Connection, name: str) -> int:
    """Atomically advance a per-cabinet numbered sequence inside a tx."""
    conn.execute(
        "INSERT INTO counters(name, value) VALUES (?, 1) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1",
        (name,),
    )
    row = conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()
    return int(row["value"])
