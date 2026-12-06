"""合印结算业务操作：场次关账、归属更正、缴款退款与查账。

每个对外写操作都是单个 ``BEGIN IMMEDIATE`` 事务，并带 request_id 幂等：
同一请求号重放首次办理结果（含被拒绝的业务结果），同号换内容返回 409。
失败回滚后不会留下半笔写入；全部状态落在 SQLite，重启即可继续办理。
"""

from __future__ import annotations

import json

from . import billing
from .domain import DomainError
from .storage import now_iso


# ---------------------------------------------------------------------------
# 幂等包装
# ---------------------------------------------------------------------------
def _idem(conn, request_id: str, operation: str, body: dict, produce):
    """在单事务内运行 ``produce(c) -> (status, payload)`` 并登记幂等记录。

    业务失败（DomainError）同样落一条幂等记录后按原结果回传，因此同号重送
    永远查回原办理结果；同号不同内容返回 409 ``request_id_conflict``。
    非业务异常直接回滚，不留任何记录。
    """
    content_hash = billing.fingerprint(body)
    # 直接管理事务：业务失败（DomainError）也要把幂等回执写进同一事务后提交，
    # 因此不能用出错即回滚的 write_tx。
    conn.execute("BEGIN IMMEDIATE")
    try:
        seen = conn.execute(
            "SELECT status_code, response_json, content_hash FROM billing_idempotency "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if seen is not None:
            if seen["content_hash"] != content_hash:
                raise DomainError(
                    409, "request_id_conflict",
                    f"请求号 {request_id} 已用于另一组内容，同一请求号不得换内容重发",
                    {"request_id": request_id, "operation": operation},
                )
            conn.execute("COMMIT")
            return int(seen["status_code"]), json.loads(seen["response_json"])
        try:
            status, payload = produce(conn)
        except DomainError as exc:
            # 业务结果（含拒绝）随幂等记录一起提交，重放即可查回原办理结果。
            payload = exc.to_dict()
            status = exc.status
        conn.execute(
            "INSERT INTO billing_idempotency(request_id, operation, content_hash, "
            "status_code, response_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (request_id, operation, content_hash, status,
             json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        conn.execute("COMMIT")
        return status, payload
    except DomainError:
        # 仅重放冲突等“不登记”的路径走到这里。
        conn.execute("ROLLBACK")
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _sequence(conn, name: str) -> int:
    conn.execute(
        "INSERT INTO counters(name, value) VALUES (?, 1) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1",
        (name,),
    )
    return int(conn.execute(
        "SELECT value FROM counters WHERE name = ?", (name,)
    ).fetchone()["value"])


# ---------------------------------------------------------------------------
# 社团
# ---------------------------------------------------------------------------
def create_club(conn, payload):
    body = billing.validate_club_payload(payload)
    request_id = billing.require_request_id(payload)

    def produce(c):
        if c.execute("SELECT 1 FROM clubs WHERE code = ?", (body["code"],)).fetchone():
            raise DomainError(409, "club_exists", f"社团 {body['code']} 已登记",
                              {"club": body["code"]})
        c.execute("INSERT INTO clubs(code, name, created_at) VALUES (?, ?, ?)",
                  (body["code"], body["name"], now_iso()))
        return 201, get_club(c, body["code"])

    return _idem(conn, request_id, "club_register", payload, produce)


def get_club(conn, code: str) -> dict:
    row = conn.execute("SELECT * FROM clubs WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise DomainError(404, "not_found", f"社团 {code} 不存在", {"club": code})
    return {"code": row["code"], "name": row["name"], "created_at": row["created_at"]}


def list_clubs(conn) -> dict:
    rows = conn.execute("SELECT code FROM clubs ORDER BY code").fetchall()
    return {"clubs": [get_club(conn, r["code"]) for r in rows]}


# ---------------------------------------------------------------------------
# 场次：建场 / 校验 / 关账
# ---------------------------------------------------------------------------
def _load_print_event(conn, scan_id: str):
    return conn.execute(
        "SELECT pe.id, pe.scan_id, pe.job_id, pe.screen_index, j.version_id "
        "FROM print_events pe JOIN jobs j ON j.id = pe.job_id "
        "WHERE pe.scan_id = ?",
        (scan_id,),
    ).fetchone()


def _validate_session(conn, entries: list, rates: list) -> dict:
    """引用完整性校验，返回扫描号 -> 报印事件 的映射。

    覆盖：未知扫描、扫描已进别的场次、付费社团未登记、费率对应网版不存在、
    费率不能覆盖本场实刷（缺网版或同网版多费率）。
    """
    problems = []
    event_map = {}
    clubs_seen = set()
    for entry in entries:
        clubs_seen.add(entry["club"])
        event = _load_print_event(conn, entry["scan_id"])
        if event is None:
            problems.append({"scan_id": entry["scan_id"], "reason": "unknown_scan"})
            continue
        owner = conn.execute(
            "SELECT session_id FROM billing_scan_owners WHERE scan_id = ?",
            (entry["scan_id"],),
        ).fetchone()
        if owner is not None:
            problems.append({
                "scan_id": entry["scan_id"],
                "reason": "scan_already_settled",
                "session_id": owner["session_id"],
            })
        event_map[entry["scan_id"]] = event

    for club in sorted(clubs_seen):
        if not conn.execute("SELECT 1 FROM clubs WHERE code = ?", (club,)).fetchone():
            problems.append({"club": club, "reason": "unknown_club"})

    rate_keys = set()
    for rate in rates:
        key = (rate["version_id"], rate["screen_index"])
        rate_keys.add(key)
        screen = conn.execute(
            "SELECT 1 FROM version_screens WHERE version_id = ? AND idx = ?",
            key,
        ).fetchone()
        if screen is None:
            problems.append({
                "version_id": rate["version_id"],
                "screen_index": rate["screen_index"],
                "reason": "unknown_screen",
            })

    needed = {(event["version_id"], event["screen_index"])
              for event in event_map.values()}
    missing = sorted(needed - rate_keys)
    for version_id, screen_index in missing:
        problems.append({
            "version_id": version_id,
            "screen_index": screen_index,
            "reason": "rate_missing",
        })
    extra = sorted(rate_keys - needed)
    for version_id, screen_index in extra:
        problems.append({
            "version_id": version_id,
            "screen_index": screen_index,
            "reason": "rate_unused",
        })
    return {"problems": problems, "event_map": event_map}


def create_session(conn, payload):
    body = billing.validate_session_payload(payload)
    request_id = billing.require_request_id(payload)

    def produce(c):
        checked = _validate_session(c, body["entries"], body["rates"])
        if checked["problems"]:
            raise DomainError(
                409, "session_rejected",
                "场次数据不能关账：存在未知扫描/重复入账/费率不覆盖等问题",
                {"problems": checked["problems"]},
            )
        stamp = now_iso()
        session_id = c.execute(
            "INSERT INTO billing_sessions(status, note, created_at, bill_version) "
            "VALUES ('open', ?, ?, 0)",
            (body["note"], stamp),
        ).lastrowid
        for position, entry in enumerate(body["entries"], start=1):
            event = checked["event_map"][entry["scan_id"]]
            c.execute(
                "INSERT INTO billing_entries(session_id, position, scan_id, club, "
                "print_event_id, version_id, screen_index) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, position, entry["scan_id"], entry["club"],
                 event["id"], event["version_id"], event["screen_index"]),
            )
        for rate in body["rates"]:
            c.execute(
                "INSERT INTO billing_rates(session_id, version_id, screen_index, "
                "setup_fee, unit_price) VALUES (?, ?, ?, ?, ?)",
                (session_id, rate["version_id"], rate["screen_index"],
                 rate["setup_fee"], rate["unit_price"]),
            )
        return 201, get_session(c, session_id)

    return _idem(conn, request_id, "session_create", payload, produce)


def _rates_map(conn, session_id: int) -> dict:
    rows = conn.execute(
        "SELECT version_id, screen_index, setup_fee, unit_price "
        "FROM billing_rates WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    return {
        (r["version_id"], r["screen_index"]): (r["setup_fee"], r["unit_price"])
        for r in rows
    }


def _presses_from_entries(conn, session_id: int) -> list:
    """关账前使用：直接读 billing_entries 上的原始归属。"""
    rows = conn.execute(
        "SELECT scan_id, club, version_id, screen_index FROM billing_entries "
        "WHERE session_id = ? ORDER BY position",
        (session_id,),
    ).fetchall()
    return [(r["scan_id"], r["club"], r["version_id"], r["screen_index"]) for r in rows]


def _presses(conn, session_id: int) -> list:
    """当前归属下的实刷序列。

    ``billing_entries`` 永久保留班组关账时提交的原始归属；关账后的当前归属
    以 ``billing_scan_owners`` 为准，更正逐笔更新它，因此连续更正总是按前一次
    已办妥的归属接着算。
    """
    rows = conn.execute(
        "SELECT be.scan_id AS scan_id, o.club AS club, "
        "be.version_id AS version_id, be.screen_index AS screen_index "
        "FROM billing_entries be "
        "JOIN billing_scan_owners o ON o.scan_id = be.scan_id "
        "WHERE be.session_id = ? ORDER BY be.position",
        (session_id,),
    ).fetchall()
    return [(r["scan_id"], r["club"], r["version_id"], r["screen_index"]) for r in rows]


def _latest_snapshot(conn, session_id: int):
    return conn.execute(
        "SELECT * FROM billing_bill_snapshots WHERE session_id = ? "
        "ORDER BY version DESC LIMIT 1",
        (session_id,),
    ).fetchone()


def _snapshot_json(snapshot_row) -> dict:
    bill = json.loads(snapshot_row["bill_json"])
    bill["bill_version"] = snapshot_row["version"]
    bill["source"] = snapshot_row["source"]
    bill["snapshot_at"] = snapshot_row["created_at"]
    if snapshot_row["correction_id"] is not None:
        bill["correction_id"] = snapshot_row["correction_id"]
    return bill


def _session_json(conn, row) -> dict:
    entries = conn.execute(
        "SELECT be.position AS position, be.scan_id AS scan_id, be.club AS club, "
        "be.version_id AS version_id, be.screen_index AS screen_index, "
        "o.club AS current_club "
        "FROM billing_entries be "
        "LEFT JOIN billing_scan_owners o ON o.scan_id = be.scan_id "
        "WHERE be.session_id = ? ORDER BY be.position",
        (row["id"],),
    ).fetchall()
    rates = conn.execute(
        "SELECT version_id, screen_index, setup_fee, unit_price "
        "FROM billing_rates WHERE session_id = ? ORDER BY version_id, screen_index",
        (row["id"],),
    ).fetchall()
    data = {
        "id": row["id"],
        "status": row["status"],
        "note": row["note"],
        "created_at": row["created_at"],
        "closed_at": row["closed_at"],
        "bill_version": row["bill_version"],
        "entries": [
            {
                "position": e["position"],
                "scan_id": e["scan_id"],
                "club": e["club"],
                "current_club": e["current_club"] if e["current_club"] is not None
                else e["club"],
                "reassigned": e["current_club"] is not None
                and e["current_club"] != e["club"],
                "version_id": e["version_id"],
                "screen_index": e["screen_index"],
                "screen_key": billing.screen_key(e["version_id"], e["screen_index"]),
            }
            for e in entries
        ],
        "rates": [
            {
                "version_id": r["version_id"],
                "screen_index": r["screen_index"],
                "screen_key": billing.screen_key(r["version_id"], r["screen_index"]),
                "setup_fee": r["setup_fee"],
                "unit_price": r["unit_price"],
            }
            for r in rates
        ],
    }
    if row["status"] == "closed":
        snapshot = _latest_snapshot(conn, row["id"])
        data["current_bill"] = _snapshot_json(snapshot)
        data["bill_versions"] = [
            r["version"] for r in conn.execute(
                "SELECT version FROM billing_bill_snapshots WHERE session_id = ? "
                "ORDER BY version", (row["id"],)
            ).fetchall()
        ]
    return data


def get_session(conn, session_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM billing_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "not_found", f"合印场次 {session_id} 不存在",
                          {"session_id": session_id})
    return _session_json(conn, row)


def list_sessions(conn, status: str | None = None) -> dict:
    if status is None:
        rows = conn.execute(
            "SELECT id FROM billing_sessions ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM billing_sessions WHERE status = ? ORDER BY id",
            (status,),
        ).fetchall()
    return {"sessions": [get_session(conn, r["id"]) for r in rows]}


def close_session(conn, session_id: int, payload):
    body = payload if isinstance(payload, dict) else {}
    request_id = billing.require_request_id(body)

    def produce(c):
        row = c.execute(
            "SELECT * FROM billing_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise DomainError(404, "not_found", f"合印场次 {session_id} 不存在",
                              {"session_id": session_id})
        if row["status"] == "closed":
            raise DomainError(409, "session_already_closed",
                              f"场次 {session_id} 已关账，原始账单保留可查",
                              {"session_id": session_id,
                               "bill_version": row["bill_version"]})
        entries = [
            {"scan_id": r["scan_id"], "club": r["club"]}
            for r in c.execute(
                "SELECT scan_id, club FROM billing_entries "
                "WHERE session_id = ? ORDER BY position", (session_id,)
            ).fetchall()
        ]
        rates = [
            {"version_id": r["version_id"], "screen_index": r["screen_index"]}
            for r in c.execute(
                "SELECT version_id, screen_index FROM billing_rates "
                "WHERE session_id = ?", (session_id,)
            ).fetchall()
        ]
        checked = _validate_session(c, entries, rates)
        if checked["problems"]:
            raise DomainError(
                409, "session_rejected",
                "整场不得关账：存在未知扫描、重复入账或费率不能覆盖本场实刷",
                {"session_id": session_id, "problems": checked["problems"]},
            )

        stamp = now_iso()
        # 先落当前归属表（一个扫描号只能进一个场次，主键保证全局唯一），
        # 账单与后续更正都从这张表读当前归属。
        for scan_id, club, _v, _s in _presses_from_entries(c, session_id):
            c.execute(
                "INSERT INTO billing_scan_owners(scan_id, session_id, club, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (scan_id, session_id, club, stamp),
            )
        bill = billing.settle(_presses(c, session_id), _rates_map(c, session_id))
        c.execute(
            "UPDATE billing_sessions SET status = 'closed', closed_at = ?, "
            "bill_version = 1 WHERE id = ?",
            (stamp, session_id),
        )
        c.execute(
            "INSERT INTO billing_bill_snapshots(session_id, version, source, "
            "correction_id, bill_json, created_at) VALUES (?, 1, 'close', NULL, ?, ?)",
            (session_id, json.dumps(bill, ensure_ascii=False), stamp),
        )
        bill_view = _snapshot_json(_latest_snapshot(c, session_id))
        return 200, {"session_id": session_id, "closed_at": stamp,
                     "bill": bill_view, "session": get_session(c, session_id)}

    return _idem(conn, request_id, "session_close", payload, produce)


# ---------------------------------------------------------------------------
# 关账后的归属更正
# ---------------------------------------------------------------------------
def correct_session(conn, session_id: int, payload):
    body = billing.validate_correction_payload(payload)
    request_id = billing.require_request_id(payload)

    def produce(c):
        row = c.execute(
            "SELECT * FROM billing_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise DomainError(404, "not_found", f"合印场次 {session_id} 不存在",
                              {"session_id": session_id})
        if row["status"] != "closed":
            raise DomainError(409, "session_not_closed",
                              "只有已关账场次可以办理归属更正",
                              {"session_id": session_id})

        entry_rows = c.execute(
            "SELECT be.scan_id AS scan_id, o.club AS club, "
            "be.version_id AS version_id, be.screen_index AS screen_index "
            "FROM billing_entries be "
            "JOIN billing_scan_owners o ON o.scan_id = be.scan_id "
            "WHERE be.session_id = ? ORDER BY be.position",
            (session_id,),
        ).fetchall()
        entry_by_scan = {r["scan_id"]: r for r in entry_rows}

        problems = []
        assignments = {}
        for change in body["changes"]:
            scan_id = change["scan_id"]
            if scan_id not in entry_by_scan:
                problems.append({"scan_id": scan_id, "reason": "scan_not_in_session"})
                continue
            if not c.execute("SELECT 1 FROM clubs WHERE code = ?",
                             (change["club"],)).fetchone():
                problems.append({"club": change["club"], "scan_id": scan_id,
                                 "reason": "unknown_club"})
            assignments[scan_id] = change["club"]
        if problems:
            raise DomainError(409, "correction_rejected",
                              "更正不能办理：扫描不在本场或目标社团未登记",
                              {"session_id": session_id, "problems": problems})

        # 全部改给原社团等于没有纠正。
        unchanged = [scan for scan, club in assignments.items()
                     if entry_by_scan[scan]["club"] == club]
        if len(unchanged) == len(assignments):
            raise DomainError(
                409, "correction_noop",
                "所有扫描的付费社团都与当前归属相同，没有可纠正的内容",
                {"scan_ids": sorted(unchanged)},
            )

        old_snapshot = _latest_snapshot(c, session_id)
        old_bill = json.loads(old_snapshot["bill_json"])
        old_totals = billing.bill_totals(old_bill)
        version_from = old_snapshot["version"]

        # 按前一次已办妥的归属接着算。
        new_club_by_scan = {r["scan_id"]: r["club"] for r in entry_rows}
        affected = set()
        changed_scans = []
        for scan_id in sorted(assignments):
            new_club = assignments[scan_id]
            entry = entry_by_scan[scan_id]
            if new_club != entry["club"]:
                changed_scans.append({
                    "scan_id": scan_id,
                    "from_club": entry["club"],
                    "to_club": new_club,
                    "screen_key": billing.screen_key(
                        entry["version_id"], entry["screen_index"]),
                })
                affected.add(billing.screen_key(
                    entry["version_id"], entry["screen_index"]))
            new_club_by_scan[scan_id] = new_club

        new_presses = [
            (r["scan_id"], new_club_by_scan[r["scan_id"]],
             r["version_id"], r["screen_index"])
            for r in entry_rows
        ]
        # 沿用原场次费率。
        new_bill = billing.settle(new_presses, _rates_map(c, session_id))
        new_totals = billing.bill_totals(new_bill)
        deltas = billing.allocation_deltas(old_totals, new_totals)
        version_to = version_from + 1
        stamp = now_iso()

        correction_id = c.execute(
            "INSERT INTO billing_corrections(session_id, request_id, "
            "bill_version_from, bill_version_to, changed_scans_json, deltas_json, "
            "affected_screens_json, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, request_id, version_from, version_to,
             json.dumps(changed_scans, ensure_ascii=False),
             json.dumps(deltas, ensure_ascii=False),
             json.dumps(sorted(affected), ensure_ascii=False),
             json.dumps({"changes": body["changes"]}, ensure_ascii=False),
             stamp),
        ).lastrowid
        c.execute(
            "INSERT INTO billing_bill_snapshots(session_id, version, source, "
            "correction_id, bill_json, created_at) VALUES (?, ?, 'correction', ?, ?, ?)",
            (session_id, version_to, correction_id,
             json.dumps(new_bill, ensure_ascii=False), stamp),
        )
        c.execute(
            "UPDATE billing_sessions SET bill_version = ? WHERE id = ?",
            (version_to, session_id),
        )
        # 落新归属（只更新真正改动的扫描）；扫描仍在同一场次，主键不变。
        for scan_id in {d["scan_id"] for d in changed_scans}:
            c.execute(
                "UPDATE billing_scan_owners SET club = ?, updated_at = ? "
                "WHERE scan_id = ? AND session_id = ?",
                (new_club_by_scan[scan_id], stamp, scan_id, session_id),
            )
        # billing_entries 永久保留班组提交时的原始归属；当前归属以
        # billing_scan_owners 与最新账单快照为准，逐次更正都可在
        # billing_corrections 中追溯。
        new_bill_view = _snapshot_json(c.execute(
            "SELECT * FROM billing_bill_snapshots WHERE session_id = ? "
            "ORDER BY version DESC LIMIT 1", (session_id,)).fetchone())
        return 200, {
            "correction_id": correction_id,
            "session_id": session_id,
            "request_id": request_id,
            "bill_version_from": version_from,
            "bill_version_to": version_to,
            "changed_scans": changed_scans,
            "affected_screens": sorted(affected),
            "club_deltas": deltas,
            "previous_bill_version": version_from,
            "new_bill": new_bill_view,
            "created_at": stamp,
        }

    return _idem(conn, request_id, "session_correct", payload, produce)


def list_corrections(conn, session_id: int) -> dict:
    rows = conn.execute(
        "SELECT * FROM billing_corrections WHERE session_id = ? ORDER BY id",
        (session_id,),
    ).fetchall()
    return {"corrections": [_correction_json(r) for r in rows]}


def _correction_json(row) -> dict:
    return {
        "correction_id": row["id"],
        "session_id": row["session_id"],
        "request_id": row["request_id"],
        "bill_version_from": row["bill_version_from"],
        "bill_version_to": row["bill_version_to"],
        "changed_scans": json.loads(row["changed_scans_json"]),
        "club_deltas": json.loads(row["deltas_json"]),
        "affected_screens": json.loads(row["affected_screens_json"]),
        "detail": json.loads(row["detail_json"]),
        "created_at": row["created_at"],
    }


def get_bill(conn, session_id: int, version: int | None = None) -> dict:
    session = conn.execute(
        "SELECT id, status FROM billing_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if session is None:
        raise DomainError(404, "not_found", f"合印场次 {session_id} 不存在",
                          {"session_id": session_id})
    if version is None:
        row = _latest_snapshot(conn, session_id)
    else:
        row = conn.execute(
            "SELECT * FROM billing_bill_snapshots WHERE session_id = ? AND version = ?",
            (session_id, version),
        ).fetchone()
    if row is None:
        if version is None:
            raise DomainError(409, "session_not_closed",
                              "场次尚未关账，还没有账单",
                              {"session_id": session_id})
        raise DomainError(404, "not_found",
                          f"场次 {session_id} 没有第 {version} 版账单",
                          {"session_id": session_id, "version": version})
    return _snapshot_json(row)


# ---------------------------------------------------------------------------
# 缴款 / 退款 / 社团往来
# ---------------------------------------------------------------------------
def _club_money(conn, club: str) -> dict:
    paid = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM billing_payments "
        "WHERE club = ? AND kind = 'payment' AND status = 'accepted'",
        (club,),
    ).fetchone()["n"]
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM billing_payments "
        "WHERE club = ? AND kind = 'refund' AND status = 'accepted'",
        (club,),
    ).fetchone()["n"]
    return {"paid": int(paid), "refunded": int(refunded),
            "net_funds": int(paid) - int(refunded)}


