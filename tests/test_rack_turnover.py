"""Core rack-turnover behaviour with two in-process cabinets and a fault bus.

These tests exercise the protocol deterministically: messages are pumped in
the order the test chooses, so the receive-vs-change-back race can be driven
to either winner.
"""

from __future__ import annotations

import unittest

from rackflow.errors import RackError, TransportUnavailable
from rackflow.node import CabinetNode
from rackflow.transport import FaultyTransport, InProcessTransport, drop_policy

from tests.rack_harness import SECRET, RackCluster


class ClusterTestCase(unittest.TestCase):
    def setUp(self):
        self.cluster = RackCluster()
        self.A = self.cluster.A
        self.B = self.cluster.B

    def tearDown(self):
        self.cluster.close()

    # -- helpers ---------------------------------------------------------
    def borrow_cross(self, rack="R-01", borrower="王同学", ret="B",
                     rid="REQ-B-1", relay=True):
        payload, status = self.A.borrow_rack(
            {"request_id": rid, "rack": rack, "borrower": borrower,
             "return_cabinet": ret})
        self.assertEqual(status, 201, payload)
        if relay:
            self.cluster.relay_cabinet("A")
        return payload

    def cross_token(self, payload):
        return payload["cross"]["credential"]

    def receive_cross(self, rid, rack, token, inspection="passed",
                      inspector="李柜", node=None, extra=None):
        body = {"request_id": rid, "rack": rack, "credential": token,
                 "inspection": inspection, "inspector": inspector}
        if extra:
            body.update(extra)
        return (node or self.B).receive_rack(body)

    def assert_rack_status(self, node, code, status):
        view = node.get_rack(code)
        self.assertEqual(view["status"], status,
                         f"{code} expected {status}, got {view['status']} "
                         f"({view['status_text']})")
        return view

    def expect_error(self, fn, status, code):
        with self.assertRaises(RackError) as ctx:
            fn()
        self.assertEqual(ctx.exception.status, status,
                         f"expected HTTP {status}/{code}, got "
                         f"{ctx.exception.status}/{ctx.exception.code}: "
                         f"{ctx.exception.message}")
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception


class RosterAndQueryTests(ClusterTestCase):
    def test_opening_roster_each_rack_has_one_home(self):
        self.cluster.seed([("R-01", "A"), ("R-02", "A"), ("R-03", "B")])
        a_codes = {r["rack"] for r in self.A.list_racks()["racks"]}
        b_codes = {r["rack"] for r in self.B.list_racks()["racks"]}
        self.assertEqual(a_codes, {"R-01", "R-02"})
        self.assertEqual(b_codes, {"R-03"})
        for code in ("R-01", "R-02"):
            view = self.A.get_rack(code)
            self.assertEqual(view["home_cabinet"], "A")
            self.assertEqual(view["status"], "available")
            self.assertEqual(view["status_text"], "可借")

    def test_query_unknown_rack_is_404(self):
        self.expect_error(lambda: self.A.get_rack("NOPE"), 404, "rack_not_found")

    def test_re_register_same_home_is_idempotent_conflicting_home_rejected(self):
        self.cluster.seed([("R-01", "A")])
        again = self.A.register_racks({"racks": [{"code": "R-01",
                                                  "home_cabinet": "A"}]})
        self.assertEqual(again["registered"], [])
        # A node refuses to register a rack whose opening home is B.
        self.expect_error(
            lambda: self.A.register_racks(
                {"racks": [{"code": "R-09", "home_cabinet": "B"}]}),
            400, "home_cabinet_mismatch")


