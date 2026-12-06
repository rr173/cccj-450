"""Shared harness for rack-turnover tests.

Two flavours:

* :class:`RackCluster` — two in-process ``CabinetNode`` instances whose
  cabinet-to-cabinet calls go through a :class:`FaultyTransport` bus.  Tests
  can script drops/partitions, pump the outbox explicitly and orchestrate
  late / duplicate / out-of-order delivery deterministically.
* :class:`HttpRackPair` — two real HTTP servers (one per cabinet) on ephemeral
  ports with the production ``HttpTransport`` wiring; supports stopping and
  restarting one cabinet on the same port/database to simulate an outage.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import tempfile
import threading
import time

from rackflow.node import CabinetNode
from rackflow.server import build_server
from rackflow.transport import FaultyTransport, InProcessTransport

SECRET = "rack-test-secret"


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class RackHttpClient:
    def __init__(self, port: int, host: str = "127.0.0.1", timeout: float = 10):
        self.host = host
        self.port = port
        self.timeout = timeout

    def request(self, method, path, body=None, headers=None):
        payload = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            response = conn.getresponse()
            raw = response.read()
            data = json.loads(raw.decode("utf-8")) if raw else None
            return response.status, data
        finally:
            conn.close()

    def get(self, path, headers=None):
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None):
        return self.request("POST", path, body, headers=headers)


class RackCluster:
    """Two independent cabinet nodes sharing a fault-injectable in-proc bus."""

    def __init__(self, workdir: str | None = None, secret: str = SECRET):
        self._tmp = tempfile.TemporaryDirectory() if workdir is None else None
        self.dir = workdir or self._tmp.name
        self.secret = secret
        os.makedirs(self.dir, exist_ok=True)
        self.A = CabinetNode("A", os.path.join(self.dir, "cabinet-a.sqlite3"),
                             secret=secret, auto_relay=False)
        self.B = CabinetNode("B", os.path.join(self.dir, "cabinet-b.sqlite3"),
                             secret=secret, auto_relay=False)
        self.bus = FaultyTransport(InProcessTransport({"A": self.A, "B": self.B}))
        self.A.transport = self.bus
        self.B.transport = self.bus

    # -- setup helpers ---------------------------------------------------
    def seed(self, racks):
        """racks: iterable of (code, home) or codes (home defaults to A/B)."""
        by_cab = {"A": [], "B": []}
        for item in racks:
            if isinstance(item, tuple):
                code, home = item
            else:
                code, home = item, "A"
            by_cab[home].append({"code": code, "home_cabinet": home})
        if by_cab["A"]:
            self.A.register_racks({"racks": by_cab["A"]})
        if by_cab["B"]:
            self.B.register_racks({"racks": by_cab["B"]})

    # -- relay / fault controls ------------------------------------------
    def set_fault(self, policy):
        self.bus.set_policy(policy)

    def clear_fault(self):
        self.bus.set_policy(None)

    def relay(self):
        return {"A": self.A.relay_outbox(), "B": self.B.relay_outbox()}

    def relay_cabinet(self, cab: str):
        return getattr(self, cab).relay_outbox()

    def close(self):
        self.A.close()
        self.B.close()
        if self._tmp is not None:
            self._tmp.cleanup()


class HttpRackPair:
    """Two live rackflow HTTP servers with real network peer calls."""

    def __init__(self, workdir: str | None = None, secret: str = SECRET):
        self._tmp = tempfile.TemporaryDirectory() if workdir is None else None
        self.dir = workdir or self._tmp.name
        self.secret = secret
        os.makedirs(self.dir, exist_ok=True)
        self.port_a = free_port()
        self.port_b = free_port()
        self.api_a = RackHttpClient(self.port_a)
        self.api_b = RackHttpClient(self.port_b)
        self.srv_a = self._start("A", self.port_a,
                                 peers={"B": f"http://127.0.0.1:{self.port_b}"})
        self.srv_b = self._start("B", self.port_b,
                                 peers={"A": f"http://127.0.0.1:{self.port_a}"})
        self.thread_a = threading.Thread(target=self.srv_a.serve_forever, daemon=True)
        self.thread_b = threading.Thread(target=self.srv_b.serve_forever, daemon=True)
        self.thread_a.start()
        self.thread_b.start()
        self._wait_health(self.api_a, "A")
        self._wait_health(self.api_b, "B")

    def _start(self, cab, port, peers):
        return build_server(
            cab, os.path.join(self.dir, f"cabinet-{cab.lower()}.sqlite3"),
            host="127.0.0.1", port=port, secret=self.secret, peers=peers,
            relay_interval=0.0)

    @staticmethod
    def _wait_health(api: RackHttpClient, cab: str, timeout: float = 10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                status, data = api.get("/health")
                if status == 200 and data.get("cabinet") == cab:
                    return
            except OSError as exc:
                last = exc
            time.sleep(0.05)
        raise RuntimeError(f"cabinet {cab} did not become healthy: {last}")

    def seed(self, racks):
        by_cab = {"A": [], "B": []}
        for item in racks:
            if isinstance(item, tuple):
                code, home = item
            else:
                code, home = item, "A"
            by_cab[home].append(code)
        if by_cab["A"]:
            status, data = self.api_a.post(
                "/admin/racks", {"racks": [{"code": c, "home_cabinet": "A"}
                                           for c in by_cab["A"]]})
            assert status == 200, data
        if by_cab["B"]:
            status, data = self.api_b.post(
                "/admin/racks", {"racks": [{"code": c, "home_cabinet": "B"}
                                           for c in by_cab["B"]]})
            assert status == 200, data

    def restart_cabinet(self, cab: str):
        """Stop one server instance and restart it on the same port with the
        same database (simulates a cabinet outage + reboot).  Safe to call
        after :meth:`stop_cabinet`."""
        srv = self.srv_a if cab == "A" else self.srv_b
        api = self.api_a if cab == "A" else self.api_b
        try:
            srv.shutdown()
            srv.server_close()
            srv.app.node.close()
        except Exception:
            pass
        time.sleep(0.1)
        port = self.port_a if cab == "A" else self.port_b
        peers = ({"B": f"http://127.0.0.1:{self.port_b}"} if cab == "A"
                 else {"A": f"http://127.0.0.1:{self.port_a}"})
        new_srv = self._start(cab, port, peers)
        thread = threading.Thread(target=new_srv.serve_forever, daemon=True)
        thread.start()
        if cab == "A":
            self.srv_a, self.thread_a = new_srv, thread
        else:
            self.srv_b, self.thread_b = new_srv, thread
        self._wait_health(api, cab)
        return new_srv

    def stop_cabinet(self, cab: str):
        srv = self.srv_a if cab == "A" else self.srv_b
        srv.shutdown()
        srv.server_close()
        srv.app.node.close()

    def relay(self, cab: str):
        api = self.api_a if cab == "A" else self.api_b
        status, data = api.post("/admin/relay", {})
        assert status == 200, data
        return data

    def close(self):
        for srv, thread in ((self.srv_a, self.thread_a), (self.srv_b, self.thread_b)):
            try:
                srv.shutdown()
                srv.server_close()
                srv.app.node.close()
            except Exception:
                pass
            thread.join(timeout=5)
        if self._tmp is not None:
            self._tmp.cleanup()