def _club_charges(conn, club: str) -> list:
    """该社团当前仍挂名的已关账场次，按关账先后排列（只保留正应收）。"""
    rows = conn.execute(
        "SELECT bs.id AS session_id, bs.closed_at, bbs.bill_json "
        "FROM billing_sessions bs "
        "JOIN billing_bill_snapshots bbs ON bbs.session_id = bs.id "
        "AND bbs.version = bs.bill_version "
        "WHERE bs.status = 'closed' ORDER BY bs.closed_at, bs.id",
    ).fetchall()
    charges = []
    for row in rows:
        bill = json.loads(row["bill_json"])
        due = next((c["total"] for c in bill["clubs"] if c["club"] == club), 0)
        if due > 0:
            charges.append((row["session_id"], due))
    return charges


def get_club_account(conn, club: str) -> dict:
    get_club(conn, club)  # 404 if unknown
    money = _club_money(conn, club)
    charges = _club_charges(conn, club)
    rows, refundable = billing.allocate_funds(money["net_funds"], charges)
    sessions = []
    total_due = total_allocated = total_unpaid = 0
    for row, (session_id, due) in zip(rows, charges):
        bill = get_bill(conn, session_id)
        sessions.append({
            "session_id": session_id,
            "current_due": due,
            "allocated": row["allocated"],
            "unpaid": row["unpaid"],
            "bill_version": bill["bill_version"],
        })
        total_due += due
        total_allocated += row["allocated"]
        total_unpaid += row["unpaid"]
    return {
        "club": club,
        "total_paid": money["paid"],
        "total_refunded": money["refunded"],
        "net_funds": money["net_funds"],
        "current_receivable": total_due,
        "allocated": total_allocated,
        "total_unpaid": total_unpaid,
        "refundable_balance": refundable,
        "sessions": sessions,
    }


