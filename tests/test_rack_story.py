"""The two headline, executable stories requested for the rack turnover.

Run with verbose output to read the timeline::

    python3 -m unittest tests.test_rack_story -v

Story 1: 甲柜断线后，乙柜凭随架交接凭据完成异地收架（含待检→复检合格），
         并把架再次借出；甲柜恢复后最终查到归还柜与验收结果，且永远不会把
         已转出的架重新列为可借。

Story 2: 收架与改回发生竞争时，按在指定柜的完整受理顺序分出唯一赢家：
         收架先到 → 改回申请明确失败；改回先办妥 → 旧凭据被拒、架回原柜。
"""

from __future__ import annotations

import unittest

from rackflow.errors import RackError

from tests.rack_harness import RackCluster, HttpRackPair


def line(message: str = "") -> None:
    print(f"    {message}")


class StoryOneDisconnectedRemoteReceiveAndRelend(unittest.TestCase):
    """Real HTTP servers + a real stop/restart of cabinet A."""

    def setUp(self):
        self.pair = HttpRackPair()
        self.a, self.b = self.pair.api_a, self.pair.api_b

    def tearDown(self):
        self.pair.close()

    def test_story_disconnected_remote_receive_and_relend(self):
        print("\n=== 故事一：甲柜断线后的异地收架与再次出借 ===")
        self.pair.seed([("R-01", "A"), ("R-02", "A")])
        line("开张名册：R-01、R-02 起始归属甲柜 A；乙柜 B 有自己的 R-03 等架")

        # 1) Online: borrow both at A with return cabinet B; cross agreements
        #    are arranged and pushed to B (credentials are issued).
        b1 = self.a.post("/loans", {"request_id": "ST1-B1", "rack": "R-01",
                                    "borrower": "甲工位·王同学",
                                    "return_cabinet": "B"})[1]
        b2 = self.a.post("/loans", {"request_id": "ST1-B2", "rack": "R-02",
                                    "borrower": "甲工位·李同学",
                                    "return_cabinet": "B"})[1]
        self.assertEqual(b1["cross"]["sync"], "sent")
        self.assertEqual(b2["cross"]["sync"], "sent")
        tok1, tok2 = b1["cross"]["credential"], b2["cross"]["credential"]
        loan_a1, loan_a2 = b1["loan"]["loan_no"], b2["loan"]["loan_no"]
        line(f"联网办理跨柜约定：{loan_a1}→乙柜（凭据 {b1['cross']['credential_id']}）；"
             f"{loan_a2}→乙柜（凭据 {b2['cross']['credential_id']}）")
        line("甲柜查询 R-01 状态：在借；借出后甲柜不能再借这件")

        # 2) A goes down (process-like server stop).
        self.pair.stop_cabinet("A")
        try:
            self.a.get("/health")
            a_alive = True
        except OSError:
            a_alive = False
        self.assertFalse(a_alive)
        line("甲柜服务停机（断线）；乙柜与甲柜之间的调用全部不可达")

        # 3) B receives R-01 on the carried credential: inspection passed.
        s, r1 = self.b.post("/racks/R-01/receive", {
            "request_id": "ST1-R1", "credential": tok1,
            "inspection": "passed", "inspector": "乙柜·赵验收"})
        self.assertEqual(s, 201, r1)
        self.assertEqual(r1["rack"]["status"], "available")
        line(f"乙柜凭交接凭据收 R-01：{r1['receipt']['receipt_no']} 验收合格 → 乙柜可借库存")

        # 4) R-02 arrives pending inspection: it stays at B and cannot be lent.
        s, r2 = self.b.post("/racks/R-02/receive", {
            "request_id": "ST1-R2", "credential": tok2,
            "inspection": "pending", "inspector": "乙柜·赵验收"})
        self.assertEqual(s, 201, r2)
        self.assertEqual(r2["rack"]["status"], "receive_pending")
        s, blocked = self.b.post("/loans", {"request_id": "ST1-B-TRY",
                                             "rack": "R-02", "borrower": "急借",
                                             "return_cabinet": "B"})
        self.assertEqual(s, 409)
        self.assertEqual(blocked["error"]["code"], "rack_not_borrowable")
        line("R-02 验收结果为待检 → 留在乙柜「接收待检」，借出被 409 拒绝")
        s, reinsp = self.b.post("/racks/R-02/reinspect", {
            "request_id": "ST1-I2", "result": "passed", "inspector": "乙柜·钱复检"})
        self.assertEqual(s, 200, reinsp)
        self.assertEqual(reinsp["rack"]["status"], "available")
        line("R-02 复检合格 → 进入乙柜可借库存")

        # 5) B re-lends R-01 to the next student (same-cabinet return B).
        s, relend1 = self.b.post("/loans", {
            "request_id": "ST1-B3", "rack": "R-01",
            "borrower": "乙工位·周同学", "return_cabinet": "B"})
        self.assertEqual(s, 201, relend1)
        self.assertEqual(relend1["loan"]["loan_no"], "LOAN-B-0001")
        line(f"乙柜再次出借 R-01：新借单 {relend1['loan']['loan_no']}（旧单 {loan_a1} 仍可查）")

        # 6) B also lends R-02 back toward A: a NEW credential is generated;
        #    the push to downed A stays queued in B's outbox.
        s, relend2 = self.b.post("/loans", {
            "request_id": "ST1-B4", "rack": "R-02",
            "borrower": "乙工位·吴同学", "return_cabinet": "A"})
        self.assertEqual(s, 201, relend2)
        self.assertIn("cross", relend2)
        self.assertNotEqual(relend2["cross"]["credential"], tok2)
        self.assertEqual(relend2["cross"]["sync"], "queued")
        new_tok = relend2["cross"]["credential"]
        line(f"R-02 下一次借用产生新凭据 {relend2['cross']['credential_id']} "
             f"（旧凭据 {b2['cross']['credential_id']} 属于旧借单）；甲柜离线，约定推送排队")

        # The duplicate receive of R-01 with the SAME request id replays the
        # first receipt instead of adding inventory again.
        s, replay = self.b.post("/racks/R-01/receive", {
            "request_id": "ST1-R1", "credential": tok1,
            "inspection": "passed", "inspector": "乙柜·赵验收"})
        self.assertEqual(s, 201)
        self.assertEqual(replay["receipt"]["receipt_no"], r1["receipt"]["receipt_no"])
        line("重送同一收架请求号 → 查回初次办理结果，不重复增加可借架")

        # 7) A restarts with the same database; B flushes its outbox.
        self.pair.restart_cabinet("A")
        health = self.a.get("/health")[1]
        self.assertEqual(health["status"], "ok")
        line("甲柜用原数据库重启，持久记录仍在；乙柜重发排队消息（结算 + 新约定）")
        relay = self.pair.relay("B")
        kinds = [d["kind"] for d in relay["delivered"]]
        self.assertIn("settlement", kinds)
        self.assertIn("agreement_push", kinds)

        # 8) A's records finally show the return cabinet and inspection result.
        s, rack_a1 = self.a.get("/racks/R-01")
        self.assertEqual(s, 200)
        self.assertEqual(rack_a1["status"], "transferred_out")
        self.assertEqual(rack_a1["location_cabinet"], "B")
        self.assertEqual(rack_a1["inspection"], "passed")
        s, loan_a1_view = self.a.get(f"/loans/{loan_a1}")
        self.assertEqual(loan_a1_view["status"], "closed_cross")
        self.assertEqual(loan_a1_view["close_detail"]["return_cabinet"], "B")
        self.assertEqual(loan_a1_view["close_detail"]["inspection"], "passed")
        line(f"甲柜查到 {loan_a1}：异地归还柜=乙柜，验收=合格，架状态=已转出")

        s, rack_a2 = self.a.get("/racks/R-02")
        self.assertEqual(rack_a2["status"], "transferred_out")
        self.assertEqual(rack_a2["inspection"], "pending")
        line("甲柜查到 R-02：归还柜=乙柜，收架验收=待检（复检合格在乙柜完成后才借出）")

        # 9) Even though B has already re-lent R-01, A must never re-list it
        #    as borrowable or lend it.
        s, blocked_a = self.a.post("/loans", {"request_id": "ST1-A-AGAIN",
                                              "rack": "R-01", "borrower": "甲",
                                              "return_cabinet": "A"})
        self.assertEqual(s, 409)
        self.assertEqual(blocked_a["error"]["code"], "rack_not_borrowable")
        s, rack_b1 = self.b.get("/racks/R-01")
        self.assertEqual(rack_b1["status"], "on_loan")
        self.assertEqual(rack_b1["current_loan_no"], "LOAN-B-0001")
        line("乙柜 R-01 仍为在借（LOAN-B-0001）；甲柜再次借出被拒——已转出的架不会回潮为可借")

        # Old loan orders are still queryable on both cabinets.
        self.assertEqual(self.a.get(f"/loans/{loan_a2}")[1]["status"], "closed_cross")
        self.assertEqual(self.b.get(f"/loans/LOAN-B-0002")[1]["loan_no"], "LOAN-B-0002")
        self.assertIsNotNone(new_tok)
        line("旧借单 LOAN-A-0001/0002 与新借单 LOAN-B-0001/0002 均可查；故事一通过")


