"""Standard-library HTTP service for one rack-turnover cabinet.

Run two instances, one per cabinet, each with its own database and port::

    python3 -m rackflow.server --cabinet A --db data/jia.sqlite3 \
        --port 8101 --secret shop-secret \
        --peer B=http://127.0.0.1:8102 --seed rack_roster.json

    python3 -m rackflow.server --cabinet B --db data/yi.sqlite3 \
        --port 8102 --secret shop-secret \
        --peer A=http://127.0.0.1:8101 --seed rack_roster.json

The two processes may be stopped independently.  Internal ``/internal/*``
routes are authenticated with the shared ``X-Rackflow-Secret`` header; the
clerk-facing API needs no auth in this shop-floor deployment.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .model import CABINETS
from .node import DEFAULT_SECRET, CabinetNode
from .storage import init_db
from .transport import HttpTransport

LOG = logging.getLogger("rackflow.server")

MAX_BODY_BYTES = 2 * 1024 * 1024


class App:
    def __init__(self, node: CabinetNode):
        self.node = node
        self.lock = threading.RLock()

    # ---- entry point ----------------------------------------------------
    def dispatch(self, method: str, raw_path: str, body_bytes: bytes,
                 headers=None):
        parsed = urlparse(raw_path)
        parts = [p for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        body = self._parse_body(body_bytes)
        with self.lock:
            try:
                return self._route(method, parts, query, body, headers or {})
            except Exception as exc:  # RackError is handled by the server too
                from .errors import RackError
                if isinstance(exc, RackError):
                    return exc.to_dict(), exc.status
                LOG.error("unhandled error\n%s", traceback.format_exc())
                return ({"error": {"code": "internal_error",
                                   "message": "柜服务内部错误"}}, 500)

    @staticmethod
    def _parse_body(body_bytes: bytes):
        if not body_bytes:
            return None
        try:
            return json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            from .errors import RackError
            raise RackError(400, "invalid_json", "请求体必须是合法 JSON")

    def relay(self) -> dict:
        with self.lock:
            return self.node.relay_outbox()

    # ---- routing --------------------------------------------------------
    def _route(self, method, parts, query, body, headers):
        n = len(parts)
        node = self.node

        if method == "GET" and parts == ["health"]:
            return {"status": "ok", "cabinet": node.cabinet,
                    "cabinet_name": node.display_name}, 200

        # cabinet-to-cabinet protocol: /internal/<resource>[/<action>]
        if parts and parts[0] == "internal":
            path = "/" + "/".join(parts)
            if method == "POST":
                # internal_dispatch speaks the transport convention
                # (status, payload); the App/Handler layer uses (payload, status).
                status, payload = node.internal_dispatch(
                    path, body if body is not None else {}, headers)
                return payload, status
            if method == "GET" and path == "/internal/ping":
                status, payload = node.internal_dispatch("/internal/ping", {}, headers)
                return payload, status
            from .errors import RackError
            raise RackError(405, "method_not_allowed", "柜间接口不支持此方法")

        # opening / operations
        if parts == ["admin", "racks"] and method == "POST":
            return node.register_racks(body), 200
        if parts == ["admin", "relay"] and method == "POST":
            return node.relay_outbox(), 200
        if parts == ["admin", "outbox"] and method == "GET":
            return node.list_outbox(), 200

        if parts == ["racks"]:
            if method == "GET":
                status = (query.get("status") or [None])[0]
                return node.list_racks(status), 200
            from .errors import RackError
            raise RackError(405, "method_not_allowed", "该资源不支持此方法")
        if parts and parts[0] == "racks" and n >= 2:
            code = parts[1]
            if n == 2 and method == "GET":
                return node.get_rack(code), 200
            if n == 3 and method == "POST":
                if parts[2] == "receive":
                    return node.receive_rack(body, path_rack=code)
                if parts[2] == "reinspect":
                    return node.reinspect_rack(code, body)
            from .errors import RackError
            raise RackError(405, "method_not_allowed", "该架资源不支持此方法")

        if parts == ["receives"] and method == "POST":
            return node.receive_rack(body)
        if parts == ["receipts"] and method == "GET":
            return node.list_receipts(), 200
        if parts and parts[0] == "receipts" and n == 2 and method == "GET":
            return node.get_receipt(parts[1]), 200

        if parts == ["loans"]:
            if method == "POST":
                return node.borrow_rack(body)
            if method == "GET":
                return node.list_loans(
                    rack=(query.get("rack") or [None])[0],
                    status=(query.get("status") or [None])[0]), 200
            from .errors import RackError
            raise RackError(405, "method_not_allowed", "该资源不支持此方法")
        if parts and parts[0] == "loans" and n >= 2:
            loan_no = parts[1]
            if n == 2 and method == "GET":
                return node.get_loan(loan_no), 200
            if n == 3 and parts[2] == "cross-arrange" and method == "POST":
                return node.arrange_cross(loan_no, body)
            from .errors import RackError
            raise RackError(405, "method_not_allowed", "该借单资源不支持此方法")

        if parts == ["changebacks"]:
            if method == "POST":
                return node.apply_changeback(body)
            if method == "GET":
                return node.list_changebacks(
                    loan_no=(query.get("loan_no") or [None])[0]), 200
            from .errors import RackError
            raise RackError(405, "method_not_allowed", "该资源不支持此方法")
        if parts and parts[0] == "changebacks" and n == 2 and method == "GET":
            return node.get_changeback(parts[1]), 200

        if parts == ["agreements"] and method == "GET":
            return node.list_agreements(), 200
        if parts and parts[0] == "agreements" and n == 2 and method == "GET":
            return node.get_agreement(parts[1]), 200

        if parts == ["events"] and method == "GET":
            raw_limit = (query.get("limit") or ["100"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                limit = 100
            return node.list_events(rack=(query.get("rack") or [None])[0],
                                    limit=limit), 200

        from .errors import RackError
        if parts and parts[0] in {"racks", "receives", "receipts", "loans",
                                   "changebacks", "agreements", "events",
                                   "admin", "internal"}:
            raise RackError(405, "method_not_allowed", "该资源不支持此方法")
        raise RackError(404, "not_found", f"接口不存在: /{'/'.join(parts)}")


class Handler(BaseHTTPRequestHandler):
    server_version = "rackflow/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            from .errors import RackError
            raise RackError(400, "invalid_request", "Content-Length 不合法")
        if length > MAX_BODY_BYTES:
            from .errors import RackError
            raise RackError(413, "body_too_large", "请求体过大")
        return self.rfile.read(length) if length else b""

    def _handle(self, method: str):
        from .errors import RackError
        try:
            body = self._read_body()
            headers = {k: v for k, v in self.headers.items()}
            result, status = self.app.dispatch(method, self.path, body, headers)
        except RackError as exc:
            result, status = exc.to_dict(), exc.status
        except Exception:
            LOG.error("transport error\n%s", traceback.format_exc())
            result, status = (
                {"error": {"code": "internal_error", "message": "柜服务内部错误"}},
                500,
            )
        self._respond(status, result)

    def _respond(self, status: int, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._handle("PATCH")

    def log_message(self, fmt, *args):
        LOG.info("%s %s", self.address_string(), fmt % args)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, app: App):
        super().__init__(address, Handler)
        self.app = app
        self.relay_interval = 0.0
        self._relay_stopping = threading.Event()
        self._relay_thread: threading.Thread | None = None

    def start_relay_loop(self, interval: float) -> None:
        self.relay_interval = float(interval)
        if self.relay_interval <= 0:
            return

        def loop():
            while not self._relay_stopping.wait(self.relay_interval):
                try:
                    self.app.relay()
                except Exception:
                    LOG.exception("background relay failed")

        self._relay_thread = threading.Thread(
            target=loop, name="rackflow-relay", daemon=True)
        self._relay_thread.start()

    def stop_relay_loop(self) -> None:
        self._relay_stopping.set()


def load_seed_file(path: str, node: CabinetNode) -> dict:
    """Load an opening roster JSON and register this cabinet's own racks.

    The roster may be ``{"racks": [{"code": "R-01", "home_cabinet": "A"}, ...]}``
    or a bare list of such entries.  Entries whose home is another cabinet are
    skipped: each rack has exactly one opening归属 and each node only seeds
    the racks that open at its own cabinet.
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    entries = data.get("racks", data) if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise ValueError("seed 文件必须是架号列表或 {'racks': [...]}")
    mine = [e for e in entries
            if isinstance(e, dict) and e.get("home_cabinet", node.cabinet) == node.cabinet]
    skipped = [e.get("code") for e in entries
               if isinstance(e, dict) and e.get("home_cabinet", node.cabinet) != node.cabinet]
    if mine:
        node.register_racks({"racks": mine})
    return {"seeded": [e.get("code") for e in mine], "skipped_other_cabinet": skipped}


