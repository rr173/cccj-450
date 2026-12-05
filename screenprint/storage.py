"""SQLite schema, connection handling and transaction helpers."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS works (
    code        TEXT PRIMARY KEY,
    title       TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS versions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    work_code    TEXT NOT NULL REFERENCES works(code),
    seq          INTEGER NOT NULL,
    cells        INTEGER NOT NULL CHECK (cells > 0),
    label        TEXT,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'retracted')),
    created_at   TEXT NOT NULL,
    approved_at  TEXT,
    retracted_at TEXT,
    UNIQUE (work_code, seq)
);

CREATE TABLE IF NOT EXISTS version_screens (
    version_id INTEGER NOT NULL REFERENCES versions(id),
    idx        INTEGER NOT NULL,
    color      INTEGER NOT NULL,
    cells_json TEXT NOT NULL,
    PRIMARY KEY (version_id, idx)
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id  INTEGER NOT NULL REFERENCES versions(id),
    work_code   TEXT NOT NULL REFERENCES works(code),
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'stopped', 'retracted', 'completed')),
    created_at  TEXT NOT NULL,
    closed_at   TEXT
);

CREATE TABLE IF NOT EXISTS sheets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL UNIQUE,
    work_code     TEXT NOT NULL REFERENCES works(code),
    cells         INTEGER NOT NULL CHECK (cells > 0),
    active_job_id INTEGER REFERENCES jobs(id),
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_sheets (
    job_id      INTEGER NOT NULL REFERENCES jobs(id),
    sheet_id    INTEGER NOT NULL REFERENCES sheets(id),
    plan_json   TEXT NOT NULL,
    cursor      INTEGER NOT NULL DEFAULT 0,
    delivered   INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0, 1)),
    released    INTEGER NOT NULL DEFAULT 0 CHECK (released IN (0, 1)),
    delivered_at TEXT,
    PRIMARY KEY (job_id, sheet_id)
);

CREATE TABLE IF NOT EXISTS print_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id     INTEGER NOT NULL REFERENCES sheets(id),
    job_id       INTEGER NOT NULL REFERENCES jobs(id),
    seq          INTEGER NOT NULL,
    screen_index INTEGER NOT NULL,
    color        INTEGER NOT NULL,
    cells_json   TEXT NOT NULL,
    scan_id      TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    UNIQUE (job_id, sheet_id, seq)
);

CREATE TABLE IF NOT EXISTS sheet_layers (
    sheet_id  INTEGER NOT NULL REFERENCES sheets(id),
    cell      INTEGER NOT NULL,
    layer_seq INTEGER NOT NULL,
    color     INTEGER NOT NULL,
    event_id  INTEGER NOT NULL REFERENCES print_events(id),
    PRIMARY KEY (sheet_id, cell, layer_seq),
    UNIQUE (event_id, cell)
);

CREATE INDEX IF NOT EXISTS sheets_by_work ON sheets(work_code);
CREATE INDEX IF NOT EXISTS versions_by_work ON versions(work_code, seq);
CREATE INDEX IF NOT EXISTS job_sheets_by_sheet ON job_sheets(sheet_id);
CREATE INDEX IF NOT EXISTS print_events_by_sheet ON print_events(sheet_id, seq);
CREATE INDEX IF NOT EXISTS sheet_layers_by_sheet ON sheet_layers(sheet_id, cell, layer_seq);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: str) -> sqlite3.Connection:
    # One connection is shared by all request threads under App.lock.  The
    # lock serialises access, so the connection is allowed to cross threads.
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
    """A single serialised write transaction.

    BEGIN IMMEDIATE takes SQLite's writer lock up front.  Every mutating API
    operation runs inside exactly one of these blocks, so requests are applied
    in complete arrival order: a retraction, print report or claim never
    interleaves with another request halfway through.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
