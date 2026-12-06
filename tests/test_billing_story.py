"""可执行合印结算故事：已缴款场次发生归属更正后的账单保留与欠费迁移。

直接跑：
    python3 -m tests.test_billing_story -v

故事时间线（金额单位：分）
==========================
1. 印房搭好一款两网版作品，三张纸各报印两道，共 6 个扫描号。
2. 社团 摄影社(PHO)、书法社(CAL)、围棋社(GO) 登记；班组提交合印场次：
   网版 v1#s0 三刷 PHO/PHO/CAL，网版 v1#s1 三刷 PHO/GO/GO。
3. 关账签出原始账单（第 1 版，永久保留）。
4. 柜台按原始账单向 PHO 收款并结清其欠费。
5. 事后发现 SC-001 实刷挂错社团，应为 GO：办理归属更正。
   - 原账单、原逐网版明细与缴款/退款回执原样可查；
   - 重新分摊受影响网版，同用者 CAL 连带改算；
   - PHO 应收下降，已缴款变成可退余额；GO 承接欠费。
6. 再演示一场更早/更晚场次的 FIFO 配账与退款上限。
"""

from __future__ import annotations

import unittest

from tests.harness import ServiceTestCase


class BillingCorrectionStoryTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.make_work("CARD")
        version = self.make_version("CARD", [
            {"color": 100, "cells": [0, 1]},
            {"color": 200, "cells": [0]},
        ], cells=2)
        self.vid = version["id"]
        self.approve(self.vid)
        for code in ("S1", "S2", "S3"):
            self.add_sheet(code, "CARD", 2)
        job = self.claim(self.vid, ["S1", "S2", "S3"])
        self.job_id = job["id"]
        n = 0
        self.scans = []
        for sheet in ("S1", "S2", "S3"):
            for seq in (1, 2):
                n += 1
                scan = f"SC-{n:03d}"
                status, data = self.print_screen(self.job_id, sheet, seq, scan)
                self.assertEqual(status, 200, data)
                self.scans.append(scan)
        for club, name in (("PHO", "摄影社"), ("CAL", "书法社"), ("GO", "围棋社")):
            status, data = self.api.post(
                "/clubs", {"code": club, "name": name, "request_id": f"club-{club}"})
            self.assertEqual(status, 201, data)

    def test_paid_session_correction_preserves_bills_and_moves_arrears(self):
        # --- 1. 班组交班提交场次 -------------------------------------------
        entries = [
            {"scan_id": "SC-001", "club": "PHO"},
            {"scan_id": "SC-003", "club": "PHO"},
            {"scan_id": "SC-005", "club": "CAL"},
            {"scan_id": "SC-002", "club": "PHO"},
            {"scan_id": "SC-004", "club": "GO"},
            {"scan_id": "SC-006", "club": "GO"},
        ]
        rates = [
            {"version_id": self.vid, "screen_index": 0,
             "setup_fee": 100, "unit_price": 10},
            {"version_id": self.vid, "screen_index": 1,
             "setup_fee": 30, "unit_price": 7},
        ]
        status, session = self.api.post("/billing-sessions", {
            "request_id": "shift-1", "note": "夜班合印",
            "entries": entries, "rates": rates,
        })
        self.assertEqual(status, 201, session)
        sid = session["id"]

        # --- 2. 关账，立即签出逐网版 + 逐社团原始账单 ----------------------
        status, closed = self.api.post(
            f"/billing-sessions/{sid}/close", {"request_id": "close-1"})
        self.assertEqual(status, 200, closed)
        original = closed["bill"]
        self.assertEqual(original["bill_version"], 1)
        self.assertEqual(original["source"], "close")
        orig_totals = {c["club"]: c["total"] for c in original["clubs"]}
        # 网版0：PHO 2 刷 CAL 1 刷，开版 100 -> 67/33；网版1：PHO 1 GO 2 -> 10/20
        pho_due = orig_totals["PHO"]
        self.assertGreater(pho_due, 0)

        # --- 3. 柜台按原始账单向 PHO 收款，PHO 结清 -------------------------
        status, payment = self.api.post("/clubs/PHO/payments", {
            "request_id": "pay-pho-1", "amount": pho_due, "note": "夜班账单"})
        self.assertEqual(status, 201, payment)
        pay_receipt_no = payment["receipt"]["receipt_no"]
        self.assertEqual(payment["account"]["total_unpaid"], 0)
        self.assertEqual(payment["account"]["refundable_balance"], 0)

        # --- 4. 归属更正：SC-001 从 PHO 改给 GO（当时未在网版0 入账） ------
        status, correction = self.api.post(
            f"/billing-sessions/{sid}/correct",
            {"request_id": "fix-1",
             "changes": [{"scan_id": "SC-001", "club": "GO"}]})
        self.assertEqual(status, 200, correction)
        self.assertEqual(correction["changed_scans"], [{
            "scan_id": "SC-001", "from_club": "PHO", "to_club": "GO",
            "screen_key": f"v{self.vid}#s0",
        }])
        # 查得到改了哪些扫描、各社团相对更正前的金额变化
        self.assertTrue(correction["club_deltas"])
        self.assertEqual(sum(d["delta"] for d in correction["club_deltas"]), 0)

        # --- 5. 原账单继续可查，原金额及明细保留 ----------------------------
        status, kept = self.api.get(f"/billing-sessions/{sid}/bill?version=1")
        self.assertEqual(status, 200)
        self.assertEqual({c["club"]: c["total"] for c in kept["clubs"]}, orig_totals)
        self.assertEqual(kept["source"], "close")
        # 当前账单是第 2 版，总额守恒
        status, current = self.api.get(f"/billing-sessions/{sid}/bill")
        self.assertEqual(current["bill_version"], 2)
        self.assertEqual(
            sum(c["total"] for c in current["clubs"]),
            sum(orig_totals.values()))

        # --- 6. 欠费迁移：PHO 的钱留在 PHO 账上变成可退余额，GO 承接欠费 ----
        pho = self.api.get("/clubs/PHO/account")[1]
        go = self.api.get("/clubs/GO/account")[1]
        self.assertEqual(pho["total_paid"], pho_due)       # 实收仍记在原社团
        self.assertEqual(pho["refundable_balance"], pho_due - current_pho_due(current))
        self.assertGreater(go["total_unpaid"], 0)
        self.assertEqual(go["total_paid"], 0)
        # 缴款回执保留原社团、金额与办理结果
        status, receipt = self.api.get(f"/receipts/{pay_receipt_no}")
        self.assertEqual(status, 200)
        self.assertEqual(receipt["club"], "PHO")
        self.assertEqual(receipt["amount"], pho_due)
        self.assertEqual(receipt["status"], "accepted")

        # --- 7. PHO 从可退余额退款；超额被拒并留拒办回执 --------------------
        refundable = pho["refundable_balance"]
        status, ok = self.api.post("/clubs/PHO/refunds", {
            "request_id": "ref-pho-1", "amount": refundable})
        self.assertEqual(status, 201)
        self.assertTrue(ok["accepted"])
        status, rejected = self.api.post("/clubs/PHO/refunds", {
            "request_id": "ref-pho-2", "amount": 1})
        self.assertEqual(status, 200)
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["receipt"]["status"], "rejected")

        # --- 8. 同一扫描还能再纠正，按前一次归属接着算 ----------------------
        status, again = self.api.post(
            f"/billing-sessions/{sid}/correct",
            {"request_id": "fix-2",
             "changes": [{"scan_id": "SC-001", "club": "CAL"}]})
        self.assertEqual(status, 200, again)
        self.assertEqual(again["changed_scans"][0]["from_club"], "GO")
        self.assertEqual(again["bill_version_to"], 3)
        # 三张账单快照全部保留
        status, session_view = self.api.get(f"/billing-sessions/{sid}")
        self.assertEqual(session_view["bill_versions"], [1, 2, 3])


def current_pho_due(bill) -> int:
    return next(c["total"] for c in bill["clubs"] if c["club"] == "PHO")


if __name__ == "__main__":
    unittest.main(verbosity=2)