def build_server(cabinet: str, db_path: str, host: str = "127.0.0.1",
                 port: int = 0, secret: str = DEFAULT_SECRET,
                 peers: dict[str, str] | None = None,
                 relay_interval: float = 0.0,
                 seed_path: str | None = None,
                 transport=None) -> Server:
    init_db(db_path)
    if transport is None:
        transport = HttpTransport(peers or {}, secret=secret)
    node = CabinetNode(cabinet, db_path, secret=secret, transport=transport,
                        auto_relay=True)
    if seed_path:
        info = load_seed_file(seed_path, node)
        LOG.info("seed %s: %s", cabinet, info)
    app = App(node)
    server = Server((host, port), app)
    server.start_relay_loop(relay_interval)
    return server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="丝网印房烘干架周转柜服务（单柜）")
    parser.add_argument("--cabinet", required=True, choices=CABINETS,
                        help="本柜编号：A=甲柜，B=乙柜")
    parser.add_argument("--db", required=True, help="本柜 SQLite 数据库路径（两柜必须不同）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8101)
    parser.add_argument("--secret", default=None,
                        help="柜间共享密钥；默认取环境变量 RACKFLOW_SECRET 或内置开发密钥")
    parser.add_argument("--peer", action="append", default=[],
                        metavar="CAB=URL",
                        help="对柜地址，可多次，例如 --peer B=http://127.0.0.1:8102")
    parser.add_argument("--seed", default=None, help="开张架号名册 JSON")
    parser.add_argument("--relay-interval", type=float, default=2.0,
                        help="后台重试 outbox 的秒数；0 关闭（默认 2 秒）")
    parser.add_argument("--init-only", action="store_true",
                        help="只建库/导入 seed 后退出")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    secret = args.secret or os.environ.get(
        "RACKFLOW_SECRET", DEFAULT_SECRET)
    peers: dict[str, str] = {}
    for item in args.peer:
        if "=" not in item:
            parser.error(f"--peer 需要 CAB=URL 形式，收到 {item!r}")
        cab, url = item.split("=", 1)
        if cab not in CABINETS:
            parser.error(f"--peer 柜号必须是 {CABINETS}，收到 {cab!r}")
        peers[cab] = url.rstrip("/")

    init_db(args.db)
    if args.init_only:
        node = CabinetNode(args.cabinet, args.db, secret=secret)
        if args.seed:
            info = load_seed_file(args.seed, node)
            print(f"initialised {args.db} cabinet={args.cabinet} seed={info}")
        else:
            print(f"initialised {args.db} cabinet={args.cabinet}")
        node.close()
        return 0

    server = build_server(
        args.cabinet, args.db, host=args.host, port=args.port, secret=secret,
        peers=peers, relay_interval=args.relay_interval, seed_path=args.seed)
    actual_port = server.server_address[1]
    print(f"rack cabinet {args.cabinet} listening on "
          f"http://{args.host}:{actual_port} db={args.db} peers={peers}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_relay_loop()
        server.shutdown()
        server.server_close()
        server.app.node.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
