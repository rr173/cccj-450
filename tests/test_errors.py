"""Transport, validation and persistence tests."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest

from screenprint.server import App, build_server
from screenprint.storage import connect, init_db

from tests.harness import ApiClient, ServiceTestCase


class ErrorResponseTests(ServiceTestCase):
    def test_unknown_route_is_json_404(self):
        status, data = self.api.get("/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")

    def test_unsupported_method_is_json_405(self):
        for method in ("PUT", "DELETE", "PATCH"):
            status, data = self.api.request(method, "/works")
            self.assertEqual(status, 405, (method, data))
            self.assertEqual(data["error"]["code"], "method_not_allowed")

    def test_malformed_json_body(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/works", body=b"{not json",
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 400)
        data = json.loads(response.read())
        self.assertEqual(data["error"]["code"], "invalid_json")
        conn.close()

    def test_unknown_sheet_and_version_are_404(self):
        self.assertEqual(self.api.get("/sheets/none")[0], 404)
        self.assertEqual(self.api.get("/versions/999")[0], 404)
        self.assertEqual(self.api.get("/jobs/999")[0], 404)

    def test_duplicate_work_and_sheet_codes(self):
        self.make_work("W")
        status, data = self.api.post("/works", {"code": "W"})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "work_exists")
        self.add_sheet("A", "W", 1)
        status, data = self.api.post("/works/W/sheets", {"code": "A", "work": "W", "cells": 1})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "sheet_exists")

    def test_sheet_registration_work_must_match_url(self):
        self.make_work("A")
        self.make_work("B")
        status, data = self.api.post("/works/A/sheets",
                                     {"code": "S", "work": "B", "cells": 1})
        self.assertEqual(status, 400)
        # Body work may be omitted; the URL one is authoritative.
        status, data = self.api.post("/works/A/sheets", {"code": "T", "cells": 1})
        self.assertEqual(status, 201, data)
        self.assertEqual(data["work"], "A")

    def test_bad_work_code_rejected(self):
        status, data = self.api.post("/works", {"code": "bad code!"})
        self.assertEqual(status, 400)

    def test_status_requires_version_id(self):
        self.make_work("W")
        self.add_sheet("A", "W", 1)
        status, data = self.api.get("/sheets/A/status")
        self.assertEqual(status, 400)

    def test_batch_limit(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        names = [f"S{i}" for i in range(501)]
        status, data = self.api.post(f"/versions/{v['id']}/jobs", {"sheets": names})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "invalid_request")

    def test_retracting_pending_version_is_rejected(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        status, data = self.api.post(f"/versions/{v['id']}/retract")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "not_approved")

    def test_double_approve_and_double_retract(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        status, data = self.api.post(f"/versions/{v['id']}/approve")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "already_approved")
        self.api.post(f"/versions/{v['id']}/retract")
        status, data = self.api.post(f"/versions/{v['id']}/retract")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "already_retracted")


class PersistenceTests(unittest.TestCase):
    def test_state_survives_reopening_the_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/shop.sqlite3"
            init_db(path)
            server = build_server("127.0.0.1", 0, path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            api = ApiClient("127.0.0.1", port)
            try:
                self.assertEqual(api.post("/works", {"code": "W"})[0], 201)
                _, version = api.post("/works/W/versions", {
                    "cells": 1, "screens": [{"color": 7, "cells": [0]}]
                })
                api.post(f"/versions/{version['id']}/approve")
                api.post("/works/W/sheets", {"code": "A", "work": "W", "cells": 1})
                _, job = api.post(f"/versions/{version['id']}/jobs", {"sheets": ["A"]})
                status, printed = api.post(f"/jobs/{job['id']}/print",
                                           {"sheet": "A", "seq": 1, "scan_id": "p1"})
                self.assertEqual(status, 200)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                server.app.conn.close()

            init_db(path)
            server2 = build_server("127.0.0.1", 0, path)
            port2 = server2.server_address[1]
            thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
            thread2.start()
            api2 = ApiClient("127.0.0.1", port2)
            try:
                sheet = api2.get("/sheets/A")[1]
                self.assertEqual(sheet["stacks"], [[7]])
                # The same scan id is still refused after a restart.
                status, data = api2.post(f"/jobs/{job['id']}/print",
                                         {"sheet": "A", "seq": 1, "scan_id": "p1"})
                self.assertEqual(status, 409)
                self.assertEqual(data["error"]["code"], "duplicate_scan")
                # The job was persisted and can be delivered.
                status, delivered = api2.post(f"/jobs/{job['id']}/deliver",
                                              {"sheet": "A"})
                self.assertEqual(status, 200, delivered)
            finally:
                server2.shutdown()
                server2.server_close()
                thread2.join(timeout=5)
                server2.app.conn.close()


if __name__ == "__main__":
    unittest.main()
