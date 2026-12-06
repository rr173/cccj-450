"""Business operations.  Each public function is one atomic write.

The service layer is deliberately transport-agnostic so it can be exercised
directly by tests and wrapped by the tiny HTTP server.
"""

from __future__ import annotations

import json
import sqlite3

from . import domain
from . import isolation
from .domain import DomainError, MAX_BATCH_SHEETS
from .storage import now_iso, write_tx


def _row(row, what="记录"):
    if row is None:
        raise DomainError(404, "not_found", f"{what}不存在")
    return row


def _screens_for(conn, version_id: int):
    rows = conn.execute(
        "SELECT idx, color, cells_json FROM version_screens "
        "WHERE version_id = ? ORDER BY idx",
        (version_id,),
    ).fetchall()
    return [
        {"color": r["color"], "cells": json.loads(r["cells_json"])} for r in rows
    ]


def _version_json(conn, version_row):
    screens = _screens_for(conn, version_row["id"])
    return {
        "id": version_row["id"],
        "work": version_row["work_code"],
        "seq": version_row["seq"],
        "label": version_row["label"],
        "cells": version_row["cells"],
        "status": version_row["status"],
        "screen_count": len(screens),
        "screens": [
            {"index": i, "color": s["color"], "cells": s["cells"]}
            for i, s in enumerate(screens)
        ],
        "created_at": version_row["created_at"],
        "approved_at": version_row["approved_at"],
        "retracted_at": version_row["retracted_at"],
    }


def _sheet_json(conn, sheet_row):
    layers = conn.execute(
        "SELECT cell, color FROM sheet_layers WHERE sheet_id = ? "
        "ORDER BY cell, layer_seq",
        (sheet_row["id"],),
    ).fetchall()
    stacks = [[] for _ in range(sheet_row["cells"])]
    for layer in layers:
        stacks[layer["cell"]].append(layer["color"])
    current = None
    active_job = sheet_row["active_job_id"]
    if active_job is not None:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (active_job,)).fetchone()
        if job is not None and job["status"] == "open":
            js = conn.execute(
                "SELECT * FROM job_sheets WHERE job_id = ? AND sheet_id = ?",
                (active_job, sheet_row["id"]),
            ).fetchone()
            if js is not None and not js["released"] and not js["delivered"]:
                plan = json.loads(js["plan_json"])
                current = {
                    "job_id": active_job,
                    "version_id": job["version_id"],
                    "version_seq": _job_version_seq(conn, job),
                    "plan": plan,
                    "position": js["cursor"],
                    "printed": js["cursor"],
                    "total": len(plan),
                    "next_screen": plan[js["cursor"]] if js["cursor"] < len(plan) else None,
                }
    events = conn.execute(
        "SELECT id, job_id, seq, screen_index, color, cells_json, scan_id, created_at "
        "FROM print_events WHERE sheet_id = ? ORDER BY seq",
        (sheet_row["id"],),
    ).fetchall()
    deliveries = conn.execute(
        "SELECT js.job_id, js.delivered_at, j.version_id, v.seq AS version_seq "
        "FROM job_sheets js JOIN jobs j ON j.id = js.job_id "
        "JOIN versions v ON v.id = j.version_id "
        "WHERE js.sheet_id = ? AND js.delivered = 1 ORDER BY js.job_id",
        (sheet_row["id"],),
    ).fetchall()
    return {
        "id": sheet_row["id"],
        "code": sheet_row["code"],
        "work": sheet_row["work_code"],
        "cells": sheet_row["cells"],
        "stacks": stacks,
        "current_job": current,
        "history": [
            {
                "event_id": e["id"],
                "job_id": e["job_id"],
                "seq": e["seq"],
                "screen_index": e["screen_index"],
                "color": e["color"],
                "cells": json.loads(e["cells_json"]),
                "scan_id": e["scan_id"],
                "at": e["created_at"],
            }
            for e in events
        ],
        "deliveries": [
            {
                "job_id": d["job_id"],
                "version_id": d["version_id"],
                "version_seq": d["version_seq"],
                "delivered_at": d["delivered_at"],
            }
            for d in deliveries
        ],
        "created_at": sheet_row["created_at"],
    }