class LocalBorrowReturnTests(ClusterTestCase):
    def test_local_borrow_and_return_needs_no_peer(self):
        # Give A a node with no transport at all: same-cabinet flow must work.
        self.A.transport = None
        self.cluster.seed([("R-01", "A")])
        payload, status = self.A.borrow_rack(
            {"request_id": "L1", "rack": "R-01", "borrower": "甲工位学生",
             "return_cabinet": "A"})
        self.assertEqual(status, 201)
        self.assertIsNone(payload["loan"].get("agreement_no"))
        self.assert_rack_status(self.A, "R-01", "on_loan")
        # Original cabinet cannot lend the same rack again.
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "L2", "rack": "R-01", "borrower": "另一人",
                 "return_cabinet": "A"}),
            409, "rack_not_borrowable")
        # Return with pending inspection stays at the cabinet, not lendable.
        recv, st = self.A.receive_rack(
            {"request_id": "R-L1", "rack": "R-01", "loan_no": payload["loan"]["loan_no"],
             "inspection": "pending", "inspector": "王检"})
        self.assertEqual(st, 201)
        self.assertEqual(recv["rack"]["status"], "receive_pending")
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "L3", "rack": "R-01", "borrower": "急着用",
                 "return_cabinet": "A"}),
            409, "rack_not_borrowable")
        # Re-inspection passes -> enter borrowable stock.
        ins, st = self.A.reinspect_rack(
            "R-01", {"request_id": "I1", "result": "passed", "inspector": "王检"})
        self.assertEqual(st, 200)
        self.assertEqual(ins["rack"]["status"], "available")
        again, st = self.A.borrow_rack(
            {"request_id": "L4", "rack": "R-01", "borrower": "下一位",
             "return_cabinet": "A"})
        self.assertEqual(st, 201)
        self.assertNotEqual(again["loan"]["loan_no"], payload["loan"]["loan_no"])
        # Old loan order remains queryable.
        old = self.A.get_loan(payload["loan"]["loan_no"])
        self.assertEqual(old["status"], "closed_local")
        self.assertEqual(old["close_detail"]["inspection"], "pending")

    def test_borrow_validation(self):
        self.cluster.seed([("R-01", "A")])
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "X", "rack": "GHOST", "borrower": "b",
                 "return_cabinet": "A"}),
            404, "rack_not_found")
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "X2", "rack": "R-01", "borrower": "",
                 "return_cabinet": "A"}),
            400, "invalid_request")
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "X3", "rack": "R-01", "borrower": "b",
                 "return_cabinet": "C"}),
            400, "invalid_request")
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"rack": "R-01", "borrower": "b", "return_cabinet": "A"}),
            400, "request_id_required")


class IdempotencyTests(ClusterTestCase):
    def test_duplicate_borrow_returns_first_result_same_id_content(self):
        self.cluster.seed([("R-01", "A")])
        body = {"request_id": "B-DUP", "rack": "R-01", "borrower": "重复学生",
                "return_cabinet": "A"}
        first, st1 = self.A.borrow_rack(body)
        second, st2 = self.A.borrow_rack(dict(body))
        self.assertEqual((st1, st2), (201, 201))  # stored first status replayed
        self.assertEqual(first["loan"]["loan_no"], second["loan"]["loan_no"])
        loans = self.A.list_loans(rack="R-01")["loans"]
        self.assertEqual(len(loans), 1)
        self.assert_rack_status(self.A, "R-01", "on_loan")

    def test_same_request_id_different_content_rejected(self):
        self.cluster.seed([("R-01", "A"), ("R-02", "A")])
        self.A.borrow_rack({"request_id": "RID-1", "rack": "R-01",
                            "borrower": "甲", "return_cabinet": "A"})
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "RID-1", "rack": "R-02", "borrower": "乙",
                 "return_cabinet": "A"}),
            409, "request_id_conflict")
        # R-02 untouched and still available.
        self.assert_rack_status(self.A, "R-02", "available")

    def test_duplicate_receive_same_request_id_replays_first_receipt(self):
        self.cluster.seed([("R-01", "A")])
        bp = self.borrow_cross(rid="B-CROSS")
        token = self.cross_token(bp)
        body = {"request_id": "R-DUP", "rack": "R-01", "credential": token,
                "inspection": "passed", "inspector": "李"}
        r1, s1 = self.B.receive_rack(body)
        r2, s2 = self.B.receive_rack(dict(body))
        self.assertEqual((s1, s2), (201, 201))
        self.assertEqual(r1["receipt"]["receipt_no"], r2["receipt"]["receipt_no"])
        self.assertEqual(len(self.B.list_receipts()["receipts"]), 1)

    def test_same_receive_request_id_different_content_rejected(self):
        self.cluster.seed([("R-01", "A")])
        bp = self.borrow_cross(rid="B-CROSS-2")
        token = self.cross_token(bp)
        self.B.receive_rack({"request_id": "R-CONF", "rack": "R-01",
                              "credential": token, "inspection": "passed"})
        self.expect_error(
            lambda: self.B.receive_rack(
                {"request_id": "R-CONF", "rack": "R-01", "credential": token,
                 "inspection": "pending"}),
            409, "request_id_conflict")