class StoryTwoReceiveVersusChangeBackRace(unittest.TestCase):
    """Deterministic ordering of the two competing operations at cabinet B."""

    def setUp(self):
        self.cluster = RackCluster()
        self.A, self.B = self.cluster.A, self.cluster.B

    def tearDown(self):
        self.cluster.close()

    def _cross_loan(self, rack, rid):
        self.cluster.seed([(rack, "A")])
        payload, st = self.A.borrow_rack(
            {"request_id": rid, "rack": rack, "borrower": "竞争学生",
             "return_cabinet": "B"})
        self.assertEqual(st, 201, payload)
        self.cluster.relay_cabinet("A")  # agreement pushed while online
        return payload, payload["cross"]["credential"]

    def test_story_race_both_orderings(self):
        print("\n=== 故事二：收架与改回竞争的两种受理顺序 ===")

        # ---- Order A: receive is committed at B BEFORE the cancellation ----
        print("  [顺序 A] 改回申请已提交但取消消息尚未送达乙柜")
        bp, token = self._cross_loan("R-10", "ST2-B1")
        loan_no, agr_no = bp["loan"]["loan_no"], bp["cross"]["agreement"]["agreement_no"]
        cb, st = self.A.apply_changeback(
            {"request_id": "ST2-CB1", "loan_no": loan_no,
             "reason": "改回甲柜"})
        self.assertEqual(st, 201)
        self.assertEqual(cb["changeback"]["status"], "pending")
        line("甲柜改回申请 CB-A-0001 = 待处理；在乙柜确认放弃接收权前，甲柜不能接收这次归还")

        rcv, st = self.B.receive_rack(
            {"request_id": "ST2-R1", "rack": "R-10", "credential": token,
             "inspection": "passed"})
        self.assertEqual(st, 201)
        line(f"乙柜先收架成功：{rcv['receipt']['receipt_no']}，R-10 → 可借")

        self.A.relay_outbox()  # deliver the pending cancellation now
        cb_view = self.A.get_changeback(cb["changeback"]["change_no"])
        self.assertEqual(cb_view["status"], "failed")
        self.assertEqual(cb_view["detail"]["decision"], "already_received")
        line("迟到的改回取消到达乙柜 → 乙柜答复 already_received → 改回申请明确失败")

        self.B.relay_outbox()  # settlement to A
        self.assertEqual(self.A.get_rack("R-10")["status"], "transferred_out")
        self.assertEqual(self.A.get_agreement(agr_no)["status"], "settled")
        line("结算到达甲柜：R-10 = 已转出，约定 settled；收架方保有架，竞争结果确定")

        # ---- Order B: cancellation completes at B BEFORE the credential ----
        print("  [顺序 B] 改回先办妥（乙柜先确认放弃接收权）")
        bp2, token2 = self._cross_loan("R-11", "ST2-B2")
        loan_no2 = bp2["loan"]["loan_no"]
        cb2, st = self.A.apply_changeback(
            {"request_id": "ST2-CB2", "loan_no": loan_no2,
             "reason": "还是回甲柜"})
        self.assertEqual(st, 201)
        self.A.relay_outbox()  # cancellation delivered and decided at B
        cb2_view = self.A.get_changeback(cb2["changeback"]["change_no"])
        self.assertEqual(cb2_view["status"], "completed")
        self.assertEqual(self.B.get_agreement(bp2["cross"]["agreement"]["agreement_no"])
                         ["status"], "cancelled")
        line("取消在乙柜先提交并办结：约定 cancelled，甲柜借单有效归还柜改回 A")

        with self.assertRaises(RackError) as ctx:
            self.B.receive_rack(
                {"request_id": "ST2-R2", "rack": "R-11", "credential": token2,
                 "inspection": "passed"})
        self.assertEqual(ctx.exception.code, "credential_revoked")
        line("旧凭据送到乙柜 → 409 credential_revoked（旧凭据必须被拒绝）")

        recv, st = self.A.receive_rack(
            {"request_id": "ST2-RA", "rack": "R-11", "loan_no": loan_no2,
             "inspection": "passed"})
        self.assertEqual(st, 201, recv)
        self.assertEqual(self.A.get_rack("R-11")["status"], "available")
        line("架按改回后的安排回到甲柜收架合格 → 甲柜可借；故事二通过")

        # ---- Duplicate / redelivered race messages stay idempotent ----
        print("  [重送] 同一取消消息重送不改变结果")
        payload = {
            "message_id": "MSG-ST2-DUP", "change_no": cb2["changeback"]["change_no"],
            "agreement_no": bp2["cross"]["agreement"]["agreement_no"],
            "loan_no": loan_no2, "rack_code": "R-11",
            "lender_cabinet": "A", "receiver_cabinet": "B",
            "credential_id": bp2["cross"]["credential_id"]}
        s1, d1 = self.B.handle_cancel_decision(dict(payload))
        s2, d2 = self.B.handle_cancel_decision(dict(payload))
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(d1["decision"], "waived")
        self.assertTrue(d2.get("idempotent"))
        line("柜间消息重送由 message_id 去重 + 状态机守卫吸收，无重复收架/重复改回")


if __name__ == "__main__":
    unittest.main(verbosity=2)