def _job_version_seq(conn, job):
    row = conn.execute("SELECT seq FROM versions WHERE id = ?", (job["version_id"],)).fetchone()
    return row["seq"] if row else None


# ---------------------------------------------------------------- works/versions
def create_work(conn, code, payload):
    code_text = domain.require_text(code, "work", max_len=40)
    if not domain.WORKS_CODE_RE.match(code_text):
        raise DomainError(
            400, "invalid_request",
            "作品编号只能包含字母、数字、下划线或连字符",
        )
    body = domain.require_object(payload, "body")
    title = body.get("title")
    if title is not None:
        title = domain.require_text(title, "title", max_len=200)
    with write_tx(conn):
        if conn.execute("SELECT 1 FROM works WHERE code = ?", (code_text,)).fetchone():
            raise DomainError(409, "work_exists", f"作品 {code_text} 已存在")
        conn.execute(
            "INSERT INTO works(code, title, created_at) VALUES (?, ?, ?)",
            (code_text, title, now_iso()),
        )
    return get_work(conn, code_text)


def get_work(conn, code):
    work = conn.execute("SELECT * FROM works WHERE code = ?", (code,)).fetchone()
    work = _row(work, "作品")
    versions = conn.execute(
        "SELECT * FROM versions WHERE work_code = ? ORDER BY seq", (code,)
    ).fetchall()
    sheets = conn.execute(
        "SELECT id, code, active_job_id, created_at FROM sheets "
        "WHERE work_code = ? ORDER BY id",
        (code,),
    ).fetchall()
    return {
        "code": work["code"],
        "title": work["title"],
        "versions": [_version_json(conn, v) for v in versions],
        "sheets": [
            {
                "id": s["id"],
                "code": s["code"],
                "busy": s["active_job_id"] is not None,
            }
            for s in sheets
        ],
        "created_at": work["created_at"],
    }


def create_version(conn, work_code, payload):
    """Register a new pending approval for a work.  Never approved implicitly."""
    version = domain.validate_new_version(payload)
    with write_tx(conn):
        work = conn.execute("SELECT code FROM works WHERE code = ?", (work_code,)).fetchone()
        _row(work, "作品")
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM versions WHERE work_code = ?",
            (work_code,),
        ).fetchone()["n"]
        version_id = conn.execute(
            "INSERT INTO versions(work_code, seq, cells, label, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (work_code, seq, version["cells"], version["label"], now_iso()),
        ).lastrowid
        for index, screen in enumerate(version["screens"]):
            conn.execute(
                "INSERT INTO version_screens(version_id, idx, color, cells_json) "
                "VALUES (?, ?, ?, ?)",
                (version_id, index, screen["color"], json.dumps(screen["cells"])),
            )
    return get_version(conn, version_id)


def get_version(conn, version_id):
    row = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
    return _version_json(conn, _row(row, "版本"))


def approve_version(conn, version_id):
    with write_tx(conn):
        row = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        row = _row(row, "版本")
        if row["status"] == "approved":
            raise DomainError(409, "already_approved", "该版本已核准")
        if row["status"] == "retracted":
            raise DomainError(
                409, "version_retracted", "已收回的版本不能再核准；请登记新版"
            )
        conn.execute(
            "UPDATE versions SET status = 'approved', approved_at = ? WHERE id = ?",
            (now_iso(), version_id),
        )
    return get_version(conn, version_id)