class CrossCabinetStoryTests(ClusterTestCase):
    def test_full_cross_cycle_settles_original_and_allows_relend(self):
        self.cluster.seed([("R-01", "A")])
        bp = self.borrow_cross(rid="B-CROSS-1")
        loan_no = bp["loan"]["loan_no"]
        agr_no = bp["cross"]["agreement"]["agreement_no"]
        token = self.cross_token(bp)
        # Agreement was pushed while both cabinets online.
        self.assertEqual(self.B.get_agreement(agr_no)["status"], "active")
        self.assert_rack_status(self.A, "R-01", "on_loan")

        # --- A is now considered disconnected: drop every call targeting A.
        self.cluster.set_fault(drop_policy(targets={"A"},
                                          message="甲柜断线"))
        # B receives on the carried credential; inspection pending first.
        rcv, st = self.receive_cross("R-CROSS-1", "R-01", token,
                                     inspection="pending")
        self.assertEqual(st, 201)
        self.assertEqual(rcv["rack"]["status"], "receive_pending")
        # Pending rack cannot be lent at B.
        self.expect_error(
            lambda: self.B.borrow_rack(
                {"request_id": "B-BLOCK", "rack": "R-01", "borrower": "b",
                 "return_cabinet": "B"}),
            409, "rack_not_borrowable")
        # Settlement cannot reach A while A is down -> stays queued at B.
        summary = self.B.relay_outbox()
        self.assertEqual(len(summary["failed"]), 1)
        self.assertEqual(self.B.list_outbox()["messages"][0]["status"], "queued")
        # Re-inspect passes -> enters B's borrowable stock.
        ins, st = self.B.reinspect_rack(
            "R-01", {"request_id": "I-CROSS-1", "result": "passed",
                     "inspector": "李"})
        self.assertEqual(st, 200)
        self.assertEqual(ins["rack"]["status"], "available")
        # B lends the rack again -> a NEW loan (and a new credential if cross).
        relend, st = self.B.borrow_rack(
            {"request_id": "B-RELEND", "rack": "R-01", "borrower": "乙工位学生",
             "return_cabinet": "B"})
        self.assertEqual(st, 201)
        self.assertEqual(relend["loan"]["loan_no"], "LOAN-B-0001")
        self.assert_rack_status(self.B, "R-01", "on_loan")

        # --- A comes back; flush B's settlement.
        self.cluster.clear_fault()
        summary = self.B.relay_outbox()
        delivered_kinds = [d["kind"] for d in summary["delivered"]]
        self.assertIn("settlement", delivered_kinds)
        self.assertEqual(summary["failed"], [])

        # A's record now shows the return cabinet and inspection result...
        a_view = self.A.get_rack("R-01")
        self.assertEqual(a_view["status"], "transferred_out")
        self.assertEqual(a_view["status_text"], "已转出")
        self.assertEqual(a_view["location_cabinet"], "B")
        self.assertEqual(a_view["inspection"], "pending")  # first receipt result
        a_loan = self.A.get_loan(loan_no)
        self.assertEqual(a_loan["status"], "closed_cross")
        self.assertEqual(a_loan["close_detail"]["return_cabinet"], "B")
        self.assertEqual(a_loan["close_detail"]["inspection"], "pending")
        self.assertEqual(a_loan["close_detail"]["receipt_no"],
                         rcv["receipt"]["receipt_no"])
        self.assertEqual(self.A.get_agreement(agr_no)["status"], "settled")
        # ...and A must never list it as borrowable / lend it again.
        self.expect_error(
            lambda: self.A.borrow_rack(
                {"request_id": "B-A-AGAIN", "rack": "R-01", "borrower": "a",
                 "return_cabinet": "A"}),
            409, "rack_not_borrowable")
        # Old loan order still queryable with full history.
        self.assertIsNotNone(self.A.get_loan(loan_no)["agreement"])

    def test_credential_alone_works_when_agreement_push_was_lost(self):
        self.cluster.seed([("R-04", "A")])
        bp = self.borrow_cross(rack="R-04", rid="B-LOST-PUSH", relay=False)
        # Do NOT relay the agreement push: B never receives it.
        token = self.cross_token(bp)
        rcv, st = self.B.receive_rack(
            {"request_id": "R-LOST", "rack": "R-04", "credential": token,
             "inspection": "passed"})
        self.assertEqual(st, 201, rcv)
        self.assertEqual(rcv["agreement"]["status"], "received")
        # B materialised the agreement from the credential.
        agr = self.B.get_agreement(bp["cross"]["agreement"]["agreement_no"])
        self.assertEqual(agr["status"], "received")
        # Settlement still converges A after relay.
        self.B.relay_outbox()
        self.A.get_agreement(bp["cross"]["agreement"]["agreement_no"])["status"] == "settled"
        self.assert_rack_status(self.A, "R-04", "transferred_out")

    def test_duplicate_old_receipt_after_relend_does_not_clobber_new_loan(self):
        self.cluster.seed([("R-05", "A")])
        bp = self.borrow_cross(rack="R-05", rid="B-DUP-OLD")
        token = self.cross_token(bp)
        r1, _ = self.receive_cross("R-DUP-1", "R-05", token,
                                   inspection="passed")
        self.B.relay_outbox()
        # Re-lend at B.
        self.B.borrow_rack({"request_id": "B-NEW", "rack": "R-05",
                            "borrower": "new", "return_cabinet": "B"})
        # Same credential, NEW request id: business duplicate of first receipt.
        r2, st = self.receive_cross("R-DUP-2", "R-05", token,
                                    inspection="passed")
        self.assertEqual(st, 200)
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["receipt"]["receipt_no"], r1["receipt"]["receipt_no"])
        # Inventory must still reflect the later valid loan.
        view = self.assert_rack_status(self.B, "R-05", "on_loan")
        self.assertEqual(view["current_loan_no"], "LOAN-B-0001")
        self.assertEqual(len(self.B.list_receipts()["receipts"]), 1)


