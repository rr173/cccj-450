"""Shared test harness: a live HTTP server on an ephemeral port."""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest

from screenprint.server import build_server


class ApiClient:
    def __init__(self, host, port):
        self.host = host
        self.port = port

    def request(self, method, path, body=None):
        payload = None
        headers = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            data = json.loads(raw.decode("utf-8")) if raw else None
            return response.status, data
        finally:
            conn.close()

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body)


class ServiceTestCase(unittest.TestCase):
    """Each test gets a fresh database and a live server thread."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test.sqlite3")
        cls.server = build_server("127.0.0.1", 0, cls.db_path)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.server.app.conn.close()
        cls.tmpdir.cleanup()

    def setUp(self):
        # Fresh state per test without restarting the server.
        self.api = ApiClient("127.0.0.1", self.port)
        with self.server.app.lock:
            conn = self.server.app.conn
            conn.execute("BEGIN IMMEDIATE")
            for table in ("billing_bill_snapshots", "billing_corrections",
                          "billing_payments",
                          "billing_scan_owners",
                          "billing_rates", "billing_entries", "billing_sessions",
                          "billing_idempotency", "counters", "clubs",
                          "mix_confirmations", "mix_sheet_links", "mix_moves",
                          "mix_lot_events", "mix_lots", "mix_groups",
                          "sheet_layers", "print_events", "job_sheets", "sheets",
                          "jobs", "version_screens", "versions", "works"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("COMMIT")

    # helpers ----------------------------------------------------------
    def make_work(self, code, title=None):
        status, data = self.api.post("/works", {"code": code, "title": title})
        self.assertEqual(status, 201, data)
        return data

    def make_version(self, work, screens, cells=None, label=None):
        if cells is None:
            cells = 1 + max((c for s in screens for c in s["cells"]), default=0)
        body = {"cells": cells, "screens": screens}
        if label is not None:
            body["label"] = label
        status, data = self.api.post(f"/works/{work}/versions", body)
        self.assertEqual(status, 201, data)
        return data

    def approve(self, version_id):
        status, data = self.api.post(f"/versions/{version_id}/approve")
        self.assertEqual(status, 200, data)
        return data

    def add_sheet(self, code, work, cells):
        status, data = self.api.post(f"/works/{work}/sheets",
                                     {"code": code, "work": work, "cells": cells})
        self.assertEqual(status, 201, data)
        return data

    def claim(self, version_id, sheets, expect=201, return_status=False):
        status, data = self.api.post(f"/versions/{version_id}/jobs", {"sheets": sheets})
        self.assertEqual(status, expect, data)
        return (status, data) if return_status else data

    def print_screen(self, job_id, sheet, seq, scan):
        return self.api.post(f"/jobs/{job_id}/print",
                             {"sheet": sheet, "seq": seq, "scan_id": scan})

    def print_all(self, job_id, sheet, total, tag):
        # Scan ids are globally unique by rule: fresh printings need fresh ids,
        # including across a job replaced by a correction.
        for seq in range(1, total + 1):
            scan = f"{sheet}-{tag}-job{job_id}-{seq}"
            status, data = self.print_screen(job_id, sheet, seq, scan)
            self.assertEqual(status, 200, (seq, data))
        return data

    def deliver(self, job_id, sheet, expect=200):
        status, data = self.api.post(f"/jobs/{job_id}/deliver", {"sheet": sheet})
        self.assertEqual(status, expect, data)
        return data

    def sheet(self, code):
        status, data = self.api.get(f"/sheets/{code}")
        self.assertEqual(status, 200, data)
        return data