def retract_version(conn, version_id, payload=None):
    """Withdraw an approved version.

    Open jobs of the version are stopped; their sheets that were not
    delivered are released and may be used with another approved version.
    Delivered sheets keep their version and actual ink.
    """
    if payload is not None and not isinstance(payload, dict):
        raise DomainError(400, "invalid_request", "body 必须是 JSON 对象或留空")
    with write_tx(conn):
        row = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        row = _row(row, "版本")
        if row["status"] == "retracted":
            raise DomainError(409, "already_retracted", "该版本已收回")
        if row["status"] != "approved":
            raise DomainError(409, "not_approved", "只能收回已核准的版本")
        stamp = now_iso()
        conn.execute(
            "UPDATE versions SET status = 'retracted', retracted_at = ? WHERE id = ?",
            (stamp, version_id),
        )
        jobs = conn.execute(
            "SELECT id FROM jobs WHERE version_id = ? AND status = 'open'",
            (version_id,),
        ).fetchall()
        released = []
        for job in jobs:
            conn.execute(
                "UPDATE jobs SET status = 'retracted', closed_at = ? WHERE id = ?",
                (stamp, job["id"]),
            )
            sheets = conn.execute(
                "SELECT sheet_id FROM job_sheets "
                "WHERE job_id = ? AND released = 0 AND delivered = 0",
                (job["id"],),
            ).fetchall()
            for link in sheets:
                conn.execute(
                    "UPDATE job_sheets SET released = 1 WHERE job_id = ? AND sheet_id = ?",
                    (job["id"], link["sheet_id"]),
                )
                conn.execute(
                    "UPDATE sheets SET active_job_id = NULL "
                    "WHERE id = ? AND active_job_id = ?",
                    (link["sheet_id"], job["id"]),
                )
                released.append(link["sheet_id"])
    return {
        "version": get_version(conn, version_id),
        "stopped_job_ids": [j["id"] for j in jobs],
        "released_sheet_ids": released,
    }


# ------------------------------------------------------------------ sheets
def register_sheet(conn, code, payload, work_code=None):
    """Register a blank sheet of paper under its unique paper code.

    ``work_code`` comes from the URL; a ``work`` field in the body, if given,
    must agree with it.
    """
    code_text = domain.require_text(code, "sheet", max_len=60)
    body = domain.require_object(payload, "body")
    body_work = body.get("work")
    if body_work is not None:
        body_work = domain.require_text(body_work, "work", max_len=40)
    if work_code is None:
        if body_work is None:
            raise DomainError(400, "invalid_request", "缺少作品编号")
        work_code = body_work
    else:
        work_code = domain.require_text(work_code, "work", max_len=40)
        if body_work is not None and body_work != work_code:
            raise DomainError(400, "invalid_request", "URL 中的作品与请求体不一致")
    cells = domain.require_int(body.get("cells"), "cells", 1, domain.MAX_CELLS)
    with write_tx(conn):
        work = conn.execute("SELECT code FROM works WHERE code = ?", (work_code,)).fetchone()
        _row(work, "作品")
        if conn.execute("SELECT 1 FROM sheets WHERE code = ?", (code_text,)).fetchone():
            raise DomainError(409, "sheet_exists", f"纸张编号 {code_text} 已登记")
        sheet_id = conn.execute(
            "INSERT INTO sheets(code, work_code, cells, created_at) VALUES (?, ?, ?, ?)",
            (code_text, work_code, cells, now_iso()),
        ).lastrowid
    return _sheet_json(conn, conn.execute("SELECT * FROM sheets WHERE id = ?", (sheet_id,)).fetchone())


def get_sheet(conn, code):
    row = conn.execute("SELECT * FROM sheets WHERE code = ?", (code,)).fetchone()
    return _sheet_json(conn, _row(row, "纸张"))


