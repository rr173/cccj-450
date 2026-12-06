"""混放纸隔离与召回业务操作。

每个对外写操作都是单个 ``BEGIN IMMEDIATE`` 事务；批号推理全部走
``screenprint.mixflow`` 的纯规则 DP，判定结果不落库——重启后用同一套
流转记录重新计算，结论不变。
"""

from __future__ import annotations

from . import mixflow
from .domain import DomainError, MAX_CELLS, require_int, require_object, require_text
from .storage import now_iso, write_tx


# --------------------------------------------------------------------- 内部工具
def _group_row(conn, code: str):
    row = conn.execute(
        "SELECT * FROM mix_groups WHERE code = ?", (code,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "not_found", f"混放组 {code} 不存在")
    return row


def _bin_no(value, field="bin") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value not in (1, 2):
        raise DomainError(400, "invalid_request", f"{field} 只能是 1 或 2")
    return value


def _load_moves(conn, group_id: int) -> list:
    rows = conn.execute(
        "SELECT * FROM mix_moves WHERE group_id = ? ORDER BY seq", (group_id,)
    ).fetchall()
    moves = []
    for r in rows:
        mv = {"id": r["id"], "seq": r["seq"], "kind": r["kind"],
              "quantity": r["quantity"], "created_at": r["created_at"]}
        if r["kind"] == "intake":
            mv.update(lot_code=r["lot_code"], to_bin=r["to_bin"])
        elif r["kind"] == "transfer":
            mv.update(from_bin=r["from_bin"], to_bin=r["to_bin"])
        else:
            mv.update(bin_no=r["bin_no"], sheet_id=r["sheet_id"])
            sheet = conn.execute(
                "SELECT code FROM sheets WHERE id = ?", (r["sheet_id"],)
            ).fetchone()
            mv["sheet_code"] = sheet["code"] if sheet else None
        moves.append(mv)
    return moves


def _load_confirmations(conn) -> dict:
    return {
        r["code"]: r["lot_code"]
        for r in conn.execute(
            "SELECT s.code AS code, c.lot_code AS lot_code "
            "FROM mix_confirmations c JOIN sheets s ON s.id = c.sheet_id"
        ).fetchall()
    }


def _frozen_lots(conn) -> set:
    return {
        r["code"] for r in conn.execute(
            "SELECT code FROM mix_lots WHERE status = 'frozen'"
        ).fetchall()
    }


def analyze_group(conn, group_id: int) -> dict:
    """取一组的全部流转与确认，跑纯规则 DP。"""
    moves = _load_moves(conn, group_id)
    confirmations = _load_confirmations(conn)
    result = mixflow.analyze(moves, confirmations)
    result["moves"] = moves
    return result


def _bin_totals(moves: list) -> list:
    """由流转序列确定性地算出两个箱的当前总张数（与批号解释无关）。"""
    totals = [0, 0]
    for mv in moves:
        if mv["kind"] == "intake":
            totals[mv["to_bin"] - 1] += mv["quantity"]
        elif mv["kind"] == "transfer":
            totals[mv["from_bin"] - 1] -= mv["quantity"]
            totals[mv["to_bin"] - 1] += mv["quantity"]
        else:
            totals[mv["bin_no"] - 1] -= 1
    return totals


def _next_seq(conn, group_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM mix_moves WHERE group_id = ?",
        (group_id,),
    ).fetchone()
    return row["n"]


def _received_total_and_lots(conn, group_id: int):
    rows = conn.execute(
        "SELECT lot_code, SUM(quantity) AS qty FROM mix_moves "
        "WHERE group_id = ? AND kind = 'intake' GROUP BY lot_code",
        (group_id,),
    ).fetchall()
    total = sum(r["qty"] for r in rows)
    return total, {r["lot_code"] for r in rows}


# --------------------------------------------------------------------- 混放组
def create_group(conn, payload):
    body = require_object(payload)
    code = require_text(body.get("code"), "code", max_len=40)
    spec = body.get("spec")
    if spec is not None:
        spec = require_text(spec, "spec", max_len=80)
    with write_tx(conn):
        if conn.execute(
            "SELECT 1 FROM mix_groups WHERE code = ?", (code,)
        ).fetchone():
            raise DomainError(409, "mix_group_exists", f"混放组 {code} 已存在")
        conn.execute(
            "INSERT INTO mix_groups(code, spec, created_at) VALUES (?, ?, ?)",
            (code, spec, now_iso()),
        )
    return get_group(conn, code)


def list_groups(conn):
    rows = conn.execute("SELECT code FROM mix_groups ORDER BY id").fetchall()
    return {"groups": [_group_json(conn, r["code"]) for r in rows]}


def get_group(conn, code: str):
    _group_row(conn, code)
    return _group_json(conn, code)


def _group_json(conn, code: str):
    group = _group_row(conn, code)
    moves = _load_moves(conn, group["id"])
    received, lot_set = _received_total_and_lots(conn, group["id"])
    totals = _bin_totals(moves)
    analysis = mixflow.analyze(moves, _load_confirmations(conn))
    frozen = _frozen_lots(conn)

    compositions = [[], []]
    for state in analysis["final_states"]:
        for b in range(mixflow.BIN_COUNT):
            comp = {
                analysis["lot_codes"][lot]: state[b][lot]
                for lot in range(len(analysis["lot_codes"]))
                if state[b][lot] > 0
            }
            if comp not in compositions[b]:
                compositions[b].append(comp)

    link_rows = conn.execute(
        "SELECT s.id AS sheet_id, s.code AS code, s.work_code AS work_code, "
        "m.bin_no AS bin_no, m.seq AS move_seq "
        "FROM mix_sheet_links l JOIN sheets s ON s.id = l.sheet_id "
        "JOIN mix_moves m ON m.id = l.move_id "
        "WHERE l.group_id = ? ORDER BY m.seq",
        (group["id"],),
    ).fetchall()
    confirmed = {
        r["sheet_id"]: r["lot_code"]
        for r in conn.execute(
            "SELECT sheet_id, lot_code FROM mix_confirmations"
        ).fetchall()
    }
    possible_by_sheet = {
        w["sheet_code"]: w["possible_lots"] for w in analysis["withdrawals"]
    }
    sheets = []
    for r in link_rows:
        possible = sorted(possible_by_sheet.get(r["code"], set()))
        delivered = conn.execute(
            "SELECT 1 FROM job_sheets js JOIN sheets s ON s.id = js.sheet_id "
            "WHERE s.id = ? AND js.delivered = 1 LIMIT 1",
            (r["sheet_id"],),
        ).fetchone() is not None
        sheets.append({
            "sheet": r["code"],
            "work": r["work_code"],
            "bin": r["bin_no"],
            "move_seq": r["move_seq"],
            "confirmed_lot": confirmed.get(r["sheet_id"]),
            "possible_lots": possible,
            "frozen_possible_lots": sorted(set(possible) & frozen),
            "delivered": delivered,
        })

    return {
        "code": group["code"],
        "spec": group["spec"],
        "created_at": group["created_at"],
        "limits": {
            "max_sheets": mixflow.MAX_GROUP_SHEETS,
            "max_lots": mixflow.MAX_GROUP_LOTS,
        },
        "received_total": received,
        "lot_codes": sorted(lot_set),
        "bins": [
            {
                "bin": 1,
                "total": totals[0],
                "possible_compositions": compositions[0],
            },
            {
                "bin": 2,
                "total": totals[1],
                "possible_compositions": compositions[1],
            },
        ],
        "moves": [_move_json(mv) for mv in moves],
        "sheets": sheets,
        "feasible": analysis["feasible"],
    }


def _move_json(mv: dict) -> dict:
    out = {"seq": mv["seq"], "kind": mv["kind"], "quantity": mv["quantity"],
           "at": mv["created_at"]}
    if mv["kind"] == "intake":
        out.update(lot_code=mv["lot_code"], bin=mv["to_bin"])
    elif mv["kind"] == "transfer":
        out.update(from_bin=mv["from_bin"], to_bin=mv["to_bin"])
    else:
        out.update(bin=mv["bin_no"], sheet=mv["sheet_code"])
    return out


# --------------------------------------------------------------------- 入料
def intake(conn, group_code: str, payload):
    body = require_object(payload)
    lot = require_text(body.get("lot_code"), "lot_code", max_len=60)
    bin_no = _bin_no(body.get("bin"))
    qty = require_int(body.get("quantity"), "quantity", 1, mixflow.MAX_GROUP_SHEETS)
    with write_tx(conn):
        group = _group_row(conn, group_code)
        received, lots = _received_total_and_lots(conn, group["id"])
        if received + qty > mixflow.MAX_GROUP_SHEETS:
            raise DomainError(
                409, "group_capacity_exceeded",
                f"每组试点累计接收最多 {mixflow.MAX_GROUP_SHEETS} 张",
                {"received": received, "attempted": qty,
                 "limit": mixflow.MAX_GROUP_SHEETS},
            )
        if lot not in lots and len(lots) >= mixflow.MAX_GROUP_LOTS:
            raise DomainError(
                409, "group_lot_limit_exceeded",
                f"每组最多登记 {mixflow.MAX_GROUP_LOTS} 个来料批次",
                {"lot_codes": sorted(lots), "attempted": lot,
                 "limit": mixflow.MAX_GROUP_LOTS},
            )
        seq = _next_seq(conn, group["id"])
        conn.execute(
            "INSERT INTO mix_moves(group_id, seq, kind, lot_code, to_bin, "
            "quantity, created_at) VALUES (?, ?, 'intake', ?, ?, ?, ?)",
            (group["id"], seq, lot, bin_no, qty, now_iso()),
        )
    return get_group(conn, group_code)


# --------------------------------------------------------------------- 调拨
def transfer(conn, group_code: str, payload):
    body = require_object(payload)
    from_bin = _bin_no(body.get("from_bin"), "from_bin")
    to_bin = _bin_no(body.get("to_bin"), "to_bin")
    if from_bin == to_bin:
        raise DomainError(400, "invalid_request", "调拨必须发生在两个料箱之间")
    qty = require_int(body.get("quantity"), "quantity", 1, mixflow.MAX_GROUP_SHEETS)
    with write_tx(conn):
        group = _group_row(conn, group_code)
        moves = _load_moves(conn, group["id"])
        totals = _bin_totals(moves)
        if totals[from_bin - 1] < qty:
            raise DomainError(
                409, "insufficient_bin_sheets",
                "调拨数量不能超过当时箱内张数",
                {"bin": from_bin, "available": totals[from_bin - 1],
                 "attempted": qty},
            )
        seq = _next_seq(conn, group["id"])
        conn.execute(
            "INSERT INTO mix_moves(group_id, seq, kind, from_bin, to_bin, "
            "quantity, created_at) VALUES (?, ?, 'transfer', ?, ?, ?, ?)",
            (group["id"], seq, from_bin, to_bin, qty, now_iso()),
        )
    return get_group(conn, group_code)


# --------------------------------------------------------------------- 取纸
def withdraw(conn, group_code: str, payload):
    """从指定箱取一张：扣数 + 新印纸登记 + 关联，同一事务完成。"""
    body = require_object(payload)
    bin_no = _bin_no(body.get("bin"))
    sheet_code = require_text(body.get("sheet"), "sheet", max_len=60)
    work_code = require_text(body.get("work"), "work", max_len=40)
    cells = require_int(body.get("cells"), "cells", 1, MAX_CELLS)
    with write_tx(conn):
        group = _group_row(conn, group_code)
        moves = _load_moves(conn, group["id"])
        totals = _bin_totals(moves)
        if totals[bin_no - 1] < 1:
            raise DomainError(
                409, "insufficient_bin_sheets",
                "该料箱当时没有纸可取",
                {"bin": bin_no, "available": 0},
            )
        work = conn.execute(
            "SELECT code FROM works WHERE code = ?", (work_code,)
        ).fetchone()
        if work is None:
            raise DomainError(404, "not_found", f"作品 {work_code} 不存在")
        if conn.execute(
            "SELECT 1 FROM sheets WHERE code = ?", (sheet_code,)
        ).fetchone():
            raise DomainError(
                409, "sheet_exists", f"纸张编号 {sheet_code} 已登记"
            )
        stamp = now_iso()
        sheet_id = conn.execute(
            "INSERT INTO sheets(code, work_code, cells, created_at) "
            "VALUES (?, ?, ?, ?)",
            (sheet_code, work_code, cells, stamp),
        ).lastrowid
        seq = _next_seq(conn, group["id"])
        move_id = conn.execute(
            "INSERT INTO mix_moves(group_id, seq, kind, bin_no, quantity, "
            "sheet_id, created_at) VALUES (?, ?, 'withdraw', ?, 1, ?, ?)",
            (group["id"], seq, bin_no, sheet_id, stamp),
        ).lastrowid
        conn.execute(
            "INSERT INTO mix_sheet_links(sheet_id, group_id, move_id) "
            "VALUES (?, ?, ?)",
            (sheet_id, group["id"], move_id),
        )
    return get_group(conn, group_code)


# --------------------------------------------------------------------- 批码确认
def confirm_lot(conn, payload):
    body = require_object(payload)
    sheet_code = require_text(body.get("sheet"), "sheet", max_len=60)
    lot = require_text(body.get("lot_code"), "lot_code", max_len=60)
    with write_tx(conn):
        sheet = conn.execute(
            "SELECT * FROM sheets WHERE code = ?", (sheet_code,)
        ).fetchone()
        if sheet is None:
            raise DomainError(404, "not_found", f"纸张 {sheet_code} 不存在")
        link = conn.execute(
            "SELECT * FROM mix_sheet_links WHERE sheet_id = ?", (sheet["id"],)
        ).fetchone()
        if link is None:
            raise DomainError(
                409, "no_mix_record",
                "该纸没有混放取纸记录，不能补录混放批码",
                {"sheet": sheet_code},
            )
        existing = conn.execute(
            "SELECT lot_code FROM mix_confirmations WHERE sheet_id = ?",
            (sheet["id"],),
        ).fetchone()
        if existing is not None:
            if existing["lot_code"] == lot:
                # 同号确认重放：原判定不变，幂等返回。
                return sheet_origin(conn, sheet_code)
            raise DomainError(
                409, "confirmation_infeasible",
                "该纸已确认另一批号，两次确认互相矛盾，拒收新确认",
                {"sheet": sheet_code, "confirmed_lot": existing["lot_code"],
                 "attempted": lot},
            )

        moves = _load_moves(conn, link["group_id"])
        confirmations = _load_confirmations(conn)
        trial = dict(confirmations)
        trial[sheet_code] = lot
        result = mixflow.analyze(moves, trial)
        if not result["feasible"]:
            raise DomainError(
                409, "confirmation_infeasible",
                "新确认与既有流转和确认合起来无解，拒收并保留原判定",
                {"sheet": sheet_code, "attempted": lot,
                 "conflicts": result["conflicts"]},
            )
        conn.execute(
            "INSERT INTO mix_confirmations(sheet_id, lot_code, created_at) "
            "VALUES (?, ?, ?)",
            (sheet["id"], lot, now_iso()),
        )
    return sheet_origin(conn, sheet_code)


def sheet_origin(conn, sheet_code: str):
    sheet = conn.execute(
        "SELECT * FROM sheets WHERE code = ?", (sheet_code,)
    ).fetchone()
    if sheet is None:
        raise DomainError(404, "not_found", f"纸张 {sheet_code} 不存在")
    link = conn.execute(
        "SELECT * FROM mix_sheet_links WHERE sheet_id = ?", (sheet["id"],)
    ).fetchone()
    if link is None:
        # 明确没有混放记录的旧印张：按原业务使用，不补历史批号。
        delivered = conn.execute(
            "SELECT 1 FROM job_sheets WHERE sheet_id = ? AND delivered = 1 LIMIT 1",
            (sheet["id"],),
        ).fetchone() is not None
        return {
            "sheet": sheet_code,
            "work": sheet["work_code"],
            "mix_record": False,
            "possible_lots": [],
            "confirmed_lot": None,
            "frozen_possible_lots": [],
            "delivery_blocked": False,
            "delivered": delivered,
        }
    analysis = analyze_group(conn, link["group_id"])
    possible = set()
    for w in analysis["withdrawals"]:
        if w["sheet_code"] == sheet_code:
            possible = set(w["possible_lots"])
            break
    confirmed = conn.execute(
        "SELECT lot_code FROM mix_confirmations WHERE sheet_id = ?",
        (sheet["id"],),
    ).fetchone()
    frozen = _frozen_lots(conn)
    delivered = conn.execute(
        "SELECT 1 FROM job_sheets WHERE sheet_id = ? AND delivered = 1 LIMIT 1",
        (sheet["id"],),
    ).fetchone() is not None
    group = conn.execute(
        "SELECT code FROM mix_groups WHERE id = ?", (link["group_id"],)
    ).fetchone()
    return {
        "sheet": sheet_code,
        "work": sheet["work_code"],
        "mix_record": True,
        "mix_group": group["code"],
        "possible_lots": sorted(possible),
        "confirmed_lot": confirmed["lot_code"] if confirmed else None,
        "frozen_possible_lots": sorted(possible & frozen),
        "delivery_blocked": bool(possible & frozen),
        "delivered": delivered,
    }


def ensure_delivery_allowed(conn, sheet_id: int) -> None:
    """现有交付入口的混放冻结闸门；无混放记录的纸直接放行。"""
    link = conn.execute(
        "SELECT group_id FROM mix_sheet_links WHERE sheet_id = ?", (sheet_id,)
    ).fetchone()
    if link is None:
        return
    analysis = analyze_group(conn, link["group_id"])
    sheet = conn.execute(
        "SELECT code FROM sheets WHERE id = ?", (sheet_id,)
    ).fetchone()
    possible = set()
    for w in analysis["withdrawals"]:
        if w["sheet_code"] == sheet["code"]:
            possible = set(w["possible_lots"])
            break
    frozen = _frozen_lots(conn)
    blocked = sorted(possible & frozen)
    if blocked:
        raise DomainError(
            409, "delivery_quarantined",
            "该印张仍有处于冻结状态的可能来源批次，暂缓交付",
            {"sheet": sheet["code"], "frozen_possible_lots": blocked,
             "possible_lots": sorted(possible)},
        )


# --------------------------------------------------------------------- 批号冻结
def _set_lot(conn, lot: str, freeze: bool):
    stamp = now_iso()
    row = conn.execute("SELECT * FROM mix_lots WHERE code = ?", (lot,)).fetchone()
    action = "freeze" if freeze else "unfreeze"
    if freeze:
        if row is not None and row["status"] == "frozen":
            raise DomainError(
                409, "lot_already_frozen", f"批次 {lot} 已处于冻结状态"
            )
        if row is None:
            conn.execute(
                "INSERT INTO mix_lots(code, status, frozen_at, updated_at) "
                "VALUES (?, 'frozen', ?, ?)",
                (lot, stamp, stamp),
            )
        else:
            conn.execute(
                "UPDATE mix_lots SET status = 'frozen', frozen_at = ?, "
                "unfrozen_at = NULL, updated_at = ? WHERE code = ?",
                (stamp, stamp, lot),
            )
    else:
        if row is None or row["status"] != "frozen":
            raise DomainError(
                409, "lot_not_frozen", f"批次 {lot} 未处于冻结状态，不能解冻"
            )
        conn.execute(
            "UPDATE mix_lots SET status = 'active', unfrozen_at = ?, "
            "updated_at = ? WHERE code = ?",
            (stamp, stamp, lot),
        )
    conn.execute(
        "INSERT INTO mix_lot_events(lot_code, action, created_at) "
        "VALUES (?, ?, ?)",
        (lot, action, stamp),
    )


def freeze_lot(conn, lot_code: str):
    lot = require_text(lot_code, "lot_code", max_len=60)
    with write_tx(conn):
        _set_lot(conn, lot, True)
    return get_lot(conn, lot)


def unfreeze_lot(conn, lot_code: str):
    lot = require_text(lot_code, "lot_code", max_len=60)
    with write_tx(conn):
        _set_lot(conn, lot, False)
    return get_lot(conn, lot)


def get_lot(conn, lot: str):
    row = conn.execute("SELECT * FROM mix_lots WHERE code = ?", (lot,)).fetchone()
    if row is None:
        raise DomainError(404, "not_found", f"批次 {lot} 不存在")
    events = conn.execute(
        "SELECT action, created_at FROM mix_lot_events WHERE lot_code = ? "
        "ORDER BY id",
        (lot,),
    ).fetchall()
    return {
        "lot_code": row["code"],
        "status": row["status"],
        "frozen_at": row["frozen_at"],
        "unfrozen_at": row["unfrozen_at"],
        "updated_at": row["updated_at"],
        "events": [{"action": e["action"], "at": e["created_at"]} for e in events],
    }


def list_lots(conn):
    rows = conn.execute("SELECT code FROM mix_lots ORDER BY code").fetchall()
    return {"lots": [get_lot(conn, r["code"]) for r in rows]}


# --------------------------------------------------------------------- 召回名单
def recall_list(conn):
    """当前需要追回的已交付印张：已交付且可能来源与冻结批次有交集。"""
    frozen = _frozen_lots(conn)
    groups = conn.execute("SELECT id, code FROM mix_groups ORDER BY id").fetchall()
    items = []
    for g in groups:
        analysis = analyze_group(conn, g["id"])
        possible_by_sheet = {
            w["sheet_code"]: set(w["possible_lots"])
            for w in analysis["withdrawals"]
        }
        links = conn.execute(
            "SELECT s.id AS sheet_id, s.code AS code "
            "FROM mix_sheet_links l JOIN sheets s ON s.id = l.sheet_id "
            "WHERE l.group_id = ?",
            (g["id"],),
        ).fetchall()
        for link in links:
            code = link["code"]
            delivery = conn.execute(
                "SELECT js.delivered_at, j.id AS job_id, j.version_id, v.seq AS seq "
                "FROM job_sheets js JOIN jobs j ON j.id = js.job_id "
                "JOIN versions v ON v.id = j.version_id "
                "WHERE js.sheet_id = ? AND js.delivered = 1 "
                "ORDER BY js.job_id DESC LIMIT 1",
                (link["sheet_id"],),
            ).fetchone()
            if delivery is None:
                continue
            possible = possible_by_sheet.get(code, set())
            involved = sorted(possible & frozen)
            if not involved:
                continue
            items.append({
                "sheet": code,
                "mix_group": g["code"],
                "possible_lots": sorted(possible),
                "frozen_lots": involved,
                "last_delivery": {
                    "job_id": delivery["job_id"],
                    "version_id": delivery["version_id"],
                    "version_seq": delivery["seq"],
                    "delivered_at": delivery["delivered_at"],
                },
            })
    items.sort(key=lambda x: x["sheet"])
    return {"recalls": items, "frozen_lots": sorted(frozen)}
