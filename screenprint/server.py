"""Standard-library HTTP API for the screen-printing shop.

Run:
    python3 -m screenprint.server --db shop.sqlite3 --port 8080

Design notes:
* JSON in, JSON out; every mutation is one ``BEGIN IMMEDIATE`` transaction in
  the service layer, so concurrent requests are applied in complete order.
* The whole application shares one SQLite connection guarded by a re-entrant
  lock.  This is a shop-floor service, not a high-throughput web farm; the
  guard keeps reads from observing a transaction halfway through.
* Business errors use ``{"error": {"code": ..., "message": ..., "details": ...}}``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import isolation, service, settlement
from .domain import DomainError
from .storage import connect, init_db

LOG = logging.getLogger("screenprint")

MAX_BODY_BYTES = 2 * 1024 * 1024


class App:
    def __init__(self, conn):
        self.conn = conn
        self.lock = threading.RLock()

    # ---- dispatch -------------------------------------------------------
    def dispatch(self, method: str, raw_path: str, body_bytes: bytes):
        parsed = urlparse(raw_path)
        parts = [p for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        body = self._parse_body(body_bytes)
        with self.lock:
            try:
                return self._route(method, parts, query, body)
            except DomainError as exc:
                return exc.to_dict(), exc.status
            except Exception:
                LOG.error("unhandled error\n%s", traceback.format_exc())
                return (
                    {"error": {"code": "internal_error", "message": "服务器内部错误"}},
                    500,
                )

    @staticmethod
    def _parse_body(body_bytes: bytes):
        if not body_bytes:
            return None
        try:
            return json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise DomainError(400, "invalid_json", "请求体必须是合法 JSON")

    @staticmethod
    def _int_part(value: str, name: str) -> int:
        if not value.isdigit():
            raise DomainError(400, "invalid_request", f"{name} 必须是正整数")
        number = int(value)
        if number < 1:
            raise DomainError(400, "invalid_request", f"{name} 必须是正整数")
        return number

    def _route(self, method, parts, query, body):
        n = len(parts)

        if method == "GET" and parts == ["health"]:
            return {"status": "ok"}, 200

        if method == "GET" and parts == ["works"]:
            return self._list_works(), 200
        if parts and parts[0] == "works":
            if n == 1 and method == "POST":
                work_code = (body or {}).get("code") if isinstance(body, dict) else None
                return service.create_work(self.conn, work_code, body), 201
            if n == 2 and method == "GET":
                return service.get_work(self.conn, parts[1]), 200
            if n == 3 and parts[2] == "versions" and method == "POST":
                return service.create_version(self.conn, parts[1], body), 201
            if n == 3 and parts[2] == "sheets" and method == "POST":
                sheet_code = (body or {}).get("code") if isinstance(body, dict) else None
                return service.register_sheet(self.conn, sheet_code, body, parts[1]), 201

        if parts and parts[0] == "versions":
            if n == 2 and method == "GET":
                return service.get_version(self.conn, self._int_part(parts[1], "version_id")), 200
            if n == 3 and method == "POST":
                version_id = self._int_part(parts[1], "version_id")
                if parts[2] == "approve":
                    return service.approve_version(self.conn, version_id), 200
                if parts[2] == "retract":
                    return service.retract_version(self.conn, version_id, body), 200
                if parts[2] == "jobs":
                    return service.create_job(self.conn, version_id, body), 201
        if parts and parts[0] == "sheets":
            if n == 2 and method == "GET":
                return service.get_sheet(self.conn, parts[1]), 200
            if n == 3 and parts[2] == "status" and method == "GET":
                raw_version = (query.get("version_id") or [None])[0]
                if not raw_version or not raw_version.isdigit():
                    raise DomainError(400, "invalid_request", "需要 ?version_id=")
                return service.sheet_status(self.conn, parts[1], int(raw_version)), 200

        if parts and parts[0] == "jobs":
            if n == 1 and method == "GET":
                raw_version = (query.get("version_id") or [None])[0]
                version_id = None
                if raw_version is not None:
                    if not raw_version.isdigit():
                        raise DomainError(400, "invalid_request", "version_id 必须是正整数")
                    version_id = int(raw_version)
                return service.list_jobs(self.conn, version_id), 200
            if n >= 2:
                job_id = self._int_part(parts[1], "job_id")
                if n == 2 and method == "GET":
                    return service.get_job(self.conn, job_id), 200
                if n == 3 and method == "POST":
                    if parts[2] == "print":
                        return service.report_print(self.conn, job_id, body), 200
                    if parts[2] == "deliver":
                        return service.deliver_sheet(self.conn, job_id, body), 200
                    if parts[2] == "stop":
                        return service.stop_job(self.conn, job_id, body), 200

        # --------------------------------------------------------------
        # 合印结算（社团 / 场次 / 账单 / 更正 / 缴款 / 退款 / 往来查询）
        # --------------------------------------------------------------
        if parts == ["clubs"]:
            if method == "POST":
                status, payload = settlement.create_club(self.conn, body)
                return payload, status
            if method == "GET":
                return settlement.list_clubs(self.conn), 200
        if parts and parts[0] == "clubs" and n >= 2:
            club = parts[1]
            if n == 2 and method == "GET":
                return settlement.get_club(self.conn, club), 200
            if n == 3 and method == "POST":
                if parts[2] == "payments":
                    status, payload = settlement.register_payment(self.conn, club, body)
                    return payload, status
                if parts[2] == "refunds":
                    status, payload = settlement.register_refund(self.conn, club, body)
                    return payload, status
            if n == 3 and method == "GET" and parts[2] == "account":
                return settlement.get_club_account(self.conn, club), 200
            if n == 3 and method == "GET" and parts[2] == "receipts":
                return settlement.list_receipts(self.conn, club), 200

        if parts == ["billing-sessions"]:
            if method == "POST":
                status, payload = settlement.create_session(self.conn, body)
                return payload, status
            if method == "GET":
                status = (query.get("status") or [None])[0]
                if status is not None and status not in ("open", "closed"):
                    raise DomainError(400, "invalid_request",
                                      "status 只能是 open 或 closed")
                return settlement.list_sessions(self.conn, status), 200
        if parts and parts[0] == "billing-sessions" and n >= 2:
            session_id = self._int_part(parts[1], "session_id")
            if n == 2 and method == "GET":
                return settlement.get_session(self.conn, session_id), 200
            if n == 3 and method == "POST":
                if parts[2] == "close":
                    status, payload = settlement.close_session(self.conn, session_id, body)
                    return payload, status
                if parts[2] == "correct":
                    status, payload = settlement.correct_session(self.conn, session_id, body)
                    return payload, status
            if n == 3 and method == "GET" and parts[2] == "bill":
                raw_version = (query.get("version") or [None])[0]
                version = None
                if raw_version is not None:
                    if not raw_version.isdigit():
                        raise DomainError(400, "invalid_request", "version 必须是正整数")
                    version = int(raw_version)
                return settlement.get_bill(self.conn, session_id, version), 200
            if n == 3 and method == "GET" and parts[2] == "corrections":
                return settlement.list_corrections(self.conn, session_id), 200

        if parts == ["receipts"] and method == "GET":
            return settlement.list_receipts(self.conn), 200
        if parts and parts[0] == "receipts" and n == 2 and method == "GET":
            return settlement.get_receipt(self.conn, parts[1]), 200

        # --------------------------------------------------------------
        # 混放纸隔离与召回（料箱流转 / 批码确认 / 批次冻结 / 召回名单）
        # --------------------------------------------------------------
        if parts == ["mix-groups"]:
            if method == "POST":
                return isolation.create_group(self.conn, body), 201
            if method == "GET":
                return isolation.list_groups(self.conn), 200
        if parts and parts[0] == "mix-groups":
            if n == 2 and method == "GET":
                return isolation.get_group(self.conn, parts[1]), 200
            if n == 3 and method == "POST":
                if parts[2] == "intakes":
                    return isolation.intake(self.conn, parts[1], body), 201
                if parts[2] == "transfers":
                    return isolation.transfer(self.conn, parts[1], body), 201
                if parts[2] == "withdrawals":
                    return isolation.withdraw(self.conn, parts[1], body), 201

        if parts == ["mix-confirmations"] and method == "POST":
            return isolation.confirm_lot(self.conn, body), 200

        if parts and parts[0] == "mix-sheets" and n == 2 and method == "GET":
            return isolation.sheet_origin(self.conn, parts[1]), 200

        if parts == ["lots"] and method == "GET":
            return isolation.list_lots(self.conn), 200
        if parts and parts[0] == "lots" and n >= 2:
            lot = parts[1]
            if n == 2 and method == "GET":
                return isolation.get_lot(self.conn, lot), 200
            if n == 3 and method == "POST":
                if parts[2] == "freeze":
                    return isolation.freeze_lot(self.conn, lot), 200
                if parts[2] == "unfreeze":
                    return isolation.unfreeze_lot(self.conn, lot), 200

        if parts == ["recalls"] and method == "GET":
            return isolation.recall_list(self.conn), 200

        # Known path with wrong method?
        if parts and parts[0] in {"works", "versions", "sheets", "jobs",
                                  "clubs", "billing-sessions", "receipts",
                                  "mix-groups", "mix-confirmations",
                                  "mix-sheets", "lots", "recalls"}:
            raise DomainError(405, "method_not_allowed", "该资源不支持此方法")
        raise DomainError(404, "not_found", "接口不存在")

    def _list_works(self):
        rows = self.conn.execute("SELECT code FROM works ORDER BY code").fetchall()
        return {"works": [service.get_work(self.conn, r["code"]) for r in rows]}


class Handler(BaseHTTPRequestHandler):
    server_version = "screenprint/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise DomainError(400, "invalid_request", "Content-Length 不合法")
        if length > MAX_BODY_BYTES:
            raise DomainError(413, "body_too_large", "请求体过大")
        return self.rfile.read(length) if length else b""

    def _handle(self, method: str):
        try:
            body = self._read_body()
            result, status = self.app.dispatch(method, self.path, body)
        except DomainError as exc:
            result, status = exc.to_dict(), exc.status
        except Exception:
            LOG.error("transport error\n%s", traceback.format_exc())
            result, status = (
                {"error": {"code": "internal_error", "message": "服务器内部错误"}},
                500,
            )
        self._respond(status, result)

    def _respond(self, status: int, payload):
        data = json.dumps(payload, ensure_ascii=False, sort_keys=False).encode("utf-8")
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


def build_server(host: str, port: int, db_path: str) -> Server:
    init_db(db_path)
    conn = connect(db_path)
    return Server((host, port), App(conn))


def main(argv=None):
    parser = argparse.ArgumentParser(description="丝网印房续印服务")
    parser.add_argument("--db", default="shop.sqlite3", help="SQLite 数据库路径")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--init-only", action="store_true", help="只建库后退出")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    init_db(args.db)
    if args.init_only:
        print(f"initialised {args.db}")
        return 0
    server = build_server(args.host, args.port, args.db)
    print(f"listening on http://{args.host}:{args.port}  db={args.db}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