def sheet_status(conn, code, version_id):
    """Show whether a sheet is usable for a version and what plan it would take.

    This is the read-only counterpart of claiming; it never reserves the sheet.
    """
    sheet = conn.execute("SELECT * FROM sheets WHERE code = ?", (code,)).fetchone()
    sheet = _row(sheet, "纸张")
    version = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
    version = _row(version, "版本")
    if version["status"] != "approved":
        raise DomainError(
            409,
            "version_not_ready",
            "等待核准或已收回的图案不能领续印单",
            {"version_status": version["status"]},
        )
    report = {
        "sheet": sheet["code"],
        "version_id": version_id,
        "version_seq": version["seq"],
        "version_cells": version["cells"],
        "usable": False,
        "reason": None,
        "remaining_screens": None,
        "plan": None,
    }
    if version["work_code"] != sheet["work_code"]:
        report["reason"] = "wrong_work"
        report["detail"] = {"sheet_work": sheet["work_code"],
                            "version_work": version["work_code"]}
        return report
    stacks = _sheet_json(conn, sheet)["stacks"]
    screens = _screens_for(conn, version_id)
    try:
        indexes = domain.plan_indices(stacks, version["cells"], screens)
    except DomainError as exc:
        if exc.code != "cell_count_mismatch":
            raise
        report["reason"] = "cell_count_mismatch"
        report["detail"] = exc.details
        return report
    if indexes is None:
        report["reason"] = "not_usable"
        report["detail"] = {"stacks": stacks,
                            "target": domain.target_stacks(version["cells"], screens)}
        return report
    if sheet["active_job_id"] is not None:
        report["reason"] = "sheet_busy"
        report["detail"] = {"job_id": sheet["active_job_id"]}
        return report
    report.update({
        "usable": True,
        "remaining_screens": len(indexes),
        "plan": domain.plan_steps(screens, indexes),
    })
    return report


# ------------------------------------------------------------------ jobs
def _plan_for(conn, sheet, version):
    stacks = _sheet_json(conn, sheet)["stacks"]
    screens = _screens_for(conn, version["id"])
    return stacks, screens, domain.plan_indices(stacks, version["cells"], screens)


