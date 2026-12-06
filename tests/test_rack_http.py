"""HTTP wiring tests for the two live rack cabinet servers.

These use real sockets and the production ``HttpTransport`` (not the in-process
bus), including the shared-secret internal protocol and a threaded race at the
receiving cabinet.
"""

from __future__ import annotations

import json
import threading
import unittest
from threading import Barrier

from tests.rack_harness import SECRET, HttpRackPair


class HttpRackBase(unittest.TestCase):
    def setUp(self):
        self.pair = HttpRackPair()
        self.a = self.pair.api_a
        self.b = self.pair.api_b

    def tearDown(self):
        self.pair.close()

    def borrow_cross_http(self, api, rack, ret, rid, borrower="学生"):
        status, data = api.post("/loans", {
            "request_id": rid, "rack": rack, "borrower": borrower,
            "return_cabinet": ret})
        self.assertEqual(status, 201, data)
        return data


class HttpContractTests(HttpRackBase):
    def test_health_and_json_error_shape(self):
        status, data = self.a.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["cabinet"], "A")
        status, data = self.a.get("/racks/NO-SUCH")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "rack_not_found")
        # Malformed JSON body through a raw connection.
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.pair.port_a, timeout=5)
        conn.request("POST", "/loans", body=b"{not-json",
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode())
        self.assertEqual(resp.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_json")
        conn.close()

        status, data = self.a.get("/no/such/path")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")
        status, data = self.a.request("DELETE", "/racks/R-01")
        self.assertEqual(status, 405)
        self.assertEqual(data["error"]["code"], "method_not_allowed")

    def test_internal_endpoints_require_shared_secret(self):
        body = {"message_id": "MSG-AUTH-1", "agreement_no": "AGR-X-1",
                "loan_no": "LOAN-X-1", "rack_code": "R-X",
                "lender_cabinet": "A", "receiver_cabinet": "B",
                "credential_id": "CRD-X-1"}
        status, data = self.b.post("/internal/agreements/push", body)
        self.assertEqual(status, 401)
        self.assertEqual(data["error"]["code"], "unauthorized")
        status, data = self.b.post("/internal/agreements/push", body,
                                   headers={"X-Rackflow-Secret": "wrong"})
        self.assertEqual(status, 401)
        status, data = self.b.post("/internal/agreements/push", body,
                                   headers={"X-Rackflow-Secret": SECRET})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])


