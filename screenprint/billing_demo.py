"""合印结算端到端演示：已缴款场次更正归属后的账单保留与欠费迁移。

运行：

    python3 -m screenprint.billing_demo

只用标准库与临时 SQLite 文件，不起网络端口；全部操作走与 HTTP 服务完全相同
的 service 层，所以演示到的规则就是线上规则。结束后临时库自动删除。
"""

from __future__ import annotations

import json
import os
import tempfile

from . import service, settlement
from .domain import DomainError
from .storage import connect, init_db


def _line(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False)


def _totals(bill: dict) -> dict:
    return {c["club"]: c["total"] for c in bill["clubs"]}


def main() -> int:
    tmp = tempfile.TemporaryDirectory(prefix="billing-demo-")
    db_path = os.path.join(tmp.name, "shop.sqlite3")
    init_db(db_path)
    conn = connect(db_path)
    try:
        _line("1. 既有报印链路：作品 CARD、两网版核准、三张纸各印两道")
        service.create_work(conn, "CARD", {"code": "CARD", "title": "贺卡"})
        version = service.create_version(conn, "CARD", {
            "cells": 2,
            "screens": [
                {"color": 100, "cells": [0, 1]},
                {"color": 200, "cells": [0]},
            ],
        })
        vid = version["id"]
        service.approve_version(conn, vid)
        for code in ("S1", "S2", "S3"):
            service.register_sheet(
                conn, code, {"code": code, "work": "CARD", "cells": 2}, "CARD")
        job = service.create_job(conn, vid, {"sheets": ["S1", "S2", "S3"]})
        scans = []
        n = 0
        for sheet in ("S1", "S2", "S3"):
            for seq in (1, 2):
                n += 1
                scan = f"SC-{n:03d}"
                service.report_print(
                    conn, job["id"],
                    {"sheet": sheet, "seq": seq, "scan_id": scan})
                scans.append(scan)
        print("已成功报印的扫描号：", scans)
        print("（奇数号走网版 v%d#s0，偶数号走 v%d#s1）" % (vid, vid))

        _line("2. 登记三个社团")
        for code, name in (("PHO", "摄影社"), ("CAL", "书法社"), ("GO", "围棋社")):
            status, club = settlement.create_club(
                conn, {"code": code, "name": name, "request_id": f"club-{code}"})
            print(f"  [{status}] {club['code']} {club['name']}")

        _line("3. 班组交班提交合印场次（开版费/单价均为整数分，允许为零）")
        entries = [
            {"scan_id": "SC-001", "club": "PHO"},
            {"scan_id": "SC-003", "club": "PHO"},
            {"scan_id": "SC-005", "club": "CAL"},
            {"scan_id": "SC-002", "club": "PHO"},
            {"scan_id": "SC-004", "club": "GO"},
            {"scan_id": "SC-006", "club": "GO"},
        ]
        rates = [
            {"version_id": vid, "screen_index": 0, "setup_fee": 100, "unit_price": 10},
            {"version_id": vid, "screen_index": 1, "setup_fee": 30, "unit_price": 7},
        ]
        status, session = settlement.create_session(conn, {
            "request_id": "shift-1", "note": "夜班合印",
            "entries": entries, "rates": rates,
        })
        sid = session["id"]
        print(f"  [{status}] 场次 #{sid} 已建（open），扫描号全局唯一，未交付印张也可结算")

        _line("4. 关账：立即签出逐网版 + 逐社团原始账单（第 1 版，永久保留）")
        status, closed = settlement.close_session(conn, sid, {"request_id": "close-1"})
        bill_v1 = closed["bill"]
        print(_json({
            "grand_total": bill_v1["grand_total"],
            "screens": [
                {"screen_key": s["screen_key"], "setup_fee": s["setup_fee"],
                 "unit_price": s["unit_price"], "total_presses": s["total_presses"],
                 "clubs": s["clubs"]}
                for s in bill_v1["screens"]
            ],
            "club_totals": _totals(bill_v1),
        }))
        pho_due = _totals(bill_v1)["PHO"]

        _line("5. 柜台按原始账单向摄影社 PHO 收款，PHO 当场结清")
        status, payment = settlement.register_payment(conn, "PHO", {
            "request_id": "pay-pho-1", "amount": pho_due, "note": "夜班账单"})
        pay_receipt = payment["receipt"]
        print(f"  [{status}] 回执 {pay_receipt['receipt_no']} "
              f"社团={pay_receipt['club']} 金额={pay_receipt['amount']} "
              f"结果={pay_receipt['status']}")
        print("  PHO 往来：", _json(payment["account"]))

        _line("6. 事后发现 SC-001 挂错社团，应为 GO：办理一笔归属更正")
        status, correction = settlement.correct_session(conn, sid, {
            "request_id": "fix-1",
            "changes": [{"scan_id": "SC-001", "club": "GO"}],
        })
        print("  改动扫描：", _json(correction["changed_scans"]))
        print("  受影响网版：", correction["affected_screens"])
        print("  各社团相对更正前的金额变化：", _json(correction["club_deltas"]))

        _line("7. 原账单原样可查；当前账单为第 2 版，总额守恒")
        kept = settlement.get_bill(conn, sid, 1)
        current = settlement.get_bill(conn, sid)
        print("  原始第 1 版社团合计：", _totals(kept))
        print("  当前第 %d 版社团合计：" % current["bill_version"], _totals(current))
        print("  两版总额：", kept["grand_total"], "->", current["grand_total"])

        _line("8. 欠费迁移：钱留在 PHO 变成可退余额，GO 承接欠费")
        pho = settlement.get_club_account(conn, "PHO")
        go = settlement.get_club_account(conn, "GO")
        print("  PHO 往来：", _json(pho))
        print("  GO  往来：", _json(go))

        _line("9. 回执保留原社团、金额与办理结果；退款受可退余额约束")
        receipt = settlement.get_receipt(conn, pay_receipt["receipt_no"])
        print("  原缴款回执：", _json(receipt))
        status, refund_ok = settlement.register_refund(conn, "PHO", {
            "request_id": "ref-pho-1", "amount": pho["refundable_balance"]})
        print(f"  全额退款 [{status}] accepted={refund_ok['accepted']} "
              f"回执={refund_ok['receipt']['receipt_no']}")
        status, refund_bad = settlement.register_refund(conn, "PHO", {
            "request_id": "ref-pho-2", "amount": 1})
        print(f"  余额清零后再退 [{status}] accepted={refund_bad['accepted']} "
              f"结果={refund_bad['receipt']['status']} "
              f"原因={refund_bad['receipt']['reject_code']}")

        _line("10. 同一扫描可再次纠正，按前一次已办妥归属（GO）接着算")
        status, again = settlement.correct_session(conn, sid, {
            "request_id": "fix-2",
            "changes": [{"scan_id": "SC-001", "club": "CAL"}],
        })
        print("  改动扫描：", again["changed_scans"])
        view = settlement.get_session(conn, sid)
        print("  场账单版本历史：", view["bill_versions"], " 当前版本：", view["bill_version"])

        _line("11. 幂等：同号重放查回原办理结果，换内容则拒绝")
        status, replay = settlement.close_session(conn, sid, {"request_id": "close-1"})
        print("  重放关账请求号 close-1 ->", status,
              "（原账单 grand_total =", replay["bill"]["grand_total"], "）")
        try:
            settlement.register_payment(
                conn, "PHO", {"request_id": "pay-pho-1", "amount": 1})
        except DomainError as exc:
            print("  同号换内容 ->", exc.status, exc.code)

        _line("12. 关账校验：未知扫描 / 重复入账 / 费率不覆盖，整场不得关账")
        # 再造一道全新报印用于费率不覆盖演示
        service.register_sheet(
            conn, "S4", {"code": "S4", "work": "CARD", "cells": 2}, "CARD")
        job2 = service.create_job(conn, vid, {"sheets": ["S4"]})
        service.report_print(conn, job2["id"],
                             {"sheet": "S4", "seq": 1, "scan_id": "SC-009"})
        for label, payload in (
            ("未知扫描", {
                "request_id": "bad-1",
                "entries": [{"scan_id": "GHOST", "club": "PHO"}],
                "rates": [{"version_id": vid, "screen_index": 0,
                           "setup_fee": 1, "unit_price": 1}]}),
            ("重复入账（SC-001 已在第 1 场）", {
                "request_id": "bad-2",
                "entries": [{"scan_id": "SC-001", "club": "PHO"}],
                "rates": [{"version_id": vid, "screen_index": 0,
                           "setup_fee": 1, "unit_price": 1}]}),
            ("费率不能覆盖本场实刷（SC-009 走网版0 却只报网版1 费率）", {
                "request_id": "bad-3",
                "entries": [{"scan_id": "SC-009", "club": "PHO"}],
                "rates": [{"version_id": vid, "screen_index": 1,
                           "setup_fee": 1, "unit_price": 1}]}),
        ):
            status, result = settlement.create_session(conn, payload)
            if status >= 400:
                reasons = [p["reason"] for p in
                           result["error"]["details"]["problems"]]
                print(f"  {label} -> {status} {result['error']['code']} {reasons}")
            else:  # pragma: no cover - 演示中不应发生
                print(f"  {label} -> 意外被接受 {result}")

        print()
        print("演示完成。数据库：", db_path)
        return 0
    finally:
        conn.close()
        tmp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
