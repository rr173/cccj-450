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

-- ======================================================================
-- 合印结算（shared-screen settlement）
-- ======================================================================

-- 回执号等本地递增序列。
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

-- 社团名册。柜台登记的社团才有资格作为付费社团。
CREATE TABLE IF NOT EXISTS clubs (
    code       TEXT PRIMARY KEY,
    name       TEXT,
    created_at TEXT NOT NULL
);

-- 合印场次：班组交班提交，open 为草稿，closed 后立即签出账单。
CREATE TABLE IF NOT EXISTS billing_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    status     TEXT NOT NULL DEFAULT 'open'
               CHECK (status IN ('open', 'closed')),
    note       TEXT,
    created_at TEXT NOT NULL,
    closed_at  TEXT,
    -- 当前归属与费率的来源版本；关账为 1，之后每笔更正 +1
    bill_version INTEGER NOT NULL DEFAULT 0
);

-- 场次内逐次实刷（提交顺序即 rowid 顺序）。
CREATE TABLE IF NOT EXISTS billing_entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES billing_sessions(id),
    position        INTEGER NOT NULL,
    scan_id         TEXT NOT NULL,
    club            TEXT NOT NULL,
    print_event_id  INTEGER NOT NULL REFERENCES print_events(id),
    version_id      INTEGER NOT NULL REFERENCES versions(id),
    screen_index    INTEGER NOT NULL,
    UNIQUE (session_id, position),
    UNIQUE (session_id, scan_id)
);
CREATE INDEX IF NOT EXISTS billing_entries_by_session ON billing_entries(session_id);

-- 班组为本场每种网版提交一次的费率（整数分，允许为零）。
CREATE TABLE IF NOT EXISTS billing_rates (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES billing_sessions(id),
    version_id    INTEGER NOT NULL REFERENCES versions(id),
    screen_index  INTEGER NOT NULL,
    setup_fee     INTEGER NOT NULL CHECK (setup_fee >= 0),
    unit_price    INTEGER NOT NULL CHECK (unit_price >= 0),
    UNIQUE (session_id, version_id, screen_index)
);
CREATE INDEX IF NOT EXISTS billing_rates_by_session ON billing_rates(session_id);

-- 扫描号当前付费社团。一个扫描号只能进一个场次：全局唯一。
CREATE TABLE IF NOT EXISTS billing_scan_owners (
    scan_id     TEXT PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES billing_sessions(id),
    club        TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS billing_scan_owners_by_session
    ON billing_scan_owners(session_id);

-- 归属更正：每笔记录改了哪些扫描、改前改后金额、受影响网版与逐社团变化。
CREATE TABLE IF NOT EXISTS billing_corrections (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id        INTEGER NOT NULL REFERENCES billing_sessions(id),
    request_id        TEXT NOT NULL UNIQUE,
    bill_version_from INTEGER NOT NULL,
    bill_version_to   INTEGER NOT NULL,
    changed_scans_json TEXT NOT NULL,
    deltas_json       TEXT NOT NULL,
    affected_screens_json TEXT NOT NULL,
    detail_json       TEXT NOT NULL,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS billing_corrections_by_session
    ON billing_corrections(session_id);

-- 关账时签出的原始账单，以及每次更正后重新签出的账单快照（全部永久保留）。
CREATE TABLE IF NOT EXISTS billing_bill_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   INTEGER NOT NULL REFERENCES billing_sessions(id),
    version      INTEGER NOT NULL,           -- 1 = 关账原始账单
    source       TEXT NOT NULL CHECK (source IN ('close', 'correction')),
    correction_id INTEGER REFERENCES billing_corrections(id),
    bill_json    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE (session_id, version)
);
CREATE INDEX IF NOT EXISTS billing_bill_snapshots_by_session
    ON billing_bill_snapshots(session_id, version);

-- 柜台已办理的收款与可退余额退款（回执永久保留，办理结果含被拒绝的退款）。
CREATE TABLE IF NOT EXISTS billing_payments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no    TEXT NOT NULL UNIQUE,
    club          TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('payment', 'refund')),
    amount        INTEGER NOT NULL CHECK (amount > 0),
    status        TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
    reject_code   TEXT,
    note          TEXT,
    request_id    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS billing_payments_by_club ON billing_payments(club);
CREATE INDEX IF NOT EXISTS billing_payments_by_kind ON billing_payments(club, kind);

-- 结算域所有写请求的幂等记录（同号重放原结果，换内容拒绝）。
CREATE TABLE IF NOT EXISTS billing_idempotency (
    request_id    TEXT PRIMARY KEY,
    operation     TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    status_code   INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- ======================================================================
-- 混放纸隔离与召回（mixed-bin isolation and recall）
-- ======================================================================

-- 一组混放记录：同规格纸，固定两个起初为空的料箱（箱号 1/2）。
CREATE TABLE IF NOT EXISTS mix_groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,
    spec       TEXT,
    created_at TEXT NOT NULL
);

-- 箱间流转事件，受理顺序即 seq 顺序：
--   intake   入料：lot_code 非空，to_bin 为入箱，quantity 为张数；
--   transfer 调拨：from_bin -> to_bin，quantity 为张数（批号不可见）；
--   withdraw 取纸：bin_no 出箱一张，quantity 固定 1，sheet_id 指向新印纸。
CREATE TABLE IF NOT EXISTS mix_moves (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   INTEGER NOT NULL REFERENCES mix_groups(id),
    seq        INTEGER NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('intake', 'transfer', 'withdraw')),
    lot_code   TEXT,
    from_bin   INTEGER CHECK (from_bin IN (1, 2)),
    to_bin     INTEGER CHECK (to_bin IN (1, 2)),
    bin_no     INTEGER CHECK (bin_no IN (1, 2)),
    quantity   INTEGER NOT NULL CHECK (quantity > 0),
    sheet_id   INTEGER REFERENCES sheets(id),
    created_at TEXT NOT NULL,
    UNIQUE (group_id, seq)
);
CREATE INDEX IF NOT EXISTS mix_moves_by_group ON mix_moves(group_id, seq);

-- 取纸登记的印纸与混放组、取纸事件的关联（一张纸至多来自一组的一次取纸）。
CREATE TABLE IF NOT EXISTS mix_sheet_links (
    sheet_id  INTEGER PRIMARY KEY REFERENCES sheets(id),
    group_id  INTEGER NOT NULL REFERENCES mix_groups(id),
    move_id   INTEGER NOT NULL REFERENCES mix_moves(id)
);
CREATE INDEX IF NOT EXISTS mix_links_by_group ON mix_sheet_links(group_id);

-- 纸背批码确认：一张纸至多一条，确认后在所有完整解释中强制按该批号解释。
CREATE TABLE IF NOT EXISTS mix_confirmations (
    sheet_id   INTEGER PRIMARY KEY REFERENCES sheets(id),
    lot_code   TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 供应批号冻结状态（质检员跨组冻结/解冻；允许先于入料登记冻结）。
CREATE TABLE IF NOT EXISTS mix_lots (
    code        TEXT PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'frozen')),
    frozen_at   TEXT,
    unfrozen_at TEXT,
    updated_at  TEXT NOT NULL
);

-- 冻结/解冻操作留痕，交付事实与质检动作都照实保留。
CREATE TABLE IF NOT EXISTS mix_lot_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_code   TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('freeze', 'unfreeze')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS mix_lot_events_by_lot ON mix_lot_events(lot_code, id);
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