class ChangeBackRaceTests(ClusterTestCase):
    def _setup_cross(self, rack="R-10", rid="B-RACE"):
        self.cluster.seed([(rack, "A")])
        bp = self.borrow_cross(rack=rack, rid=rid)
        return bp, self.cross_token(bp)

    def test_receive_wins_then_changeback_fails(self):
        bp, token = self._setup_cross("R-10")
        agr_no = bp["cross"]["agreement"]["agreement_no"]
        loan_no = bp["loan"]["loan_no"]

        # Apply change-back while its cancel message is deliberately NOT
        # pumped (equivalent to the link being late/down at that moment).
        cb, st = self.A.apply_changeback(
            {"request_id": "CB-1", "loan_no": loan_no,
             "reason": "学生想改回甲柜"})
        self.assertEqual(st, 201)
        self.assertEqual(cb["changeback"]["status"], "pending")
        self.assertEqual(self.A.get_agreement(agr_no)["status"],
                         "change_pending")

        # While the designated cabinet has not waived its receive right, the
        # original cabinet must not accept this return either.
        self.expect_error(
            lambda: self.A.receive_rack(
                {"request_id": "R-A-EARLY", "rack": "R-10", "loan_no": loan_no,
                 "inspection": "passed"}),
            409, "cross_return_pending")

        # The rack arrives at B and is received FIRST.
        rcv, st = self.receive_cross("R-RACE-WIN", "R-10", token,
                                     inspection="passed")
        self.assertEqual(st, 201)
        self.assert_rack_status(self.B, "R-10", "available")

        # Now the pending cancellation reaches B: B refuses to waive because
        # it already holds the rack.
        relay = self.A.relay_outbox()
        self.assertEqual(relay["delivered"][0]["kind"], "cancel_request")
        cb_view = self.A.get_changeback(cb["changeback"]["change_no"])
        self.assertEqual(cb_view["status"], "failed")
        self.assertIn("already_received", cb_view["detail"]["decision"])

        # Settlement converges A: transferred out with B + inspection.
        self.B.relay_outbox()
        self.assert_rack_status(self.A, "R-10", "transferred_out")
        self.assertEqual(self.A.get_agreement(agr_no)["status"], "settled")
        # The failed application is recorded with an explicit reason.
        self.assertEqual(cb_view["status_text"], "明确失败（指定柜已收架）")
        # Old credential replay at B is a duplicate receipt, not a new accept.
        r2, st2 = self.receive_cross("R-RACE-REPLAY", "R-10", token)
        self.assertEqual(st2, 200)
        self.assertTrue(r2["duplicate"])

    def test_changeback_wins_then_old_credential_rejected(self):
        bp, token = self._setup_cross("R-11")
        agr_no = bp["cross"]["agreement"]["agreement_no"]
        loan_no = bp["loan"]["loan_no"]

        # Apply and pump the cancellation immediately: B waives the receive
        # right and the change-back is completed before the rack reaches B.
        cb, st = self.A.apply_changeback(
            {"request_id": "CB-2", "loan_no": loan_no,
             "reason": "改回原柜"})
        self.assertEqual(st, 201)
        self.cluster.relay_cabinet("A")
        cb_view = self.A.get_changeback(cb["changeback"]["change_no"])
        self.assertEqual(cb_view["status"], "completed")
        self.assertEqual(self.A.get_agreement(agr_no)["status"], "cancelled")
        # Effective return cabinet is back to A, so A may receive locally.
        self.assertEqual(self.A.get_loan(loan_no)["return_cabinet"], "A")
        # B's mirror knows the credential is revoked.
        self.assertEqual(self.B.get_agreement(agr_no)["status"], "cancelled")

        # The OLD credential carried to B must be rejected.
        err = self.expect_error(
            lambda: self.B.receive_rack(
                {"request_id": "R-OLD-1", "rack": "R-11", "credential": token,
                 "inspection": "passed"}),
            409, "credential_revoked")
        self.assertIn("改回", err.message)
        # B never created inventory for the rack.
        self.expect_error(lambda: self.B.get_rack("R-11"), 404,
                          "rack_not_found")

        # The rack physically returns to A and is received against the original
        # loan now directed back to A.
        recv, st = self.A.receive_rack(
            {"request_id": "R-A-RET", "rack": "R-11", "loan_no": loan_no,
             "inspection": "passed", "inspector": "王柜"})
        self.assertEqual(st, 201, recv)
        self.assert_rack_status(self.A, "R-11", "available")
        self.assertEqual(self.A.get_loan(loan_no)["status"], "closed_local")
        # A can lend it out again.
        again, st = self.A.borrow_rack(
            {"request_id": "B-A-NEW", "rack": "R-11", "borrower": "下一位",
             "return_cabinet": "A"})
        self.assertEqual(st, 201)
        self.assertEqual(again["loan"]["loan_no"], "LOAN-A-0002")

    def test_pending_changeback_resolves_after_link_recovers(self):
        bp, token = self._setup_cross("R-12")
        loan_no = bp["loan"]["loan_no"]
        cb, _ = self.A.apply_changeback(
            {"request_id": "CB-3", "loan_no": loan_no})
        change_no = cb["changeback"]["change_no"]
        # Link to B is down for the cancellation message.
        self.cluster.set_fault(drop_policy(paths={"/internal/changebacks/decision"},
                                           message="cancel link down"))
        summary = self.A.relay_outbox()
        self.assertEqual(len(summary["failed"]), 1)
        self.assertEqual(self.A.get_changeback(change_no)["status"], "pending")
        # Retry while still down keeps it pending and does not lose the message.
        self.A.relay_outbox()
        self.assertEqual(self.A.get_changeback(change_no)["status"], "pending")
        # Connectivity restored: the same queued message is delivered and the
        # application is completed.
        self.cluster.clear_fault()
        self.A.relay_outbox()
        self.assertEqual(self.A.get_changeback(change_no)["status"], "completed")
        # Old credential now rejected at B.
        self.expect_error(
            lambda: self.B.receive_rack(
                {"request_id": "R-LATE-OLD", "rack": "R-12", "credential": token,
                 "inspection": "passed"}),
            409, "credential_revoked")

    def test_duplicate_cancel_message_is_idempotent(self):
        bp, _ = self._setup_cross("R-13")
        agr_no = bp["cross"]["agreement"]["agreement_no"]
        loan_no = bp["loan"]["loan_no"]
        cb, _ = self.A.apply_changeback({"request_id": "CB-4",
                                          "loan_no": loan_no})
        self.A.relay_outbox()
        change_no = cb["changeback"]["change_no"]
        payload = {
            "message_id": "MSG-CB-DUP-1", "change_no": change_no,
            "agreement_no": agr_no, "loan_no": loan_no, "rack_code": "R-13",
            "lender_cabinet": "A", "receiver_cabinet": "B",
            "credential_id": bp["cross"]["credential_id"],
        }
        s1, d1 = self.B.handle_cancel_decision(dict(payload))
        s2, d2 = self.B.handle_cancel_decision(dict(payload))  # same message id
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(d1["decision"], "waived")
        self.assertEqual(d2.get("idempotent"), True)
        # A duplicate with a fresh message id still converges to cancelled.
        payload["message_id"] = "MSG-CB-DUP-2"
        _, d3 = self.B.handle_cancel_decision(dict(payload))
        self.assertEqual(d3["agreement_status"], "cancelled")
        self.assertEqual(self.A.get_changeback(change_no)["status"],
                         "completed")

    def test_changeback_requires_live_cross_arrangement(self):
        self.cluster.seed([("R-20", "A")])
        local, _ = self.A.borrow_rack(
            {"request_id": "B-LOCAL", "rack": "R-20", "borrower": "b",
             "return_cabinet": "A"})
        self.expect_error(
            lambda: self.A.apply_changeback(
                {"request_id": "CB-X", "loan_no": local["loan"]["loan_no"]}),
            409, "no_cross_arrangement")
        # Unknown loan.
        self.expect_error(
            lambda: self.A.apply_changeback(
                {"request_id": "CB-Y", "loan_no": "LOAN-A-9999"}),
            404, "loan_not_found")