def create_job(conn, version_id, payload):
    """Claim a batch of sheets for an approved version.

    All-or-nothing: if any sheet cannot be continued or is already held by an
    open job, the entire batch is rejected and nothing is written.
    """
    body = domain.require_object(payload, "body")
    sheet_codes = body.get("sheets")
    if not isinstance(sheet_codes, list) or not sheet_codes:
        raise DomainError(400, "invalid_request", "sheets 必须是非空纸张编号数组")
    if len(sheet_codes) > MAX_BATCH_SHEETS:
        raise DomainError(
            400, "invalid_request", f"一批最多 {MAX_BATCH_SHEETS} 张纸"
        )
    cleaned = []
    seen = set()
    for item in sheet_codes:
        text = domain.require_text(item, "sheets[]", max_len=60)
        if text in seen:
            raise DomainError(400, "invalid_request", f"纸张编号 {text} 在批次中重复")
        seen.add(text)
        cleaned.append(text)

    with write_tx(conn):
        version = conn.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        version = _row(version, "版本")
        if version["status"] != "approved":
            raise DomainError(
                409, "version_not_ready", "等待核准或已收回的图案不能领续印单",
                {"version_status": version["status"]},
            )
        problems = []
        sheets = []
        for code in cleaned:
            sheet = conn.execute("SELECT * FROM sheets WHERE code = ?", (code,)).fetchone()
            if sheet is None:
                problems.append({"sheet": code, "reason": "unknown_sheet"})
                continue
            if sheet["work_code"] != version["work_code"]:
                problems.append({"sheet": code, "reason": "wrong_work"})
                continue
            if sheet["active_job_id"] is not None:
                problems.append({"sheet": code, "reason": "sheet_busy",
                                 "job_id": sheet["active_job_id"]})
                continue
            try:
                stacks, screens, indexes = _plan_for(conn, sheet, version)
            except DomainError as exc:
                if exc.code != "cell_count_mismatch":
                    raise
                problems.append({"sheet": code, "reason": "cell_count_mismatch"})
                continue
            if indexes is None:
                problems.append({"sheet": code, "reason": "not_usable"})
                continue
            sheets.append((sheet, screens, indexes))
        if problems:
            raise DomainError(
                409, "batch_rejected",
                "批次中有纸张不能接印或被占用，整批拒绝",
                {"problems": problems},
            )
        stamp = now_iso()
        job_id = conn.execute(
            "INSERT INTO jobs(version_id, work_code, status, created_at) "
            "VALUES (?, ?, 'open', ?)",
            (version["id"], version["work_code"], stamp),
        ).lastrowid
        claimed = []
        for sheet, screens, indexes in sheets:
            plan = domain.plan_steps(screens, indexes)
            conn.execute(
                "INSERT INTO job_sheets(job_id, sheet_id, plan_json, cursor) "
                "VALUES (?, ?, ?, 0)",
                (job_id, sheet["id"], json.dumps(plan, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE sheets SET active_job_id = ? WHERE id = ?",
                (job_id, sheet["id"]),
            )
            claimed.append({
                "sheet_id": sheet["id"],
                "sheet": sheet["code"],
                "plan": plan,
            })
    return get_job(conn, job_id)


def _job_json(conn, job_row):
    version = conn.execute("SELECT * FROM versions WHERE id = ?", (job_row["version_id"],)).fetchone()
    links = conn.execute(
        "SELECT js.*, s.code AS sheet_code FROM job_sheets js "
        "JOIN sheets s ON s.id = js.sheet_id "
        "WHERE js.job_id = ? ORDER BY js.sheet_id",
        (job_row["id"],),
    ).fetchall()
    items = []
    for link in links:
        plan = json.loads(link["plan_json"])
        items.append({
            "sheet_id": link["sheet_id"],
            "sheet": link["sheet_code"],
            "plan": plan,
            "position": link["cursor"],
            "next_screen": plan[link["cursor"]] if link["cursor"] < len(plan) else None,
            "delivered": bool(link["delivered"]),
            "released": bool(link["released"]),
            "delivered_at": link["delivered_at"],
        })
    return {
        "id": job_row["id"],
        "version_id": job_row["version_id"],
        "version_seq": version["seq"] if version else None,
        "version_status": version["status"] if version else None,
        "work": job_row["work_code"],
        "status": job_row["status"],
        "created_at": job_row["created_at"],
        "closed_at": job_row["closed_at"],
        "sheets": items,
    }


def get_job(conn, job_id):
    return _job_json(conn, _row(
        conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone(), "续印单"
    ))


def list_jobs(conn, version_id=None):
    if version_id is None:
        rows = conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE version_id = ? ORDER BY id", (version_id,)
        ).fetchall()
    return {"jobs": [_job_json(conn, row) for row in rows]}




# ------------------------------------------------------------- print reporting
def report_print(conn, job_id, payload):
    """Report one actual screen pass on one sheet of an open job.

    ``sheet`` identifies the sheet, ``seq`` is the one-based index in that
    sheet's plan (so nobody can accidentally skip a screen), and ``scan_id``
    is a globally unique register-scan identifier: repeating it returns 409
    instead of printing twice.  The server re-verifies the plan position from
    the sheet's real ink before inking anything.
    """
    body = domain.require_object(payload, "body")
    sheet_code = domain.require_text(body.get("sheet"), "sheet", max_len=60)
    seq = domain.require_int(body.get("seq"), "seq", 1, domain.MAX_SCREENS_PER_VERSION)
    scan_id = domain.require_text(body.get("scan_id"), "scan_id", max_len=80)
    with write_tx(conn):
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        job = _row(job, "续印单")
        version = conn.execute(
            "SELECT * FROM versions WHERE id = ?", (job["version_id"],)
        ).fetchone()
        version = _row(version, "版本")
        if job["status"] != "open" or version["status"] != "approved":
            raise DomainError(
                409, "job_closed",
                "续印单已停止、完成或版本已收回，不能再报印",
                {"job_status": job["status"], "version_status": version["status"]},
            )
        sheet = conn.execute("SELECT * FROM sheets WHERE code = ?", (sheet_code,)).fetchone()
        sheet = _row(sheet, "纸张")
        if sheet["work_code"] != job["work_code"]:
            raise DomainError(409, "wrong_work", "纸张属于另一款作品")
        link = conn.execute(
            "SELECT * FROM job_sheets WHERE job_id = ? AND sheet_id = ?",
            (job_id, sheet["id"]),
        ).fetchone()
        if link is None:
            raise DomainError(409, "sheet_not_on_job", "该纸不在本续印单上")
        if link["released"]:
            raise DomainError(409, "sheet_released", "该纸已释放，不能再按本单报印")
        if link["delivered"]:
            raise DomainError(409, "already_delivered", "该纸已交付，不再续印")
        if sheet["active_job_id"] != job_id:
            raise DomainError(409, "sheet_busy", "该纸现由其他续印单占用")
        plan = json.loads(link["plan_json"])

        # A scan id is globally unique: checking it first means a retry or a
        # double click can never print twice, whatever else is wrong.
        duplicate = conn.execute(
            "SELECT id, sheet_id FROM print_events WHERE scan_id = ?",
            (scan_id,),
        ).fetchone()
        if duplicate is not None:
            raise DomainError(
                409, "duplicate_scan",
                "同一扫描号不能重复实印",
                {"scan_id": scan_id, "event_id": duplicate["id"],
                 "sheet_id": duplicate["sheet_id"]},
            )

        if seq != link["cursor"] + 1:
            raise DomainError(
                409, "wrong_position",
                "必须按续印单顺序逐道报印",
                {"expected_seq": link["cursor"] + 1, "reported_seq": seq,
                 "printed": link["cursor"], "total": len(plan)},
            )
        if seq > len(plan):
            raise DomainError(409, "plan_finished", "续印单已全部印完")
        step = plan[seq - 1]

        try:
            event_id = conn.execute(
                "INSERT INTO print_events(sheet_id, job_id, seq, screen_index, color, "
                "cells_json, scan_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (sheet["id"], job_id, seq, step["index"], step["color"],
                 json.dumps(step["cells"]), scan_id, now_iso()),
            ).lastrowid
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM print_events WHERE scan_id = ?", (scan_id,)
            ).fetchone()
            raise DomainError(409, "duplicate_scan", "同一扫描号不能重复实印",
                              {"scan_id": scan_id})

        for cell in step["cells"]:
            next_layer = conn.execute(
                "SELECT COALESCE(MAX(layer_seq), 0) + 1 AS n FROM sheet_layers "
                "WHERE sheet_id = ? AND cell = ?",
                (sheet["id"], cell),
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO sheet_layers(sheet_id, cell, layer_seq, color, event_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (sheet["id"], cell, next_layer, step["color"], event_id),
            )
        conn.execute(
            "UPDATE job_sheets SET cursor = ? WHERE job_id = ? AND sheet_id = ?",
            (seq, job_id, sheet["id"]),
        )
    return {
        "job_id": job_id,
        "sheet": sheet_code,
        "seq": seq,
        "screen_index": step["index"],
        "color": step["color"],
        "cells": step["cells"],
        "position": seq,
        "total": len(plan),
        "event_id": event_id,
        "scan_id": scan_id,
    }


def deliver_sheet(conn, job_id, payload):
    """Mark a sheet delivered.  Its actual ink must already equal the target."""
    body = domain.require_object(payload, "body")
    sheet_code = domain.require_text(body.get("sheet"), "sheet", max_len=60)
    with write_tx(conn):
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        job = _row(job, "续印单")
        version = conn.execute(
            "SELECT * FROM versions WHERE id = ?", (job["version_id"],)
        ).fetchone()
        version = _row(version, "版本")
        if job["status"] != "open" or version["status"] != "approved":
            raise DomainError(
                409, "job_closed",
                "版本已收回或续印单已停止，不能交付",
                {"job_status": job["status"], "version_status": version["status"]},
            )
        sheet = conn.execute("SELECT * FROM sheets WHERE code = ?", (sheet_code,)).fetchone()
        sheet = _row(sheet, "纸张")
        link = conn.execute(
            "SELECT * FROM job_sheets WHERE job_id = ? AND sheet_id = ?",
            (job_id, sheet["id"]),
        ).fetchone()
        if link is None:
            raise DomainError(409, "sheet_not_on_job", "该纸不在本续印单上")
        if link["released"]:
            raise DomainError(409, "sheet_released", "该纸已释放，不能再按本单交付")
        if link["delivered"]:
            raise DomainError(409, "already_delivered", "该纸已交付")
        # 混放纸隔离闸门：仍有任一可能来源批次处于冻结时拦下。
        # 无混放记录的旧印张在此直接放行，按原印刷规则办理。
        isolation.ensure_delivery_allowed(conn, sheet["id"])
        stacks = _sheet_json(conn, sheet)["stacks"]
        target = domain.target_stacks(version["cells"], _screens_for(conn, version["id"]))
        if not domain.stacks_equal(stacks, target):
            raise DomainError(
                409, "ink_incomplete",
                "实际落墨尚未达到该单目标，不能交付",
                {"sheet": sheet_code, "stacks": stacks, "target": target},
            )
        stamp = now_iso()
        conn.execute(
            "UPDATE job_sheets SET delivered = 1, delivered_at = ? "
            "WHERE job_id = ? AND sheet_id = ?",
            (stamp, job_id, sheet["id"]),
        )
        conn.execute(
            "UPDATE sheets SET active_job_id = NULL WHERE id = ? AND active_job_id = ?",
            (sheet["id"], job_id),
        )
        all_delivered = conn.execute(
            "SELECT COUNT(*) AS n FROM job_sheets WHERE job_id = ? AND delivered = 0 "
            "AND released = 0",
            (job_id,),
        ).fetchone()["n"] == 0
        if all_delivered:
            conn.execute(
                "UPDATE jobs SET status = 'completed', closed_at = ? WHERE id = ?",
                (stamp, job_id),
            )
    return {
        "job_id": job_id,
        "sheet": sheet_code,
        "delivered": True,
        "delivered_at": stamp,
        "job_completed": all_delivered,
        "job": get_job(conn, job_id),
    }


def stop_job(conn, job_id, payload=None):
    """Stop the unprinted remainder of an open job.

    Ink already reported stays on the sheets; all sheets that were not
    delivered are released for another approved version.
    """
    if payload is not None and not isinstance(payload, dict):
        raise DomainError(400, "invalid_request", "body 必须是 JSON 对象或留空")
    with write_tx(conn):
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        job = _row(job, "续印单")
        if job["status"] != "open":
            raise DomainError(409, "job_not_open", "只有未结单可以停止", {
                "job_status": job["status"]
            })
        stamp = now_iso()
        conn.execute(
            "UPDATE jobs SET status = 'stopped', closed_at = ? WHERE id = ?",
            (stamp, job_id),
        )
        released = []
        links = conn.execute(
            "SELECT * FROM job_sheets WHERE job_id = ? AND released = 0 AND delivered = 0",
            (job_id,),
        ).fetchall()
        for link in links:
            conn.execute(
                "UPDATE job_sheets SET released = 1 WHERE job_id = ? AND sheet_id = ?",
                (job_id, link["sheet_id"]),
            )
            conn.execute(
                "UPDATE sheets SET active_job_id = NULL WHERE id = ? AND active_job_id = ?",
                (link["sheet_id"], job_id),
            )
            released.append(link["sheet_id"])
    return {
        "job_id": job_id,
        "status": "stopped",
        "released_sheet_ids": released,
        "job": get_job(conn, job_id),
    }