class HttpCrossFlowTests(HttpRackBase):
    def test_real_http_cross_flow_with_automatic_relay(self):
        self.pair.seed([("R-01", "A")])
        loan = self.borrow_cross_http(self.a, "R-01", "B", "HTTP-B1")
        # auto_relay inside the borrow request pushed the agreement over HTTP.
        self.assertEqual(loan["cross"]["sync"], "sent", loan["cross"])
        agr_no = loan["cross"]["agreement"]["agreement_no"]
        status, agr = self.b.get(f"/agreements/{agr_no}")
        self.assertEqual(status, 200, agr)
        self.assertEqual(agr["status"], "active")

        # B receives with the carried credential, inspection passed.
        status, recv = self.b.post(f"/racks/R-01/receive", {
            "request_id": "HTTP-R1", "credential": loan["cross"]["credential"],
            "inspection": "passed", "inspector": "乙柜李员"})
        self.assertEqual(status, 201, recv)
        self.assertEqual(recv["rack"]["status"], "available")
        # The receive request auto-relays the settlement to A over HTTP.
        # A manual flush is a no-op once everything is sent (it is also the
        # retry path after a cabinet outage).
        relay = self.pair.relay("B")
        self.assertIsInstance(relay["delivered"], list)
        status, outbox = self.b.get("/admin/outbox")
        settlement_msgs = [m for m in outbox["messages"] if m["kind"] == "settlement"]
        self.assertTrue(settlement_msgs)
        self.assertEqual(settlement_msgs[0]["status"], "sent")
        status, rack_a = self.a.get("/racks/R-01")
        self.assertEqual(status, 200)
        self.assertEqual(rack_a["status"], "transferred_out")
        self.assertEqual(rack_a["location_cabinet"], "B")
        status, loan_a = self.a.get(f"/loans/{loan['loan']['loan_no']}")
        self.assertEqual(loan_a["status"], "closed_cross")
        self.assertEqual(loan_a["close_detail"]["return_cabinet"], "B")

    def test_restart_cabinet_keeps_persistent_state(self):
        self.pair.seed([("R-02", "A")])
        loan = self.borrow_cross_http(self.a, "R-02", "A", "HTTP-LOCAL-1")
        self.pair.restart_cabinet("A")
        status, data = self.a.get(f"/loans/{loan['loan']['loan_no']}")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["status"], "active")
        status, rack = self.a.get("/racks/R-02")
        self.assertEqual(rack["status"], "on_loan")

    def test_http_changeback_completes_with_automatic_relay(self):
        self.pair.seed([("R-06", "A")])
        loan = self.borrow_cross_http(self.a, "R-06", "B", "HTTP-CB-B1")
        loan_no = loan["loan"]["loan_no"]
        agr_no = loan["cross"]["agreement"]["agreement_no"]
        # Apply the change-back at A; the node auto-relays the cancellation to B
        # inside the request, so it should already be completed on response.
        status, cb = self.a.post("/changebacks", {
            "request_id": "HTTP-CB-1", "loan_no": loan_no,
            "reason": "改回甲柜"})
        self.assertEqual(status, 201, cb)
        self.assertEqual(cb["changeback"]["status"], "completed", cb)
        status, agr_b = self.b.get(f"/agreements/{agr_no}")
        self.assertEqual(agr_b["status"], "cancelled")
        status, loan_a = self.a.get(f"/loans/{loan_no}")
        self.assertEqual(loan_a["return_cabinet"], "A")
        # Replaying the same request id returns the first result.
        status, cb2 = self.a.post("/changebacks", {
            "request_id": "HTTP-CB-1", "loan_no": loan_no,
            "reason": "改回甲柜"})
        self.assertEqual(status, 201)
        self.assertEqual(cb2["changeback"]["change_no"],
                         cb["changeback"]["change_no"])
        # Same request id with changed content is rejected.
        status, conflict = self.a.post("/changebacks", {
            "request_id": "HTTP-CB-1", "loan_no": "LOAN-A-9999",
            "reason": "换内容"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "request_id_conflict")


class ThreadedRaceHttpTests(HttpRackBase):
    def _race_round(self, rack: str, round_no: int):
        self.pair.seed([(rack, "A")])
        loan = self.borrow_cross_http(
            self.a, rack, "B", f"RACE-B-{round_no}")
        token = loan["cross"]["credential"]
        agr_no = loan["cross"]["agreement"]["agreement_no"]
        cid = loan["cross"]["credential_id"]
        loan_no = loan["loan"]["loan_no"]

        barrier = Barrier(2)
        outcomes = {}

        def do_receive():
            barrier.wait(timeout=10)
            status, data = self.b.post(f"/racks/{rack}/receive", {
                "request_id": f"RACE-R-{round_no}", "credential": token,
                "inspection": "passed"})
            outcomes["receive"] = (status, data)

        def do_cancel():
            barrier.wait(timeout=10)
            status, data = self.b.post(
                "/internal/changebacks/decision", {
                    "message_id": f"MSG-RACE-CB-{round_no}",
                    "change_no": f"CB-A-RACE-{round_no}",
                    "agreement_no": agr_no, "loan_no": loan_no,
                    "rack_code": rack, "lender_cabinet": "A",
                    "receiver_cabinet": "B", "credential_id": cid},
                headers={"X-Rackflow-Secret": SECRET})
            outcomes["cancel"] = (status, data)

        t1 = threading.Thread(target=do_receive)
        t2 = threading.Thread(target=do_cancel)
        t1.start(); t2.start()
        t1.join(timeout=15); t2.join(timeout=15)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

        r_status, r_data = outcomes["receive"]
        c_status, c_data = outcomes["cancel"]
        self.assertEqual(c_status, 200, c_data)
        decision = c_data["decision"]
        if r_status == 201:
            # Receive committed first -> cancellation must be refused.
            self.assertEqual(decision, "already_received")
            self.assertEqual(r_data["agreement"]["status"], "received")
            status, rack_b = self.b.get(f"/racks/{rack}")
            self.assertEqual(rack_b["status"], "available")
        else:
            # Cancellation committed first -> old credential rejected.
            self.assertEqual(r_status, 409)
            self.assertEqual(r_data["error"]["code"], "credential_revoked")
            self.assertEqual(decision, "waived")
            status, agr_b = self.b.get(f"/agreements/{agr_no}")
            self.assertEqual(agr_b["status"], "cancelled")

    def test_three_concurrent_races_always_have_one_winner(self):
        for i, rack in enumerate(("R-70", "R-71", "R-72"), start=1):
            self._race_round(rack, i)


if __name__ == "__main__":
    unittest.main()