def _receipt_json(row) -> dict:
    data = {
        "receipt_no": row["receipt_no"],
        "club": row["club"],
        "kind": row["kind"],
        "amount": row["amount"],
        "status": row["status"],
        "note": row["note"],
        "request_id": row["request_id"],
        "created_at": row["created_at"],
    }
    if row["reject_code"]:
        data["reject_code"] = row["reject_code"]
    return data


def list_receipts(conn, club: str | None = None) -> dict:
    if club is None:
        rows = conn.execute(
            "SELECT * FROM billing_payments ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM billing_payments WHERE club = ? ORDER BY id",
            (club,),
        ).fetchall()
    return {"receipts": [_receipt_json(r) for r in rows]}


def get_receipt(conn, receipt_no: str) -> dict:
    row = conn.execute(
        "SELECT * FROM billing_payments WHERE receipt_no = ?", (receipt_no,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "not_found", f"回执 {receipt_no} 不存在",
                          {"receipt_no": receipt_no})
    return _receipt_json(row)


def register_payment(conn, club: str, payload):
    body = billing.validate_ledger_payload(payload)
    request_id = billing.require_request_id(payload)

    def produce(c):
        get_club(c, club)
        seq = _sequence(c, "billing_receipt_payment")
        receipt_no = f"PAY-{seq:06d}"
        stamp = now_iso()
        c.execute(
            "INSERT INTO billing_payments(receipt_no, club, kind, amount, status, "
            "reject_code, note, request_id, created_at) "
            "VALUES (?, ?, 'payment', ?, 'accepted', NULL, ?, ?, ?)",
            (receipt_no, club, body["amount"], body["note"], request_id, stamp),
        )
        account = get_club_account(c, club)
        return 201, {"receipt": _receipt_json(c.execute(
            "SELECT * FROM billing_payments WHERE receipt_no = ?",
            (receipt_no,)).fetchone()), "account": account}

    return _idem(conn, request_id, "payment_register", payload, produce)


def register_refund(conn, club: str, payload):
    body = billing.validate_ledger_payload(payload)
    request_id = billing.require_request_id(payload)

    def produce(c):
        get_club(c, club)
        account_before = get_club_account(c, club)
        stamp = now_iso()
        if body["amount"] > account_before["refundable_balance"]:
            # 余额不足：拒绝也要留回执，保留原社团、金额与办理结果。
            seq = _sequence(c, "billing_receipt_refund")
            receipt_no = f"REF-{seq:06d}"
            c.execute(
                "INSERT INTO billing_payments(receipt_no, club, kind, amount, status, "
                "reject_code, note, request_id, created_at) "
                "VALUES (?, ?, 'refund', ?, 'rejected', 'refund_balance_insufficient', "
                "?, ?, ?)",
                (receipt_no, club, body["amount"], body["note"], request_id, stamp),
            )
            receipt = _receipt_json(c.execute(
                "SELECT * FROM billing_payments WHERE receipt_no = ?",
                (receipt_no,)).fetchone())
            return 200, {
                "accepted": False,
                "receipt": receipt,
                "account": account_before,
                "error": {
                    "code": "refund_balance_insufficient",
                    "message": "可退余额不足，退款被拒绝",
                    "details": {
                        "requested": body["amount"],
                        "refundable_balance": account_before["refundable_balance"],
                    },
                },
            }
        seq = _sequence(c, "billing_receipt_refund")
        receipt_no = f"REF-{seq:06d}"
        c.execute(
            "INSERT INTO billing_payments(receipt_no, club, kind, amount, status, "
            "reject_code, note, request_id, created_at) "
            "VALUES (?, ?, 'refund', ?, 'accepted', NULL, ?, ?, ?)",
            (receipt_no, club, body["amount"], body["note"], request_id, stamp),
        )
        receipt = _receipt_json(c.execute(
            "SELECT * FROM billing_payments WHERE receipt_no = ?",
            (receipt_no,)).fetchone())
        return 201, {"accepted": True, "receipt": receipt,
                     "account": get_club_account(c, club)}

    return _idem(conn, request_id, "refund_register", payload, produce)