class MessageOrderAndRestartTests(ClusterTestCase):
    def test_late_agreement_push_does_not_resurrect_cancelled(self):
        self.cluster.seed([("R-30", "A")])
        bp = self.borrow_cross(rack="R-30", rid="B-ORDER")
        agr_no = bp["cross"]["agreement"]["agreement_no"]
        # Cancel completes first.
        cb, _ = self.A.apply_changeback(
            {"request_id": "CB-O", "loan_no": bp["loan"]["loan_no"]})
        self.A.relay_outbox()
        self.assertEqual(self.B.get_agreement(agr_no)["status"], "cancelled")
        # A late/duplicate agreement push (e.g. redelivery of the original
        # arrangement message) must not flip B back to active.
        s, data = self.B.handle_agreement_push({
            "message_id": "MSG-PUSH-LATE", "agreement_no": agr_no,
            "loan_no": bp["loan"]["loan_no"], "rack_code": "R-30",
            "lender_cabinet": "A", "receiver_cabinet": "B",
            "credential_id": bp["cross"]["credential_id"]})
        self.assertEqual(s, 200)
        self.assertEqual(data["status"], "cancelled")
        self.assertEqual(self.B.get_agreement(agr_no)["status"], "cancelled")

    def test_duplicate_settlement_does_not_double_count(self):
        self.cluster.seed([("R-31", "A")])
        bp = self.borrow_cross(rack="R-31", rid="B-SETTLE-DUP")
        self.receive_cross("R-SD", "R-31", self.cross_token(bp),
                           inspection="passed")
        self.B.relay_outbox()  # settlement delivered
        agr_no = bp["cross"]["agreement"]["agreement_no"]
        agr = self.A.get_agreement(agr_no)
        # Re-deliver the same settlement message id (at-least-once redelivery):
        # the internal inbox returns the stored response verbatim.
        outbox_row = self.B.conn.execute(
            "SELECT payload_json FROM outbox WHERE kind='settlement'").fetchone()
        payload = json_loads(outbox_row["payload_json"])
        s1, d1 = self.A.handle_settlement(dict(payload))
        s2, d2 = self.A.handle_settlement(dict(payload))
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(d1, d2)
        # A fresh message id carrying the same business settlement hits the
        # agreement-level idempotency guard.
        payload["message_id"] = "MSG-SETTLE-FRESH-DUP"
        s3, d3 = self.A.handle_settlement(dict(payload))
        self.assertEqual(s3, 200)
        self.assertTrue(d3.get("idempotent"))
        # Exactly one loan closed, rack still transferred_out (not duplicated).
        self.assertEqual(
            len(self.A.list_loans(rack="R-31")["loans"]), 1)
        self.assert_rack_status(self.A, "R-31", "transferred_out")

    def test_restart_preserves_state_and_queued_messages(self):
        import json
        self.cluster.seed([("R-40", "A"), ("R-41", "A")])
        # Rack 40: full cycle completed before restart.
        bp40 = self.borrow_cross(rack="R-40", rid="B-R40")
        self.receive_cross("R-R40", "R-40", self.cross_token(bp40),
                           inspection="passed")
        self.B.relay_outbox()
        # Rack 41: change-back requested but cancel never delivered.
        bp41 = self.borrow_cross(rack="R-41", rid="B-R41")
        cb41, _ = self.A.apply_changeback(
            {"request_id": "CB-R41", "loan_no": bp41["loan"]["loan_no"]})
        change41 = cb41["changeback"]["change_no"]

        # Simulate full restart of both cabinets from the same files.
        path_a = self.cluster.dir + "/cabinet-a.sqlite3"
        path_b = self.cluster.dir + "/cabinet-b.sqlite3"
        self.A.close()
        self.B.close()
        A2 = CabinetNode("A", path_a, secret=SECRET, auto_relay=False)
        B2 = CabinetNode("B", path_b, secret=SECRET, auto_relay=False)
        bus2 = FaultyTransport(InProcessTransport({"A": A2, "B": B2}))
        A2.transport = bus2
        B2.transport = bus2

        # Completed cycle survived.
        self.assertEqual(A2.get_rack("R-40")["status"], "transferred_out")
        self.assertEqual(B2.get_rack("R-40")["status"], "available")
        # Idempotency memory survived: same borrow request replays same loan.
        replay, st = A2.borrow_rack(
            {"request_id": "B-R40", "rack": "R-40", "borrower": "王同学",
             "return_cabinet": "B"})
        self.assertEqual(st, 201)
        self.assertEqual(replay["loan"]["loan_no"], bp40["loan"]["loan_no"])
        # Queued cancel message survived and resolves after restart relay.
        self.assertEqual(A2.get_changeback(change41)["status"], "pending")
        A2.relay_outbox()
        self.assertEqual(A2.get_changeback(change41)["status"], "completed")
        # No duplicate racks / receipts after restart.
        self.assertEqual(len(A2.list_racks()["racks"]), 2)
        self.assertEqual(len(B2.list_receipts()["receipts"]), 1)
        A2.close()
        B2.close()

    def test_credential_signature_secret_is_shared_per_deployment(self):
        # A token signed by a different deployment secret is rejected at B.
        other_A = CabinetNode("A", self.cluster.dir + "/other-a.sqlite3",
                             secret="different-secret", auto_relay=False)
        try:
            other_A.register_racks({"racks": [{"code": "R-50",
                                              "home_cabinet": "A"}]})
            payload, _ = other_A.borrow_rack(
                {"request_id": "B-SECRET", "rack": "R-50", "borrower": "b",
                 "return_cabinet": "B"})
            token = payload["cross"]["credential"]
            self.expect_error(
                lambda: self.B.receive_rack(
                    {"request_id": "R-SEC", "rack": "R-50", "credential": token,
                     "inspection": "passed"}),
                401, "credential_invalid")
        finally:
            other_A.close()


def json_loads(text):
    import json
    return json.loads(text)


if __name__ == "__main__":
    unittest.main()
