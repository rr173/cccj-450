"""合印结算 HTTP 端到端测试：建场关账、更正、缴款退款、幂等与并发。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from screenprint.server import build_server

from tests.harness import ApiClient, ServiceTestCase


class BillingFixture(ServiceTestCase):
    """搭好一个两版网版、若干已报印扫描、三个社团的印房。"""

    def setUp(self):
        super().setUp()
        self.make_work("W")
        version = self.make_version("W", [
            {"color": 100, "cells": [0, 1]},
            {"color": 200, "cells": [0]},
        ], cells=2)
        self.version_id = version["id"]
        self.approve(self.version_id)
        for code in ("S1", "S2", "S3"):
            self.add_sheet(code, "W", 2)
        job = self.claim(self.version_id, ["S1", "S2", "S3"])
        self.job_id = job["id"]
        self.scans = []
        n = 0
        for sheet in ("S1", "S2", "S3"):
            for seq in (1, 2):
                n += 1
                scan = f"SC-{n:03d}"
                status, data = self.print_screen(self.job_id, sheet, seq, scan)
                self.assertEqual(status, 200, data)
                self.scans.append(scan)
        # 扫描与网版位置：奇数 SCAN 走 seq1 -> screen 0；偶数走 seq2 -> screen 1
        self.screen0_scans = self.scans[0::2]   # SC-001/003/005
        self.screen1_scans = self.scans[1::2]   # SC-002/004/006
        for club in ("CLUB-A", "CLUB-B", "CLUB-C"):
            status, data = self.api.post("/clubs",
                                         {"code": club, "request_id": f"club-{club}"})
            self.assertEqual(status, 201, data)

    def rate(self, screen_index, setup_fee, unit_price, version_id=None):
        return {"version_id": version_id or self.version_id,
                "screen_index": screen_index,
                "setup_fee": setup_fee, "unit_price": unit_price}

    def create_session(self, entries, rates, request_id="req-session", note=None,
                       expect=201):
        body = {"request_id": request_id, "entries": entries, "rates": rates}
        if note is not None:
            body["note"] = note
        status, data = self.api.post("/billing-sessions", body)
        self.assertEqual(status, expect, data)
        return data

    def close(self, session_id, request_id, expect=200):
        return self.api.post(f"/billing-sessions/{session_id}/close",
                             {"request_id": request_id})

    def correct(self, session_id, changes, request_id, expect=200):
        return self.api.post(f"/billing-sessions/{session_id}/correct",
                             {"request_id": request_id, "changes": changes})


class SessionCloseTests(BillingFixture):
    def test_close_issues_screen_and_club_bills(self):
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-003", "club": "CLUB-A"},
            {"scan_id": "SC-005", "club": "CLUB-B"},
            {"scan_id": "SC-002", "club": "CLUB-A"},
            {"scan_id": "SC-004", "club": "CLUB-C"},
            {"scan_id": "SC-006", "club": "CLUB-C"},
        ]
        rates = [self.rate(0, 100, 10), self.rate(1, 30, 7)]
        sid = self.create_session(entries, rates, "r1")["id"]
        status, data = self.close(sid, "r2")
        self.assertEqual(status, 200, data)
        bill = data["bill"]
        self.assertEqual(bill["bill_version"], 1)
        self.assertEqual(bill["source"], "close")
        # 网版0：3 刷，开版 100 按 A2:B1 -> A 67 B 33；单价各 10
        s0 = next(s for s in bill["screens"] if s["screen_index"] == 0)
        rows = {c["club"]: c for c in s0["clubs"]}
        self.assertEqual(rows["CLUB-A"]["setup_share"], 67)
        self.assertEqual(rows["CLUB-A"]["press_charge"], 20)
        self.assertEqual(rows["CLUB-B"]["setup_share"], 33)
        self.assertEqual(rows["CLUB-B"]["press_charge"], 10)
        self.assertEqual(s0["total"], 130)
        # 网版1：A1 C2，开版 30 -> A 10 C 20
        s1 = next(s for s in bill["screens"] if s["screen_index"] == 1)
        rows1 = {c["club"]: c for c in s1["clubs"]}
        self.assertEqual(rows1["CLUB-A"]["setup_share"], 10)
        self.assertEqual(rows1["CLUB-C"]["setup_share"], 20)
        # 社团合计
        totals = {c["club"]: c["total"] for c in bill["clubs"]}
        # A: (67+20) + (10+7) = 104；B: 33+10 = 43；C: (20+14) = 34
        self.assertEqual(totals, {"CLUB-A": 104, "CLUB-B": 43, "CLUB-C": 34})
        self.assertEqual(bill["grand_total"], 181)
        # 关账后场次状态
        status, session = self.api.get(f"/billing-sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(session["status"], "closed")
        self.assertEqual(session["bill_versions"], [1])

    def test_zero_fees_bill_zero(self):
        entries = [{"scan_id": s, "club": "CLUB-A"} for s in self.screen0_scans]
        sid = self.create_session(entries, [self.rate(0, 0, 0)], "r1")["id"]
        status, data = self.close(sid, "r2")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["bill"]["grand_total"], 0)

    def test_unknown_scan_blocks_close_and_creates_nothing_settled(self):
        entries = [{"scan_id": "GHOST", "club": "CLUB-A"}]
        data = self.create_session(entries, [self.rate(0, 1, 1)], "r1", expect=409)
        problems = data["error"]["details"]["problems"]
        self.assertIn({"scan_id": "GHOST", "reason": "unknown_scan"}, problems)
        # 没有任何场次落库
        status, listing = self.api.get("/billing-sessions")
        self.assertEqual(listing["sessions"], [])

    def test_duplicate_scan_across_sessions_rejected(self):
        entries = [{"scan_id": "SC-001", "club": "CLUB-A"}]
        sid = self.create_session(entries, [self.rate(0, 1, 1)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)
        # 同一扫描进第二个场次：整场拒绝
        data = self.create_session(entries, [self.rate(0, 1, 1)], "r3", expect=409)
        reasons = [p["reason"] for p in data["error"]["details"]["problems"]]
        self.assertIn("scan_already_settled", reasons)

    def test_rate_must_cover_every_screen_used(self):
        # SC-002 走网版1，但只报了网版0 的费率
        entries = [{"scan_id": "SC-002", "club": "CLUB-A"}]
        data = self.create_session(entries, [self.rate(0, 1, 1)], "r1", expect=409)
        reasons = {(p.get("version_id"), p.get("screen_index")): p["reason"]
                   for p in data["error"]["details"]["problems"]}
        self.assertEqual(reasons[(self.version_id, 1)], "rate_missing")
        self.assertEqual(reasons[(self.version_id, 0)], "rate_unused")

    def test_unknown_club_rejected(self):
        entries = [{"scan_id": "SC-001", "club": "NO-SUCH-CLUB"}]
        data = self.create_session(entries, [self.rate(0, 1, 1)], "r1", expect=409)
        problems = data["error"]["details"]["problems"]
        self.assertTrue(any(p.get("reason") == "unknown_club" for p in problems))

    def test_double_close_is_idempotent_and_rejected_when_reopened_logic(self):
        sid = self.create_session(
            [{"scan_id": "SC-001", "club": "CLUB-A"}], [self.rate(0, 1, 1)], "r1"
        )["id"]
        first_status, first = self.close(sid, "r2")
        self.assertEqual(first_status, 200)
        # 同号重放：原结果
        replay_status, replay = self.close(sid, "r2")
        self.assertEqual(replay_status, 200)
        self.assertEqual(replay["bill"]["grand_total"], first["bill"]["grand_total"])
        # 新请求号重复关账：业务冲突，且同样被幂等层记住
        again_status, again = self.close(sid, "r3")
        self.assertEqual(again_status, 409)
        self.assertEqual(again["error"]["code"], "session_already_closed")
        again_replay_status, again_replay = self.close(sid, "r3")
        self.assertEqual(again_replay_status, 409)
        self.assertEqual(again_replay["error"]["code"], "session_already_closed")

    def test_open_session_visible_in_listing_without_bill(self):
        sid = self.create_session(
            [{"scan_id": "SC-001", "club": "CLUB-A"}], [self.rate(0, 1, 1)], "r1"
        )["id"]
        status, data = self.api.get("/billing-sessions?status=open")
        self.assertEqual(status, 200)
        self.assertEqual([s["id"] for s in data["sessions"]], [sid])
        self.assertNotIn("current_bill", data["sessions"][0])
        status, data = self.api.get("/billing-sessions?status=closed")
        self.assertEqual(data["sessions"], [])

    def test_request_id_required_and_conflict(self):
        body = {"entries": [{"scan_id": "SC-001", "club": "CLUB-A"}],
                "rates": [self.rate(0, 1, 1)]}
        status, data = self.api.post("/billing-sessions", body)
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "request_id_required")
        body["request_id"] = "r1"
        self.assertEqual(self.api.post("/billing-sessions", body)[0], 201)
        # 同号换内容
        body["note"] = "changed"
        status, data = self.api.post("/billing-sessions", body)
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "request_id_conflict")


class CorrectionTests(BillingFixture):
    def _closed_session(self):
        # 网版0：A/A/B 三刷；网版1：A/C/C 三刷。
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-003", "club": "CLUB-A"},
            {"scan_id": "SC-005", "club": "CLUB-B"},
            {"scan_id": "SC-002", "club": "CLUB-A"},
            {"scan_id": "SC-004", "club": "CLUB-C"},
            {"scan_id": "SC-006", "club": "CLUB-C"},
        ]
        rates = [self.rate(0, 100, 10), self.rate(1, 30, 7)]
        sid = self.create_session(entries, rates, "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)
        return sid

    def test_correction_reassigns_and_keeps_original_bill(self):
        sid = self._closed_session()
        # 先把网版0 的一刷 A->C，使网版0 变成 A/B/C 各一刷，再验证网版1
        # 上的更正会连带改算同用者。关账原始账单先取一份留底。
        status, original = self.api.get(f"/billing-sessions/{sid}/bill?version=1")
        self.assertEqual(status, 200)
        orig_totals = {c["club"]: c["total"] for c in original["clubs"]}
        self.assertEqual(self.correct(
            sid, [{"scan_id": "SC-001", "club": "CLUB-C"}], "r3")[0], 200)

        # 第二笔更正作用在网版1：原 A/C/C（1:2），把 SC-002 从 A 改给 B，
        # 变成 B/C/C（1:2）。开版费 30 在两个社团间 1:2 分摊恒为 10/20，
        # 这里改用能产生余数联动的校验：同用者 C 的单价/次数不变，但当
        # 网版上社团集合改变时，开版费按新集合重新分摊。
        status, before2 = self.api.get(f"/billing-sessions/{sid}/bill")
        s1_before = {c["club"]: c for c in next(
            s for s in before2["screens"] if s["screen_index"] == 1)["clubs"]}
        status, corr = self.correct(
            sid, [{"scan_id": "SC-002", "club": "CLUB-B"}], "r4")
        self.assertEqual(status, 200, corr)
        self.assertEqual(corr["bill_version_from"], 2)
        self.assertEqual(corr["bill_version_to"], 3)
        self.assertEqual(corr["changed_scans"], [{
            "scan_id": "SC-002", "from_club": "CLUB-A", "to_club": "CLUB-B",
            "screen_key": f"v{self.version_id}#s1",
        }])
        self.assertEqual(corr["affected_screens"], [f"v{self.version_id}#s1"])
        # 差额相对“更正前”（即第 2 版账单）：A 卸下自己在网版1 的整笔 17
        # 分账（-17），B 接下这一刷的开版分摊 10 与单价 7（+17），C 不变。
        delta_clubs = {d["club"]: d["delta"] for d in corr["club_deltas"]}
        self.assertEqual(sum(d["delta"] for d in corr["club_deltas"]), 0)
        self.assertEqual(delta_clubs["CLUB-A"], -17)
        self.assertEqual(delta_clubs["CLUB-B"], 17)
        # C 的逐刷费用不变（2 刷 × 7 + 开版 20 = 34），不出现在差额里
        self.assertNotIn("CLUB-C", delta_clubs)
        status, current = self.api.get(f"/billing-sessions/{sid}/bill")
        s1_after = {c["club"]: c for c in next(
            s for s in current["screens"] if s["screen_index"] == 1)["clubs"]}
        self.assertEqual(s1_before["CLUB-C"]["setup_share"],
                         s1_after["CLUB-C"]["setup_share"])
        # 网版1 改为 B:C = 1:2，开版 30 按 10/20 分摊
        self.assertEqual(s1_after["CLUB-B"]["setup_share"], 10)
        self.assertEqual(s1_after["CLUB-C"]["setup_share"], 20)

        # 原始账单（第 1 版）逐社团金额与明细原样保留
        status, again_original = self.api.get(f"/billing-sessions/{sid}/bill?version=1")
        self.assertEqual(
            {c["club"]: c["total"] for c in again_original["clubs"]}, orig_totals)
        self.assertEqual(again_original["source"], "close")
        # 当前账单是第 3 版，总额与原始账单守恒
        self.assertEqual(current["bill_version"], 3)
        self.assertEqual(current["source"], "correction")
        current_totals = {c["club"]: c["total"] for c in current["clubs"]}
        self.assertEqual(sum(current_totals.values()), sum(orig_totals.values()))
        # 两笔更正都可查
        status, listing = self.api.get(f"/billing-sessions/{sid}/corrections")
        self.assertEqual(status, 200)
        self.assertEqual([c["request_id"] for c in listing["corrections"]],
                         ["r3", "r4"])

    def test_repeated_correction_builds_on_previous_assignment(self):
        sid = self._closed_session()
        self.assertEqual(self.correct(
            sid, [{"scan_id": "SC-001", "club": "CLUB-C"}], "r3")[0], 200)
        # 再纠正同一扫描：前一次已办妥归属是 C，这次 C -> B
        status, corr = self.correct(
            sid, [{"scan_id": "SC-001", "club": "CLUB-B"}], "r4")
        self.assertEqual(status, 200, corr)
        self.assertEqual(corr["changed_scans"][0]["from_club"], "CLUB-C")
        self.assertEqual(corr["changed_scans"][0]["to_club"], "CLUB-B")
        self.assertEqual(corr["bill_version_to"], 3)
        status, session = self.api.get(f"/billing-sessions/{sid}")
        self.assertEqual(session["bill_version"], 3)
        self.assertEqual(session["bill_versions"], [1, 2, 3])

    def test_noop_correction_rejected(self):
        sid = self._closed_session()
        status, data = self.correct(
            sid, [{"scan_id": "SC-005", "club": "CLUB-B"}], "r3", expect=409)
        self.assertEqual(data["error"]["code"], "correction_noop")

    def test_zero_fee_correction_keeps_everything_at_zero(self):
        # 全场零费率：无论怎么更正，账单恒为零且仍正确记录归属变化。
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-003", "club": "CLUB-B"},
        ]
        sid = self.create_session(entries, [self.rate(0, 0, 0)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)
        status, corr = self.correct(
            sid, [{"scan_id": "SC-001", "club": "CLUB-B"}], "r3")
        self.assertEqual(status, 200, corr)
        bill = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        self.assertEqual(bill["grand_total"], 0)
        # B 现在两刷但金额为零，不出现在社团账单行里（总额为零的社团被聚合省略）
        for club in bill["clubs"]:
            self.assertEqual(club["total"], 0)
        # 归属变化本身仍完整记录
        self.assertEqual(corr["changed_scans"][0]["to_club"], "CLUB-B")

    def test_correction_can_drop_a_club_out_of_the_bill(self):
        # 把某社团在本场的全部实刷都改走后，它不再出现在当前账单，但历史账单保留。
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-005", "club": "CLUB-B"},
        ]
        sid = self.create_session(entries, [self.rate(0, 30, 10)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)
        original_clubs = {c["club"] for c in
                          self.api.get(f"/billing-sessions/{sid}/bill?version=1")[1]["clubs"]}
        self.assertEqual(original_clubs, {"CLUB-A", "CLUB-B"})
        status, corr = self.correct(
            sid, [{"scan_id": "SC-001", "club": "CLUB-B"}], "r3")
        self.assertEqual(status, 200, corr)
        current_clubs = {c["club"] for c in
                         self.api.get(f"/billing-sessions/{sid}/bill")[1]["clubs"]}
        self.assertEqual(current_clubs, {"CLUB-B"})
        # A 的差额是清零，仍可在更正记录里查到
        delta_clubs = {d["club"]: d for d in corr["club_deltas"]}
        self.assertEqual(delta_clubs["CLUB-A"]["after"], 0)
        # A 已不在任何场次有当前应收
        account = self.api.get("/clubs/CLUB-A/account")[1]
        self.assertEqual(account["current_receivable"], 0)
        self.assertEqual(account["sessions"], [])

    def test_correction_unknown_scan_and_club(self):
        sid = self._closed_session()
        status, data = self.correct(
            sid, [{"scan_id": "SC-002", "club": "NO-CLUB"}], "r3", expect=409)
        self.assertEqual(data["error"]["code"], "correction_rejected")
        # 不属于本场的扫描
        other_status, other = self.correct(
            sid, [{"scan_id": "SC-009", "club": "CLUB-A"}], "r4", expect=409)
        self.assertEqual(other["error"]["code"], "correction_rejected")

    def test_cannot_correct_open_session(self):
        sid = self.create_session(
            [{"scan_id": "SC-001", "club": "CLUB-A"}], [self.rate(0, 1, 1)], "r1"
        )["id"]
        status, data = self.correct(
            sid, [{"scan_id": "SC-001", "club": "CLUB-B"}], "r2", expect=409)
        self.assertEqual(data["error"]["code"], "session_not_closed")

    def test_correction_idempotent_replay(self):
        sid = self._closed_session()
        body = {"request_id": "r3",
                "changes": [{"scan_id": "SC-001", "club": "CLUB-C"}]}
        first_status, first = self.api.post(
            f"/billing-sessions/{sid}/correct", body)
        replay_status, replay = self.api.post(
            f"/billing-sessions/{sid}/correct", body)
        self.assertEqual(first_status, replay_status, 200)
        self.assertEqual(replay["correction_id"], first["correction_id"])
        # 只产生了一笔更正
        status, listing = self.api.get(f"/billing-sessions/{sid}/corrections")
        self.assertEqual(len(listing["corrections"]), 1)

    def test_print_lifecycle_after_settlement_does_not_change_bill(self):
        sid = self._closed_session()
        before = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        # 结算后停单、再交付都不改变已发生实刷与账单
        status, _ = self.api.post(f"/jobs/{self.job_id}/stop")
        self.assertEqual(status, 200)
        after = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        self.assertEqual(after["grand_total"], before["grand_total"])
        self.assertEqual(
            {c["club"]: c["total"] for c in after["clubs"]},
            {c["club"]: c["total"] for c in before["clubs"]})

    def test_delivery_and_version_retraction_keep_settled_bill(self):
        # 用一套全新的、能正常交付的小流程，验证交付与收回版本都不动结算账单。
        self.make_work("CARD2")
        version = self.make_version("CARD2", [{"color": 9, "cells": [0]}], cells=1)
        vid2 = version["id"]
        self.approve(vid2)
        self.add_sheet("D1", "CARD2", 1)
        job = self.claim(vid2, ["D1"])
        status, printed = self.print_screen(job["id"], "D1", 1, "SC-D1")
        self.assertEqual(status, 200, printed)
        entries = [{"scan_id": "SC-D1", "club": "CLUB-A"}]
        rates = [{"version_id": vid2, "screen_index": 0,
                  "setup_fee": 25, "unit_price": 3}]
        sid = self.create_session(entries, rates, "r10")["id"]
        self.assertEqual(self.close(sid, "r11")[0], 200)
        before = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        # 结算后交付
        status, delivery = self.api.post(f"/jobs/{job['id']}/deliver",
                                         {"sheet": "D1"})
        self.assertEqual(status, 200, delivery)
        # 收回已核准版本
        status, retraction = self.api.post(f"/versions/{vid2}/retract")
        self.assertEqual(status, 200, retraction)
        after = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        self.assertEqual(after["grand_total"], before["grand_total"])
        self.assertEqual(after["bill_version"], before["bill_version"])
        # 扫描号仍被原场次占用，不能再进新场
        dup = self.create_session(entries, rates, "r12", expect=409)
        self.assertTrue(
            any(p["reason"] == "scan_already_settled"
                for p in dup["error"]["details"]["problems"]))


class PaymentRefundTests(BillingFixture):
    def _session_with_due(self, club_a_total):
        # 单网版单社团场次，开版+单价可控
        entries = [{"scan_id": s, "club": "CLUB-A"} for s in self.screen0_scans]
        rates = [self.rate(0, 30, 10)]  # 3 刷：开版 30 + 30 = 60
        sid = self.create_session(entries, rates, "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)
        return sid

    def test_payment_allocates_fifo_and_shows_balance(self):
        first = self._session_with_due(60)
        # 第二场：同样 60
        entries = [{"scan_id": s, "club": "CLUB-A"} for s in self.screen1_scans]
        second = self.create_session(entries, [self.rate(1, 30, 10)], "r3")["id"]
        self.assertEqual(self.close(second, "r4")[0], 200)

        status, data = self.api.post("/clubs/CLUB-A/payments",
                                     {"request_id": "p1", "amount": 90})
        self.assertEqual(status, 201, data)
        account = data["account"]
        # 先结清最早场次 60，剩 30 抵第二场（欠 30），无可退余额
        self.assertEqual(account["refundable_balance"], 0)
        by_sid = {s["session_id"]: s for s in account["sessions"]}
        self.assertEqual(by_sid[first]["allocated"], 60)
        self.assertEqual(by_sid[first]["unpaid"], 0)
        self.assertEqual(by_sid[second]["allocated"], 30)
        self.assertEqual(by_sid[second]["unpaid"], 30)
        self.assertEqual(account["total_unpaid"], 30)

    def test_overpayment_is_refundable_and_refund_limits_enforced(self):
        self._session_with_due(60)
        status, pay = self.api.post("/clubs/CLUB-A/payments",
                                    {"request_id": "p1", "amount": 100})
        self.assertEqual(pay["account"]["refundable_balance"], 40)
        # 超额退款拒绝并留回执
        status, bad = self.api.post("/clubs/CLUB-A/refunds",
                                    {"request_id": "f1", "amount": 41})
        self.assertEqual(status, 200)
        self.assertFalse(bad["accepted"])
        self.assertEqual(bad["receipt"]["status"], "rejected")
        self.assertEqual(bad["receipt"]["reject_code"],
                         "refund_balance_insufficient")
        # 部分退款成功，余额下降
        status, ok = self.api.post("/clubs/CLUB-A/refunds",
                                   {"request_id": "f2", "amount": 25})
        self.assertEqual(status, 201)
        self.assertTrue(ok["accepted"])
        self.assertEqual(ok["account"]["refundable_balance"], 15)
        # 全额退清
        status, full = self.api.post("/clubs/CLUB-A/refunds",
                                     {"request_id": "f3", "amount": 15})
        self.assertEqual(status, 201)
        self.assertEqual(full["account"]["refundable_balance"], 0)
        # 再退任何金额都被拒
        status, again = self.api.post("/clubs/CLUB-A/refunds",
                                      {"request_id": "f4", "amount": 1})
        self.assertFalse(again["accepted"])

    def test_receipts_keep_club_amount_and_result(self):
        self._session_with_due(60)
        self.api.post("/clubs/CLUB-A/payments", {"request_id": "p1", "amount": 100})
        self.api.post("/clubs/CLUB-A/refunds", {"request_id": "f1", "amount": 999})
        status, data = self.api.get("/clubs/CLUB-A/receipts")
        self.assertEqual(status, 200)
        receipts = data["receipts"]
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0]["kind"], "payment")
        self.assertEqual(receipts[0]["status"], "accepted")
        self.assertEqual(receipts[1]["kind"], "refund")
        self.assertEqual(receipts[1]["status"], "rejected")
        # 全局回执查询与单号查询
        status, all_receipts = self.api.get("/receipts")
        self.assertEqual(len(all_receipts["receipts"]), 2)
        status, one = self.api.get(f"/receipts/{receipts[0]['receipt_no']}")
        self.assertEqual(status, 200)
        self.assertEqual(one["club"], "CLUB-A")
        self.assertEqual(one["amount"], 100)

    def test_payment_unknown_club_is_404(self):
        status, data = self.api.post("/clubs/GHOST/payments",
                                     {"request_id": "p1", "amount": 10})
        self.assertEqual(status, 404)

    def test_refund_reject_is_replayed_identically(self):
        self._session_with_due(60)
        body = {"request_id": "f1", "amount": 5}
        first_status, first = self.api.post("/clubs/CLUB-A/refunds", body)
        self.assertEqual(first_status, 200)
        self.assertFalse(first["accepted"])
        replay_status, replay = self.api.post("/clubs/CLUB-A/refunds", body)
        self.assertEqual(replay_status, 200)
        self.assertEqual(replay["receipt"]["receipt_no"],
                         first["receipt"]["receipt_no"])
        self.assertFalse(replay["accepted"])
        # 只有一张被拒回执
        receipts = self.api.get("/clubs/CLUB-A/receipts")[1]["receipts"]
        self.assertEqual(len(receipts), 1)

    def test_payment_idempotency_conflict(self):
        self._session_with_due(60)
        body = {"request_id": "p1", "amount": 10}
        self.assertEqual(self.api.post("/clubs/CLUB-A/payments", body)[0], 201)
        body["amount"] = 11
        status, data = self.api.post("/clubs/CLUB-A/payments", body)
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "request_id_conflict")

    def test_correction_moves_receivable_but_money_stays_with_original_club(self):
        # CLUB-A 缴清自己场次后，更正把应收挪给 CLUB-B：
        # A 变成可退余额，B 产生欠费；缴款/退款仍记在 A。
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-003", "club": "CLUB-A"},
            {"scan_id": "SC-005", "club": "CLUB-A"},
        ]
        sid = self.create_session(entries, [self.rate(0, 30, 10)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)  # A 应付 60
        self.assertEqual(self.api.post("/clubs/CLUB-A/payments",
                                       {"request_id": "p1", "amount": 60})[0], 201)
        # A 已结清
        account_a = self.api.get("/clubs/CLUB-A/account")[1]
        self.assertEqual(account_a["total_unpaid"], 0)
        self.assertEqual(account_a["refundable_balance"], 0)
        # 全部三刷改给 B
        changes = [{"scan_id": s, "club": "CLUB-B"} for s in
                   ("SC-001", "SC-003", "SC-005")]
        status, corr = self.correct(sid, changes, "r3")
        self.assertEqual(status, 200, corr)
        # A 的当前应收归零，净缴款 60 全部成为可退余额
        account_a = self.api.get("/clubs/CLUB-A/account")[1]
        self.assertEqual(account_a["current_receivable"], 0)
        self.assertEqual(account_a["refundable_balance"], 60)
        self.assertEqual(account_a["total_paid"], 60)  # 实收仍记在 A
        # B 承接整场欠费，未缴款
        account_b = self.api.get("/clubs/CLUB-B/account")[1]
        self.assertEqual(account_b["current_receivable"], 60)
        self.assertEqual(account_b["total_unpaid"], 60)
        self.assertEqual(account_b["total_paid"], 0)


class ConcurrencyTests(BillingFixture):
    def test_concurrent_corrections_apply_in_one_total_order(self):
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-003", "club": "CLUB-A"},
            {"scan_id": "SC-005", "club": "CLUB-B"},
        ]
        sid = self.create_session(entries, [self.rate(0, 30, 10)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)

        def run(idx):
            body = {"request_id": f"corr-{idx}",
                    "changes": [{"scan_id": "SC-001", "club": "CLUB-C"}]}
            return self.api.post(f"/billing-sessions/{sid}/correct", body)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, range(8)))
        statuses = [s for s, _ in results]
        # 只有一笔真正生效，其余因最终归属相同而 noop（或读到中间态），
        # 但每笔都有确定结果，账单版本严格连续、无重复版本。
        self.assertIn(200, statuses)
        session = self.api.get(f"/billing-sessions/{sid}")[1]
        versions = session["bill_versions"]
        self.assertEqual(versions, list(range(1, len(versions) + 1)))
        # 最终 SC-001 归属确定为 CLUB-C
        bill = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        s0 = next(s for s in bill["screens"] if s["screen_index"] == 0)
        clubs = {c["club"]: c["presses"] for c in s0["clubs"]}
        self.assertEqual(clubs.get("CLUB-C"), 1)

    def test_concurrent_distinct_corrections_all_land_in_one_order(self):
        # 三个不同扫描并发改给三个不同社团：互不冲突，应全部生效且版本连续，
        # 证明并发更正是按某个完整先后顺序串行受理的。
        entries = [
            {"scan_id": "SC-001", "club": "CLUB-A"},
            {"scan_id": "SC-003", "club": "CLUB-A"},
            {"scan_id": "SC-005", "club": "CLUB-B"},
        ]
        sid = self.create_session(entries, [self.rate(0, 30, 10)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)
        plans = [
            ("SC-001", "CLUB-C"),
            ("SC-003", "CLUB-B"),
            ("SC-005", "CLUB-C"),
        ]

        def run(item):
            idx, (scan, club) = item
            return self.api.post(f"/billing-sessions/{sid}/correct", {
                "request_id": f"corr-{idx}",
                "changes": [{"scan_id": scan, "club": club}],
            })

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, list(enumerate(plans))))
        self.assertTrue(all(s == 200 for s, _ in results), results)
        session = self.api.get(f"/billing-sessions/{sid}")[1]
        # 关账 1 版 + 三笔更正 = 4 个连续版本
        self.assertEqual(session["bill_versions"], [1, 2, 3, 4])
        corrections = self.api.get(
            f"/billing-sessions/{sid}/corrections")[1]["corrections"]
        self.assertEqual(len(corrections), 3)
        # 每笔更正的来源版本互不相同且恰好覆盖 1->2、2->3、3->4
        self.assertEqual(sorted(c["bill_version_from"] for c in corrections), [1, 2, 3])
        self.assertEqual(sorted(c["bill_version_to"] for c in corrections), [2, 3, 4])
        # 最终归属：三个扫描全部按各自更正落定
        bill = self.api.get(f"/billing-sessions/{sid}/bill")[1]
        s0 = {c["club"]: c["presses"] for c in
              next(s for s in bill["screens"] if s["screen_index"] == 0)["clubs"]}
        self.assertEqual(s0, {"CLUB-B": 1, "CLUB-C": 2})

    def test_concurrent_refunds_serialize_against_balance(self):
        entries = [{"scan_id": s, "club": "CLUB-A"} for s in self.screen0_scans]
        sid = self.create_session(entries, [self.rate(0, 30, 10)], "r1")["id"]
        self.assertEqual(self.close(sid, "r2")[0], 200)  # 应付 60
        # 缴 100，可退 40
        self.assertEqual(self.api.post("/clubs/CLUB-A/payments",
                                       {"request_id": "p1", "amount": 100})[0], 201)

        def run(idx):
            return self.api.post("/clubs/CLUB-A/refunds",
                                 {"request_id": f"ref-{idx}", "amount": 30})

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, range(8)))
        accepted = [d for s, d in results if s in (200, 201) and d["accepted"]]
        # 可退余额只有 40：最多一笔 30 的退款成功，其余全部拒绝，绝不会超退
        self.assertEqual(len(accepted), 1)
        account = self.api.get("/clubs/CLUB-A/account")[1]
        self.assertEqual(account["refundable_balance"], 10)
        self.assertEqual(account["total_refunded"], 30)


class PersistenceTests(unittest.TestCase):
    def test_full_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/shop.sqlite3"
            server = build_server("127.0.0.1", 0, path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            api = ApiClient("127.0.0.1", port)
            try:
                api.post("/works", {"code": "W"})
                _, version = api.post("/works/W/versions", {
                    "cells": 1,
                    "screens": [{"color": 1, "cells": [0]}],
                })
                api.post(f"/versions/{version['id']}/approve")
                api.post("/works/W/sheets",
                         {"code": "S1", "work": "W", "cells": 1})
                _, job = api.post(f"/versions/{version['id']}/jobs",
                                  {"sheets": ["S1"]})
                api.post(f"/jobs/{job['id']}/print",
                         {"sheet": "S1", "seq": 1, "scan_id": "SC-1"})
                api.post("/clubs", {"code": "A", "request_id": "c1"})
                _, session = api.post("/billing-sessions", {
                    "request_id": "s1",
                    "entries": [{"scan_id": "SC-1", "club": "A"}],
                    "rates": [{"version_id": version["id"], "screen_index": 0,
                               "setup_fee": 50, "unit_price": 5}],
                })
                sid = session["id"]
                api.post(f"/billing-sessions/{sid}/close", {"request_id": "s2"})
                api.post(f"/billing-sessions/{sid}/correct", {
                    "request_id": "s3",
                    "changes": [{"scan_id": "SC-1", "club": "A"}]})  # noop -> 409
                api.post("/clubs/A/payments",
                         {"request_id": "p1", "amount": 55})
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                server.app.conn.close()

            server2 = build_server("127.0.0.1", 0, path)
            port2 = server2.server_address[1]
            thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
            thread2.start()
            api2 = ApiClient("127.0.0.1", port2)
            try:
                # 账单、配账、幂等记录都还在
                status, bill = api2.get(f"/billing-sessions/{sid}/bill?version=1")
                self.assertEqual(status, 200)
                self.assertEqual(bill["grand_total"], 55)
                status, account = api2.get("/clubs/A/account")
                self.assertEqual(status, 200)
                self.assertEqual(account["total_paid"], 55)
                # 同号重放仍查回原办理结果
                status, replay = api2.post("/clubs/A/payments",
                                           {"request_id": "p1", "amount": 55})
                self.assertEqual(status, 201)
                self.assertEqual(replay["receipt"]["receipt_no"], "PAY-000001")
                # 扫描号仍被场次占用
                status, dup = api2.post("/billing-sessions", {
                    "request_id": "s4",
                    "entries": [{"scan_id": "SC-1", "club": "A"}],
                    "rates": [{"version_id": version["id"], "screen_index": 0,
                               "setup_fee": 1, "unit_price": 1}],
                })
                self.assertEqual(status, 409)
            finally:
                server2.shutdown()
                server2.server_close()
                thread2.join(timeout=5)
                server2.app.conn.close()


class BillingTransportTests(ServiceTestCase):
    def test_unknown_resources_are_404(self):
        self.assertEqual(self.api.get("/clubs/GHOST")[0], 404)
        self.assertEqual(self.api.get("/billing-sessions/999")[0], 404)
        self.assertEqual(self.api.get("/billing-sessions/999/bill")[0], 404)
        self.assertEqual(self.api.get("/receipts/NOPE")[0], 404)

    def test_bill_of_open_session_is_409(self):
        # 建一个 open 场次后取账单：场次存在但未关账
        self.make_work("W")
        version = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(version["id"])
        self.add_sheet("S1", "W", 1)
        job = self.claim(version["id"], ["S1"])
        self.assertEqual(self.print_screen(
            job["id"], "S1", 1, "SC-1")[0], 200)
        self.api.post("/clubs", {"code": "A", "request_id": "c1"})
        sid = self.api.post("/billing-sessions", {
            "request_id": "s1",
            "entries": [{"scan_id": "SC-1", "club": "A"}],
            "rates": [{"version_id": version["id"], "screen_index": 0,
                       "setup_fee": 1, "unit_price": 1}],
        })[1]["id"]
        status, data = self.api.get(f"/billing-sessions/{sid}/bill")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "session_not_closed")

    def test_wrong_method_is_405(self):
        for method in ("PUT", "DELETE", "PATCH"):
            status, data = self.api.request(method, "/clubs")
            self.assertEqual(status, 405, (method, data))
            self.assertEqual(data["error"]["code"], "method_not_allowed")
            status, data = self.api.request(method, "/billing-sessions")
            self.assertEqual(status, 405)

    def test_malformed_json_body(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/clubs", body=b"{not json",
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 400)
        data = json.loads(response.read())
        self.assertEqual(data["error"]["code"], "invalid_json")
        conn.close()

    def test_non_numeric_session_id_is_400(self):
        status, data = self.api.get("/billing-sessions/abc/bill")
        self.assertEqual(status, 400)

    def test_listing_status_filter_validation(self):
        status, data = self.api.get("/billing-sessions?status=weird")
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "invalid_request")


if __name__ == "__main__":
    unittest.main()
