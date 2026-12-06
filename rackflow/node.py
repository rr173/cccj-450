"""Business operations for one cabinet (甲柜 A or 乙柜 B).

A node owns one SQLite database and implements:

* opening roster registration (each rack has exactly one home cabinet);
* rack queries with the four clerk-visible statuses;
* borrowing with borrower + return cabinet and per-request idempotency;
* same-cabinet returns (no peer needed) and cross-cabinet receipts driven by
  the HMAC handover credential;
* inspection / re-inspection;
* cross-return cancellation (改回原柜) with a pending -> completed/failed
  resolution protocol against the designated cabinet;
* a persistent outbox that relays cabinet-to-cabinet messages and retries
  after downtime;
* internal protocol handlers (agreement push, cancellation decision,
  settlement) that are themselves message-id idempotent.

Concurrency model: every mutating operation is one ``BEGIN IMMEDIATE``
transaction; the HTTP layer additionally serialises all requests with a
process lock.  The receive-vs-cancellation race at the designated cabinet is
therefore decided by complete transaction order, and both possible winners
are handled.
"""

from __future__ import annotations

import json
import logging
import re

from . import model
from .errors import RackError, TransportUnavailable
from .model import (
    AGR_ACTIVE, AGR_CANCELLED, AGR_CHANGE_PENDING, AGR_RECEIVED, AGR_SETTLED,
    CB_COMPLETED, CB_FAILED, CB_PENDING, CABINET_NAMES, CABINETS,
    INSPECTION_PASSED, INSPECTION_PENDING, LOAN_ACTIVE, LOAN_CLOSED_CROSS,
    LOAN_CLOSED_LOCAL, RACK_AVAILABLE, RACK_ON_LOAN, RACK_RECEIVE_PENDING,
    RACK_TRANSFERRED_OUT, RACK_STATUS_TEXT, canonical_json, fingerprint,
    issue_credential, new_message_id, require_cabinet, require_code,
    require_inspection, require_object, require_request_id, require_text,
    verify_credential,
)
from .storage import connect, init_db, next_sequence, now_iso, write_tx

LOG = logging.getLogger("rackflow.node")

DEFAULT_SECRET = "rackflow-dev-shared-secret"
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


def _row(conn, sql: str, params=()):
    return conn.execute(sql, params).fetchone()


def _rows(conn, sql: str, params=()):
    return conn.execute(sql, params).fetchall()


class CabinetNode:
    def __init__(self, cabinet: str, db_path: str,
                 secret: str = DEFAULT_SECRET, transport=None,
                 auto_relay: bool = False):
        if cabinet not in CABINETS:
            raise ValueError(f"cabinet 必须是 {CABINETS}")
        self.cabinet = cabinet
        self.display_name = CABINET_NAMES[cabinet]
        self.secret = secret
        self.transport = transport
        self.auto_relay = auto_relay
        init_db(db_path)
        self.conn = connect(db_path)

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # small helpers
    # ------------------------------------------------------------------

    def now(self) -> str:
        return now_iso()

    def _event(self, conn, kind: str, rack_code: str | None, ref: str | None,
               detail: dict | None = None) -> None:
        conn.execute(
            "INSERT INTO events(kind, cabinet, rack_code, ref, detail_json, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (kind, self.cabinet, rack_code, ref,
             canonical_json(detail or {}) if detail is not None else None,
             self.now()),
        )

    def _enqueue(self, conn, *, kind: str, target: str, path: str,
                 payload: dict) -> str:
        message_id = new_message_id()
        ts = self.now()
        conn.execute(
            "INSERT INTO outbox(message_id, kind, target_cabinet, path, "
            "payload_json, status, attempts, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'queued',0,?,?)",
            (message_id, kind, target, path, canonical_json(payload), ts, ts),
        )
        return message_id

    def _idem(self, request_id: str, operation: str, body: dict, produce):
        """Run ``produce(conn) -> (status, payload)`` with request idempotency.

        The idempotency row and the business writes commit in one transaction.
        A repeated ``request_id`` with the same body returns the stored first
        result; the same id with a different body is a 409 conflict.
        """
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.match(request_id):
            raise RackError(400, "request_id_required",
                            "写请求必须携带合法 request_id（1–80 位字母数字及 _.:-）")
        content_hash = fingerprint(body)
        with write_tx(self.conn) as conn:
            seen = _row(conn,
                        "SELECT status_code, response_json, content_hash "
                        "FROM idempotency WHERE request_id=?", (request_id,))
            if seen is not None:
                if seen["content_hash"] != content_hash:
                    raise RackError(
                        409, "request_id_conflict",
                        f"请求号 {request_id} 已经用于另一组内容，同一请求号不得换内容重发",
                        details={"request_id": request_id, "operation": operation},
                    )
                return (json.loads(seen["response_json"]),
                        int(seen["status_code"]), True)
            status, payload = produce(conn)
            conn.execute(
                "INSERT INTO idempotency(request_id, operation, content_hash, "
                "status_code, response_json, created_at) VALUES (?,?,?,?,?,?)",
                (request_id, operation, content_hash, status,
                 json.dumps(payload, ensure_ascii=False), self.now()),
            )
            return payload, status, False

    def _outbox_status(self, message_id: str) -> str | None:
        row = _row(self.conn, "SELECT status FROM outbox WHERE message_id=?",
                   (message_id,))
        return row["status"] if row else None

    # ------------------------------------------------------------------
    # opening roster / queries
    # ------------------------------------------------------------------

    def register_racks(self, body: dict) -> dict:
        body = require_object(body or {})
        entries = body.get("racks")
        if entries is None:
            entries = [body]
        if not isinstance(entries, list) or not entries:
            raise RackError(400, "invalid_request",
                            "请提供 racks 列表，每项含 code（和可选 home_cabinet）")
        registered = []
        with write_tx(self.conn) as conn:
            for entry in entries:
                if not isinstance(entry, dict):
                    raise RackError(400, "invalid_request", "racks 每项必须是对象")
                code = require_code(entry.get("code"), "架号")
                home = entry.get("home_cabinet", self.cabinet)
                home = require_cabinet(home, "home_cabinet")
                if home != self.cabinet:
                    # Each node only owns the racks whose opening location is
                    # this cabinet; the shared roster file is filtered at seed.
                    raise RackError(
                        400, "home_cabinet_mismatch",
                        f"架 {code} 的起始归属是 {CABINET_NAMES[home]}，"
                        f"不能在 {self.display_name} 登记为起始库存",
                        details={"rack": code, "home_cabinet": home,
                                 "node_cabinet": self.cabinet},
                    )
                ts = self.now()
                existing = _row(conn, "SELECT * FROM racks WHERE code=?", (code,))
                if existing is None:
                    conn.execute(
                        "INSERT INTO racks(code, home_cabinet, location_cabinet, "
                        "status, inspection, current_loan_no, created_at, updated_at) "
                        "VALUES (?,?,?,?,NULL,NULL,?,?)",
                        (code, home, self.cabinet, RACK_AVAILABLE, ts, ts),
                    )
                    self._event(conn, "rack_registered", code, None,
                                {"home_cabinet": home})
                    registered.append(code)
                elif existing["home_cabinet"] != home:
                    raise RackError(
                        409, "rack_home_conflict",
                        f"架 {code} 已登记起始归属 {existing['home_cabinet']}，"
                        "每件架只有一个起始归属",
                    )
                # re-register of the same rack is a no-op idempotent success
        return {"cabinet": self.cabinet, "cabinet_name": self.display_name,
                "registered": registered,
                "racks": [self.get_rack(code) for code in
                          [e.get("code") for e in entries]]}

    def list_racks(self, status: str | None = None) -> dict:
        sql = "SELECT * FROM racks"
        params: tuple = ()
        if status is not None:
            if status not in RACK_STATUS_TEXT:
                raise RackError(400, "invalid_request",
                                f"status 必须是 {list(RACK_STATUS_TEXT)} 之一")
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY code"
        rows = _rows(self.conn, sql, params)
        return {"cabinet": self.cabinet, "cabinet_name": self.display_name,
                "count": len(rows),
                "racks": [self._rack_view(r) for r in rows]}

    def get_rack(self, code: str) -> dict:
        code = require_code(code, "架号")
        row = _row(self.conn, "SELECT * FROM racks WHERE code=?", (code,))
        if row is None:
            incoming = _row(
                self.conn,
                "SELECT agreement_no, status, receiver_cabinet, lender_cabinet "
                "FROM agreements WHERE rack_code=? AND receiver_cabinet=? "
                "AND status IN ('active','change_pending') "
                "ORDER BY rowid DESC LIMIT 1",
                (code, self.cabinet))
            details = {"rack": code, "cabinet": self.cabinet}
            message = (f"{self.display_name}没有架号 {code} 的库存记录；"
                        "跨柜来架可凭交接凭据收架后自动建档")
            if incoming is not None:
                details["incoming_agreement"] = dict(incoming)
                message = (f"{self.display_name}暂无架 {code} 的库存行，"
                           f"但有在途跨柜约定 {incoming['agreement_no']}"
                           "（架到达后凭交接凭据收架）")
            raise RackError(404, "rack_not_found", message, details=details)
        return self._rack_detail(row)

    def _rack_view(self, row) -> dict:
        return {
            "rack": row["code"],
            "home_cabinet": row["home_cabinet"],
            "home_cabinet_name": CABINET_NAMES.get(row["home_cabinet"], row["home_cabinet"]),
            "location_cabinet": row["location_cabinet"],
            "status": row["status"],
            "status_text": RACK_STATUS_TEXT.get(row["status"], row["status"]),
            "inspection": row["inspection"],
            "inspection_text": (model.INSPECTION_TEXT.get(row["inspection"])
                                if row["inspection"] else None),
            "current_loan_no": row["current_loan_no"],
            "updated_at": row["updated_at"],
        }

    def _rack_detail(self, row) -> dict:
        view = self._rack_view(row)
        code = row["code"]
        view["loans"] = [self._loan_view(r) for r in _rows(
            self.conn, "SELECT * FROM loans WHERE rack_code=? ORDER BY id", (code,))]
        view["agreements"] = [self._agreement_view(r) for r in _rows(
            self.conn, "SELECT * FROM agreements WHERE rack_code=? ORDER BY rowid", (code,))]
        view["receipts"] = [self._receipt_view(r) for r in _rows(
            self.conn, "SELECT * FROM receipts WHERE rack_code=? ORDER BY id", (code,))]
        view["inspections"] = [dict(r) for r in _rows(
            self.conn, "SELECT request_id, result, inspector, note, created_at "
                       "FROM inspections WHERE rack_code=? ORDER BY id", (code,))]
        view["events"] = [dict(r) for r in _rows(
            self.conn, "SELECT kind, ref, detail_json, created_at FROM events "
                       "WHERE rack_code=? ORDER BY id DESC LIMIT 30", (code,))]
        return view

    # ------------------------------------------------------------------
    # borrow
    # ------------------------------------------------------------------

    def borrow_rack(self, body: dict) -> tuple[dict, int]:
        body = require_object(body or {})
        request_id = require_request_id(body)
        rack_code = require_code(body.get("rack"), "rack")
        borrower = require_text(body.get("borrower"), "借用人", max_len=40)
        return_cabinet = require_cabinet(body.get("return_cabinet"))
        note = require_text(body.get("note"), "note", max_len=200, required=False)
        ctx: dict = {}

        def produce(conn):
            rack = _row(conn, "SELECT * FROM racks WHERE code=?", (rack_code,))
            if rack is None:
                raise RackError(404, "rack_not_found",
                                f"{self.display_name}没有架号 {rack_code}")
            if rack["status"] != RACK_AVAILABLE:
                raise RackError(
                    409, "rack_not_borrowable",
                    f"架 {rack_code} 当前状态为「{RACK_STATUS_TEXT.get(rack['status'])}」，"
                    "不能借出",
                    details={"rack": rack_code, "status": rack["status"],
                             "status_text": RACK_STATUS_TEXT.get(rack["status"]),
                             "current_loan_no": rack["current_loan_no"]},
                )
            loan_seq = next_sequence(conn, f"loan-{self.cabinet}")
            loan_no = f"LOAN-{self.cabinet}-{loan_seq:04d}"
            ts = self.now()
            agreement_view = None
            credential_token = None

            if return_cabinet != self.cabinet:
                agr_seq = next_sequence(conn, f"agreement-{self.cabinet}")
                agreement_no = f"AGR-{self.cabinet}-{agr_seq:04d}"
                credential_id = f"CRD-{self.cabinet}-{agr_seq:04d}"
                credential_token, claims = issue_credential(
                    self.secret, agreement_no=agreement_no,
                    credential_id=credential_id, loan_no=loan_no,
                    rack=rack_code, lender=self.cabinet,
                    receiver=return_cabinet, borrower=borrower)
                conn.execute(
                    "INSERT INTO agreements(agreement_no, loan_no, rack_code, "
                    "lender_cabinet, receiver_cabinet, credential_id, status, "
                    "request_id, created_at, updated_at) VALUES (?,?,?,?,?,?,'active',?,?,?)",
                    (agreement_no, loan_no, rack_code, self.cabinet,
                     return_cabinet, credential_id, request_id, ts, ts),
                )
                push_payload = {
                    "message_id": None,  # filled by _enqueue? we enqueue below
                    "kind": "agreement_push",
                    "agreement_no": agreement_no,
                    "loan_no": loan_no,
                    "rack_code": rack_code,
                    "lender_cabinet": self.cabinet,
                    "receiver_cabinet": return_cabinet,
                    "credential_id": credential_id,
                    "borrower": borrower,
                    "issued_at": claims["iat"],
                }
                message_id = self._enqueue(
                    conn, kind="agreement_push", target=return_cabinet,
                    path="/internal/agreements/push", payload=push_payload)
                push_payload["message_id"] = message_id
                # The outbox row stored canonical payload before message_id was
                # added; update it so the peer dedups with the same id.
                conn.execute("UPDATE outbox SET payload_json=? WHERE message_id=?",
                             (canonical_json(push_payload), message_id))
                ctx["push_message_id"] = message_id
                agreement_view = self._agreement_view(
                    _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                         (agreement_no,)))

            conn.execute(
                "INSERT INTO loans(loan_no, rack_code, borrower, lender_cabinet, "
                "return_cabinet, status, request_id, agreement_no, credential_id, "
                "credential_token, note, created_at, borrowed_at) "
                "VALUES (?,?,?,?,?,'active',?,?,?,?,?,?,?)",
                (loan_no, rack_code, borrower, self.cabinet, return_cabinet,
                 request_id, agreement_view["agreement_no"] if agreement_view else None,
                 agreement_view["credential_id"] if agreement_view else None,
                 credential_token, note, ts, ts),
            )
            conn.execute(
                "UPDATE racks SET status=?, current_loan_no=?, inspection=NULL, "
                "updated_at=? WHERE code=?",
                (RACK_ON_LOAN, loan_no, ts, rack_code),
            )
            self._event(conn, "borrow", rack_code, loan_no,
                        {"borrower": borrower, "return_cabinet": return_cabinet})
            loan = self._loan_view(_row(
                conn, "SELECT * FROM loans WHERE loan_no=?", (loan_no,)))
            payload = {"loan": loan, "cabinet": self.cabinet}
            if agreement_view is not None:
                payload["cross"] = {
                    "agreement": agreement_view,
                    "credential": credential_token,
                    "credential_id": agreement_view["credential_id"],
                    "receiver_cabinet": return_cabinet,
                    "receiver_name": CABINET_NAMES[return_cabinet],
                    "sync": "queued",
                }
            return 201, payload

        payload, status, replay = self._idem(request_id, "borrow", body, produce)
        if not replay and self.auto_relay:
            self.relay_outbox()
            mid = ctx.get("push_message_id")
            if mid and payload.get("cross"):
                payload["cross"]["sync"] = self._outbox_status(mid)
        return payload, status

    def arrange_cross(self, loan_no: str, body: dict) -> tuple[dict, int]:
        body = require_object(body or {})
        request_id = require_request_id(body)
        ctx: dict = {}

        def produce(conn):
            loan = _row(conn, "SELECT * FROM loans WHERE loan_no=?", (loan_no,))
            if loan is None or loan["lender_cabinet"] != self.cabinet:
                raise RackError(404, "loan_not_found", f"借单 {loan_no} 不存在于本柜")
            if loan["status"] != LOAN_ACTIVE:
                raise RackError(409, "loan_closed", f"借单 {loan_no} 已办结")
            if not loan["agreement_no"]:
                raise RackError(409, "no_cross_arrangement",
                                "该借单登记的是本柜归还，没有跨柜约定可办理")
            agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                       (loan["agreement_no"],))
            if agr["status"] == AGR_CANCELLED:
                raise RackError(409, "arrangement_cancelled",
                                "跨柜安排已因改回而取消，旧凭据作废")
            if agr["status"] in (AGR_RECEIVED, AGR_SETTLED):
                raise RackError(409, "already_received",
                                "指定柜已经收架，无需再办理约定")
            payload = {
                "kind": "agreement_push",
                "agreement_no": agr["agreement_no"],
                "loan_no": agr["loan_no"],
                "rack_code": agr["rack_code"],
                "lender_cabinet": agr["lender_cabinet"],
                "receiver_cabinet": agr["receiver_cabinet"],
                "credential_id": agr["credential_id"],
                "borrower": loan["borrower"],
                "issued_at": self.now(),
            }
            message_id = self._enqueue(
                conn, kind="agreement_push", target=agr["receiver_cabinet"],
                path="/internal/agreements/push", payload=payload)
            payload["message_id"] = message_id
            conn.execute("UPDATE outbox SET payload_json=? WHERE message_id=?",
                         (canonical_json(payload), message_id))
            ctx["message_id"] = message_id
            self._event(conn, "cross_arrange", agr["rack_code"],
                        agr["agreement_no"], {"message_id": message_id})
            return 200, {
                "loan_no": loan_no,
                "agreement": self._agreement_view(agr),
                "credential": loan["credential_token"],
                "sync": "queued",
            }

        payload, status, replay = self._idem(request_id, "arrange_cross", body, produce)
        if not replay and self.auto_relay:
            self.relay_outbox()
            mid = ctx.get("message_id")
            if mid:
                payload["sync"] = self._outbox_status(mid)
        return payload, status

    # ------------------------------------------------------------------
    # receiving / inspection
    # ------------------------------------------------------------------

    def receive_rack(self, body: dict, path_rack: str | None = None
                     ) -> tuple[dict, int]:
        body = require_object(body or {})
        request_id = require_request_id(body)
        # For path-style routes (/racks/{code}/receive) the path code is
        # authoritative; the bare /receives endpoint takes the body field.
        rack_code = require_code(path_rack or body.get("rack") or "", "rack")
        inspection = require_inspection(body.get("inspection"))
        inspector = require_text(body.get("inspector"), "inspector",
                                 max_len=40, required=False)
        note = require_text(body.get("note"), "note", max_len=200, required=False)
        loan_no = body.get("loan_no")
        credential = body.get("credential")
        if loan_no is not None and credential is not None:
            raise RackError(400, "invalid_request",
                            "loan_no（本柜归还）与 credential（跨柜凭据）只能二选一")
        if not loan_no and not credential:
            raise RackError(400, "invalid_request",
                            "收架必须提供 loan_no（本柜借本柜还）或 credential（跨柜交接凭据）")
        ctx: dict = {}

        def produce(conn):
            if credential:
                return self._receive_cross(
                    conn, request_id=request_id, rack_code=rack_code,
                    credential=credential, inspection=inspection,
                    inspector=inspector, note=note, ctx=ctx)
            return self._receive_local(
                conn, request_id=request_id, rack_code=rack_code,
                loan_no=require_text(loan_no, "loan_no", max_len=40),
                inspection=inspection, inspector=inspector, note=note)

        payload, status, replay = self._idem(request_id, "receive", body, produce)
        if not replay and self.auto_relay and ctx.get("message_id"):
            self.relay_outbox()
            payload["settlement_sync"] = self._outbox_status(ctx["message_id"])
        return payload, status

    def _receive_local(self, conn, *, request_id, rack_code, loan_no,
                       inspection, inspector, note) -> tuple[int, dict]:
        loan = _row(conn, "SELECT * FROM loans WHERE loan_no=?", (loan_no,))
        if loan is None or loan["lender_cabinet"] != self.cabinet:
            raise RackError(404, "loan_not_found",
                            f"本柜没有借单 {loan_no}；本柜归还只能使用本柜开出的借单")
        if loan["status"] != LOAN_ACTIVE:
            raise RackError(409, "loan_closed",
                            f"借单 {loan_no} 已办结，不能重复收架")
        if loan["return_cabinet"] != self.cabinet:
            raise RackError(
                409, "cross_return_pending",
                f"借单 {loan_no} 约定归还到 {CABINET_NAMES.get(loan['return_cabinet'])}，"
                "请凭交接凭据在指定柜收架；若改回申请尚未办结，本柜仍不能接收",
                details={"loan_no": loan_no, "return_cabinet": loan["return_cabinet"]},
            )
        if loan["rack_code"] != rack_code:
            raise RackError(409, "rack_loan_mismatch",
                            f"借单 {loan_no} 对应的架是 {loan['rack_code']}，"
                            f"不是 {rack_code}")
        rack = _row(conn, "SELECT * FROM racks WHERE code=?", (rack_code,))
        if rack is None:
            raise RackError(404, "rack_not_found", f"本柜没有架 {rack_code}")
        existing = _row(
            conn,
            "SELECT * FROM receipts WHERE loan_no=? AND agreement_no IS NULL "
            "ORDER BY id LIMIT 1", (loan_no,))
        if existing is not None:
            # Business-level duplicate (same loan, new request id): return the
            # first receipt without touching inventory or the later loan state.
            view = self._receipt_view(existing)
            view["duplicate"] = True
            return 200, {"receipt": view,
                         "rack": self._rack_view(rack), "duplicate": True}
        if rack["status"] != RACK_ON_LOAN or rack["current_loan_no"] != loan_no:
            raise RackError(409, "rack_not_on_loan",
                            f"架 {rack_code} 当前不是借单 {loan_no} 的在借状态")

        seq = next_sequence(conn, f"receipt-{self.cabinet}")
        receipt_no = f"RCV-{self.cabinet}-{seq:04d}"
        ts = self.now()
        conn.execute(
            "INSERT INTO receipts(receipt_no, request_id, cabinet, rack_code, "
            "loan_no, agreement_no, credential_id, inspection, inspector, note, "
            "duplicate_of, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (receipt_no, request_id, self.cabinet, rack_code, loan_no, None,
             None, inspection, inspector, note, None, ts),
        )
        new_status = (RACK_AVAILABLE if inspection == INSPECTION_PASSED
                      else RACK_RECEIVE_PENDING)
        conn.execute(
            "UPDATE racks SET status=?, inspection=?, location_cabinet=?, "
            "current_loan_no=NULL, updated_at=? WHERE code=?",
            (new_status, inspection, self.cabinet, ts, rack_code),
        )
        detail = {"receipt_no": receipt_no, "inspection": inspection,
                  "inspector": inspector, "at": ts}
        conn.execute(
            "UPDATE loans SET status=?, closed_at=?, close_detail_json=? WHERE loan_no=?",
            (LOAN_CLOSED_LOCAL, ts, canonical_json(detail), loan_no),
        )
        self._event(conn, "local_receive", rack_code, receipt_no,
                     {"loan_no": loan_no, "inspection": inspection})
        return 201, {
            "receipt": self._receipt_view(_row(
                conn, "SELECT * FROM receipts WHERE receipt_no=?", (receipt_no,))),
            "rack": self._rack_view(_row(conn, "SELECT * FROM racks WHERE code=?",
                                         (rack_code,))),
            "loan": self._loan_view(_row(conn, "SELECT * FROM loans WHERE loan_no=?",
                                          (loan_no,))),
        }

    def _receive_cross(self, conn, *, request_id, rack_code, credential,
                       inspection, inspector, note, ctx) -> tuple[int, dict]:
        claims = verify_credential(
            self.secret, credential,
            expected_receiver=self.cabinet, expected_rack=rack_code)
        agreement_no = claims["agr"]
        credential_id = claims["cid"]
        lender = claims["lender"]
        claim_loan = claims["loan"]
        if lender == self.cabinet:
            raise RackError(401, "credential_invalid",
                            "交接凭据的借出柜与接收柜不能相同")

        agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                   (agreement_no,))
        if agr is None:
            # The agreement push may be late/lost; a valid credential is enough
            # to materialise the incoming arrangement at the receiving cabinet.
            ts = self.now()
            conn.execute(
                "INSERT INTO agreements(agreement_no, loan_no, rack_code, "
                "lender_cabinet, receiver_cabinet, credential_id, status, "
                "request_id, created_at, updated_at, detail_json) "
                "VALUES (?,?,?,?,?,?,'active',?,?,?,?)",
                (agreement_no, claim_loan, rack_code, lender, self.cabinet,
                 credential_id, request_id, ts, ts,
                 canonical_json({"materialised_from": "credential"})),
            )
            agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                       (agreement_no,))
            self._event(conn, "agreement_materialised", rack_code, agreement_no,
                        {"from": "credential"})
        elif agr["credential_id"] != credential_id:
            raise RackError(409, "credential_mismatch",
                            "凭据与已登记的跨柜约定不是同一次交接")

        # ---- the race decision at the designated cabinet -----------------
        if agr["status"] == AGR_CANCELLED:
            raise RackError(
                409, "credential_revoked",
                "跨柜归还约定已取消（改回原柜已先办妥），旧交接凭据送到指定柜必须拒绝",
                details={"agreement_no": agreement_no, "rack": rack_code,
                         "cancelled_at": agr["cancelled_at"]},
            )
        if agr["status"] in (AGR_RECEIVED, AGR_SETTLED):
            existing = _row(
                conn,
                "SELECT * FROM receipts WHERE agreement_no=? ORDER BY id LIMIT 1",
                (agreement_no,))
            if existing is not None:
                view = self._receipt_view(existing)
                view["duplicate"] = True
                rack_row = _row(conn, "SELECT * FROM racks WHERE code=?", (rack_code,))
                return 200, {"receipt": view,
                             "rack": self._rack_view(rack_row) if rack_row else None,
                             "duplicate": True,
                             "agreement": self._agreement_view(agr)}
            raise RackError(500, "receipt_missing",
                            "约定已是收架状态但找不到验收记录")

        # agr.status == active (a mirror never sits in change_pending).
        # Rack codes are the global identity of the numbered racks, so a row
        # may already exist at this cabinet: e.g. the rack was previously
        # settled out here (transferred_out) and has now come back on a NEW
        # loan with a NEW credential.  Its immutable home_cabinet is untouched
        # by the UPDATE below.  The only blocked replay is an old credential
        # against a rack that has already been re-lent at this cabinet.
        rack = _row(conn, "SELECT * FROM racks WHERE code=?", (rack_code,))
        if rack is not None and rack["status"] == RACK_ON_LOAN:
            raise RackError(
                409, "rack_busy_after_relend",
                f"架 {rack_code} 已在本柜再次借出（{rack['current_loan_no']}），"
                "旧凭据不能再次收架",
                details={"current_loan_no": rack["current_loan_no"]})
        if rack is None:
            ts = self.now()
            initial_status = (RACK_AVAILABLE if inspection == INSPECTION_PASSED
                              else RACK_RECEIVE_PENDING)
            conn.execute(
                "INSERT INTO racks(code, home_cabinet, location_cabinet, status, "
                "inspection, current_loan_no, created_at, updated_at) "
                "VALUES (?,?,?,?,?,NULL,?,?)",
                (rack_code, lender, self.cabinet, initial_status,
                 inspection, ts, ts),
            )

        seq = next_sequence(conn, f"receipt-{self.cabinet}")
        receipt_no = f"RCV-{self.cabinet}-{seq:04d}"
        ts = self.now()
        conn.execute(
            "INSERT INTO receipts(receipt_no, request_id, cabinet, rack_code, "
            "loan_no, agreement_no, credential_id, inspection, inspector, note, "
            "duplicate_of, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (receipt_no, request_id, self.cabinet, rack_code, claim_loan,
             agreement_no, credential_id, inspection, inspector, note, None, ts),
        )
        new_status = (RACK_AVAILABLE if inspection == INSPECTION_PASSED
                      else RACK_RECEIVE_PENDING)
        conn.execute(
            "UPDATE racks SET status=?, inspection=?, location_cabinet=?, "
            "current_loan_no=NULL, updated_at=? WHERE code=?",
            (new_status, inspection, self.cabinet, ts, rack_code),
        )
        conn.execute(
            "UPDATE agreements SET status='received', received_at=?, "
            "inspection=?, receipt_no=?, return_cabinet=?, updated_at=? "
            "WHERE agreement_no=?",
            (ts, inspection, receipt_no, self.cabinet, ts, agreement_no),
        )
        self._event(conn, "cross_receive", rack_code, receipt_no,
                     {"agreement_no": agreement_no, "loan_no": claim_loan,
                      "lender": lender, "inspection": inspection})

        settlement = {
            "kind": "settlement",
            "agreement_no": agreement_no,
            "loan_no": claim_loan,
            "rack_code": rack_code,
            "lender_cabinet": lender,
            "receiver_cabinet": self.cabinet,
            "receipt_no": receipt_no,
            "inspection": inspection,
            "inspector": inspector,
            "note": note,
            "received_at": ts,
        }
        message_id = self._enqueue(
            conn, kind="settlement", target=lender,
            path="/internal/settlements", payload=settlement)
        settlement["message_id"] = message_id
        conn.execute("UPDATE outbox SET payload_json=? WHERE message_id=?",
                     (canonical_json(settlement), message_id))
        ctx["message_id"] = message_id

        return 201, {
            "receipt": self._receipt_view(_row(
                conn, "SELECT * FROM receipts WHERE receipt_no=?", (receipt_no,))),
            "rack": self._rack_view(_row(conn, "SELECT * FROM racks WHERE code=?",
                                         (rack_code,))),
            "agreement": self._agreement_view(_row(
                conn, "SELECT * FROM agreements WHERE agreement_no=?",
                (agreement_no,))),
            "cross": {"lender_cabinet": lender, "loan_no": claim_loan,
                      "credential_id": credential_id},
            "settlement_sync": "queued",
        }

    def reinspect_rack(self, code: str, body: dict) -> tuple[dict, int]:
        body = require_object(body or {})
        request_id = require_request_id(body)
        rack_code = require_code(code, "架号")
        result = require_inspection(body.get("result"))
        inspector = require_text(body.get("inspector"), "inspector",
                                 max_len=40, required=False)
        note = require_text(body.get("note"), "note", max_len=200, required=False)

        def produce(conn):
            rack = _row(conn, "SELECT * FROM racks WHERE code=?", (rack_code,))
            if rack is None:
                raise RackError(404, "rack_not_found", f"本柜没有架 {rack_code}")
            if rack["status"] != RACK_RECEIVE_PENDING:
                raise RackError(
                    409, "not_pending_inspection",
                    f"架 {rack_code} 当前状态为「{RACK_STATUS_TEXT.get(rack['status'])}」，"
                    "只有接收待检的架需要复检",
                    details={"status": rack["status"]})
            ts = self.now()
            conn.execute(
                "INSERT INTO inspections(request_id, rack_code, result, inspector, "
                "note, created_at) VALUES (?,?,?,?,?,?)",
                (request_id, rack_code, result, inspector, note, ts),
            )
            new_status = (RACK_AVAILABLE if result == INSPECTION_PASSED
                          else RACK_RECEIVE_PENDING)
            conn.execute(
                "UPDATE racks SET status=?, inspection=?, updated_at=? WHERE code=?",
                (new_status, result, ts, rack_code),
            )
            self._event(conn, "reinspect", rack_code, request_id,
                        {"result": result, "inspector": inspector})
            return 200, {
                "inspection": dict(_row(
                    conn, "SELECT request_id, rack_code, result, inspector, note, "
                          "created_at FROM inspections WHERE request_id=?",
                    (request_id,))),
                "rack": self._rack_view(_row(conn, "SELECT * FROM racks WHERE code=?",
                                             (rack_code,))),
            }

        payload, status, _ = self._idem(request_id, "reinspect", body, produce)
        return payload, status

    # ------------------------------------------------------------------
    # change-back (cancel cross-cabinet arrangement)
    # ------------------------------------------------------------------

    def apply_changeback(self, body: dict) -> tuple[dict, int]:
        body = require_object(body or {})
        request_id = require_request_id(body)
        reason = require_text(body.get("reason"), "reason", max_len=200,
                              required=False)
        loan_no = body.get("loan_no")
        agreement_no = body.get("agreement_no")
        if not loan_no and not agreement_no:
            raise RackError(400, "invalid_request",
                            "改回申请必须提供 loan_no 或 agreement_no")
        ctx: dict = {}

        def produce(conn):
            if loan_no:
                loan = _row(conn, "SELECT * FROM loans WHERE loan_no=?",
                            (require_text(loan_no, "loan_no", max_len=40),))
                if loan is None or loan["lender_cabinet"] != self.cabinet:
                    raise RackError(404, "loan_not_found",
                                    f"本柜没有借单 {loan_no}")
                if not loan["agreement_no"]:
                    raise RackError(
                        409, "no_cross_arrangement",
                        "该借单登记的是本柜归还，不存在跨柜归还约定，无需改回")
                agreement_no_value = loan["agreement_no"]
            else:
                agreement_no_value = require_text(agreement_no, "agreement_no",
                                                  max_len=40)
                loan = None
            agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                       (agreement_no_value,))
            if agr is None:
                raise RackError(404, "agreement_not_found",
                                f"没有跨柜约定 {agreement_no_value}")
            loan_no_value = agr["loan_no"]
            if loan is None:
                loan = _row(conn, "SELECT * FROM loans WHERE loan_no=?",
                            (loan_no_value,))
            if loan is not None and loan["status"] != LOAN_ACTIVE:
                raise RackError(409, "loan_closed",
                                f"借单 {loan_no_value} 已办结，不能改回")

            # Business duplicate: one open/resolved application per agreement.
            latest = _row(
                conn,
                "SELECT * FROM changebacks WHERE agreement_no=? ORDER BY id DESC LIMIT 1",
                (agreement_no_value,))
            if latest is not None:
                view = self._changeback_view(latest)
                view["duplicate"] = True
                return 200, {"changeback": view,
                             "agreement": self._agreement_view(agr),
                             "duplicate": True}

            if agr["status"] == AGR_CANCELLED:
                raise RackError(409, "arrangement_cancelled",
                                "跨柜安排已取消，架应改回原柜归还")
            if agr["status"] in (AGR_RECEIVED, AGR_SETTLED):
                # The designated cabinet already took the rack: the application
                # must fail explicitly, recorded as a failed change-back.
                seq = next_sequence(conn, f"change-{self.cabinet}")
                change_no = f"CB-{self.cabinet}-{seq:04d}"
                ts = self.now()
                detail = {"reason": reason,
                          "failure": "designated_cabinet_already_received",
                          "receipt_no": agr["receipt_no"]}
                conn.execute(
                    "INSERT INTO changebacks(change_no, agreement_no, loan_no, "
                    "rack_code, request_id, reason, status, detail_json, "
                    "created_at, updated_at, resolved_at) "
                    "VALUES (?,?,?,?,?,?, 'failed',?,?,?,?)",
                    (change_no, agreement_no_value, loan_no_value, agr["rack_code"],
                     request_id, reason, canonical_json(detail), ts, ts, ts),
                )
                self._event(conn, "changeback_failed_immediate", agr["rack_code"],
                            change_no, detail)
                cb = _row(conn, "SELECT * FROM changebacks WHERE change_no=?",
                          (change_no,))
                return 201, {"changeback": self._changeback_view(cb),
                             "agreement": self._agreement_view(agr)}

            seq = next_sequence(conn, f"change-{self.cabinet}")
            change_no = f"CB-{self.cabinet}-{seq:04d}"
            ts = self.now()
            conn.execute(
                "INSERT INTO changebacks(change_no, agreement_no, loan_no, "
                "rack_code, request_id, reason, status, detail_json, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,'pending',?,?,?)",
                (change_no, agreement_no_value, loan_no_value, agr["rack_code"],
                 request_id, reason, None, ts, ts),
            )
            conn.execute(
                "UPDATE agreements SET status='change_pending', updated_at=? "
                "WHERE agreement_no=?", (ts, agreement_no_value))
            payload = {
                "kind": "cancel_request",
                "change_no": change_no,
                "agreement_no": agreement_no_value,
                "loan_no": loan_no_value,
                "rack_code": agr["rack_code"],
                "lender_cabinet": self.cabinet,
                "receiver_cabinet": agr["receiver_cabinet"],
                "credential_id": agr["credential_id"],
                "reason": reason,
            }
            message_id = self._enqueue(
                conn, kind="cancel_request", target=agr["receiver_cabinet"],
                path="/internal/changebacks/decision", payload=payload)
            payload["message_id"] = message_id
            conn.execute("UPDATE outbox SET payload_json=? WHERE message_id=?",
                         (canonical_json(payload), message_id))
            ctx["message_id"] = message_id
            ctx["change_no"] = change_no
            self._event(conn, "changeback_requested", agr["rack_code"], change_no,
                        {"agreement_no": agreement_no_value})
            cb = _row(conn, "SELECT * FROM changebacks WHERE change_no=?",
                      (change_no,))
            return 201, {"changeback": self._changeback_view(cb),
                         "agreement": self._agreement_view(
                             _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                                  (agreement_no_value,)))}

        payload, status, replay = self._idem(request_id, "changeback", body, produce)
        if not replay and self.auto_relay and ctx.get("message_id"):
            self.relay_outbox()
            change_no = ctx.get("change_no")
            if change_no and payload.get("changeback"):
                cb = _row(self.conn, "SELECT * FROM changebacks WHERE change_no=?",
                          (change_no,))
                if cb is not None:
                    payload["changeback"] = self._changeback_view(cb)
        return payload, status

    def get_changeback(self, change_no: str) -> dict:
        row = _row(self.conn, "SELECT * FROM changebacks WHERE change_no=?",
                   (change_no,))
        if row is None:
            raise RackError(404, "changeback_not_found",
                            f"改回申请 {change_no} 不存在")
        return self._changeback_view(row)

    def list_changebacks(self, loan_no: str | None = None) -> dict:
        if loan_no:
            rows = _rows(self.conn,
                         "SELECT * FROM changebacks WHERE loan_no=? ORDER BY id",
                         (loan_no,))
        else:
            rows = _rows(self.conn, "SELECT * FROM changebacks ORDER BY id")
        return {"cabinet": self.cabinet, "count": len(rows),
                "changebacks": [self._changeback_view(r) for r in rows]}

    # ------------------------------------------------------------------
    # queries for loans / agreements / receipts / events / outbox
    # ------------------------------------------------------------------

    def get_loan(self, loan_no: str) -> dict:
        row = _row(self.conn, "SELECT * FROM loans WHERE loan_no=?", (loan_no,))
        if row is None:
            raise RackError(404, "loan_not_found", f"借单 {loan_no} 不存在")
        view = self._loan_view(row)
        if row["agreement_no"]:
            agr = _row(self.conn, "SELECT * FROM agreements WHERE agreement_no=?",
                       (row["agreement_no"],))
            if agr:
                view["agreement"] = self._agreement_view(agr)
            cbs = _rows(self.conn,
                        "SELECT * FROM changebacks WHERE loan_no=? ORDER BY id",
                        (loan_no,))
            view["changebacks"] = [self._changeback_view(c) for c in cbs]
        return view

    def list_loans(self, rack: str | None = None, status: str | None = None) -> dict:
        sql = "SELECT * FROM loans WHERE 1=1"
        params: list = []
        if rack:
            sql += " AND rack_code=?"
            params.append(require_code(rack, "rack"))
        if status:
            if status not in LOAN_STATUSES:
                raise RackError(400, "invalid_request",
                                f"status 必须是 {list(LOAN_STATUSES)} 之一")
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id"
        return {"cabinet": self.cabinet,
                "loans": [self._loan_view(r) for r in _rows(self.conn, sql, tuple(params))]}

    def list_agreements(self) -> dict:
        return {"cabinet": self.cabinet,
                "agreements": [self._agreement_view(r) for r in _rows(
                    self.conn, "SELECT * FROM agreements ORDER BY rowid")]}

    def get_agreement(self, no: str) -> dict:
        row = _row(self.conn, "SELECT * FROM agreements WHERE agreement_no=?", (no,))
        if row is None:
            raise RackError(404, "agreement_not_found", f"跨柜约定 {no} 不存在")
        return self._agreement_view(row)

    def list_receipts(self) -> dict:
        return {"cabinet": self.cabinet,
                "receipts": [self._receipt_view(r) for r in _rows(
                    self.conn, "SELECT * FROM receipts ORDER BY id")]}

    def get_receipt(self, no: str) -> dict:
        row = _row(self.conn, "SELECT * FROM receipts WHERE receipt_no=?", (no,))
        if row is None:
            raise RackError(404, "receipt_not_found", f"收架记录 {no} 不存在")
        return self._receipt_view(row)

    def list_events(self, rack: str | None = None, limit: int = 100) -> dict:
        limit = max(1, min(int(limit or 100), 500))
        if rack:
            rows = _rows(self.conn,
                         "SELECT * FROM events WHERE rack_code=? ORDER BY id DESC LIMIT ?",
                         (require_code(rack, "rack"), limit))
        else:
            rows = _rows(self.conn,
                         "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return {"cabinet": self.cabinet,
                "events": [dict(r) for r in reversed(rows)]}

    def list_outbox(self) -> dict:
        return {"cabinet": self.cabinet,
                "messages": [dict(r) for r in _rows(
                    self.conn, "SELECT * FROM outbox ORDER BY id DESC LIMIT 200")]}

    # ---- view mappers -------------------------------------------------

    def _loan_view(self, r) -> dict:
        close_detail = json.loads(r["close_detail_json"]) if r["close_detail_json"] else None
        return {
            "loan_no": r["loan_no"],
            "rack": r["rack_code"],
            "borrower": r["borrower"],
            "lender_cabinet": r["lender_cabinet"],
            "lender_name": CABINET_NAMES.get(r["lender_cabinet"], r["lender_cabinet"]),
            "return_cabinet": r["return_cabinet"],
            "return_name": CABINET_NAMES.get(r["return_cabinet"], r["return_cabinet"]),
            "status": r["status"],
            "note": r["note"],
            "agreement_no": r["agreement_no"],
            "credential_id": r["credential_id"],
            "credential": r["credential_token"],
            "request_id": r["request_id"],
            "created_at": r["created_at"],
            "borrowed_at": r["borrowed_at"],
            "closed_at": r["closed_at"],
            "close_detail": close_detail,
        }

    def _agreement_view(self, r) -> dict:
        return {
            "agreement_no": r["agreement_no"],
            "loan_no": r["loan_no"],
            "rack": r["rack_code"],
            "lender_cabinet": r["lender_cabinet"],
            "receiver_cabinet": r["receiver_cabinet"],
            "receiver_name": CABINET_NAMES.get(r["receiver_cabinet"], r["receiver_cabinet"]),
            "credential_id": r["credential_id"],
            "status": r["status"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "cancelled_at": r["cancelled_at"],
            "received_at": r["received_at"],
            "settled_at": r["settled_at"],
            "inspection": r["inspection"],
            "receipt_no": r["receipt_no"],
            "return_cabinet": r["return_cabinet"],
        }

    def _changeback_view(self, r) -> dict:
        return {
            "change_no": r["change_no"],
            "agreement_no": r["agreement_no"],
            "loan_no": r["loan_no"],
            "rack": r["rack_code"],
            "request_id": r["request_id"],
            "reason": r["reason"],
            "status": r["status"],
            "status_text": {"pending": "待处理", "completed": "已办结（改回原柜）",
                            "failed": "明确失败（指定柜已收架）"}[r["status"]],
            "detail": json.loads(r["detail_json"]) if r["detail_json"] else None,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "resolved_at": r["resolved_at"],
        }

    def _receipt_view(self, r, duplicate: bool = False) -> dict:
        return {
            "receipt_no": r["receipt_no"],
            "request_id": r["request_id"],
            "cabinet": r["cabinet"],
            "rack": r["rack_code"],
            "loan_no": r["loan_no"],
            "agreement_no": r["agreement_no"],
            "credential_id": r["credential_id"],
            "inspection": r["inspection"],
            "inspection_text": model.INSPECTION_TEXT.get(r["inspection"], r["inspection"]),
            "inspector": r["inspector"],
            "note": r["note"],
            "created_at": r["created_at"],
            "duplicate": duplicate or bool(r["duplicate_of"]),
        }

    # ------------------------------------------------------------------
    # outbox relay
    # ------------------------------------------------------------------

    def relay_outbox(self) -> dict:
        """Deliver all queued outbox messages once each.

        Failures (peer down, transport error, 5xx) leave the message queued so a
        later relay / background thread retries with the same ``message_id``;
        the peer deduplicates.  Cancel decisions are applied to the local
        change-back record from the peer's response.
        """
        if self.transport is None:
            return {"delivered": [], "failed": [], "note": "no transport configured"}
        summary = {"delivered": [], "failed": []}
        rows = _rows(self.conn,
                     "SELECT * FROM outbox WHERE status='queued' ORDER BY id")
        for row in rows:
            payload = json.loads(row["payload_json"])
            try:
                status, data = self.transport.call(
                    row["target_cabinet"], "POST", row["path"], payload,
                    {"X-Rackflow-Secret": self.secret})
            except Exception as exc:  # network/partition: retry later
                self._outbox_retry(row, f"{type(exc).__name__}: {exc}")
                summary["failed"].append({"message_id": row["message_id"],
                                          "kind": row["kind"], "error": str(exc)})
                continue
            if isinstance(status, int) and 200 <= status < 300:
                self._outbox_sent(row)
                summary["delivered"].append({"message_id": row["message_id"],
                                             "kind": row["kind"], "status": status})
                if row["kind"] == "cancel_request" and isinstance(data, dict):
                    try:
                        self._apply_cancel_decision(payload, data)
                    except Exception:
                        LOG.exception("apply cancel decision failed for %s",
                                       row["message_id"])
            else:
                error = ""
                if isinstance(data, dict):
                    error = (data.get("error") or {}).get("message") or json.dumps(
                        data, ensure_ascii=False)[:200]
                self._outbox_retry(row, f"HTTP {status}: {error}")
                summary["failed"].append({"message_id": row["message_id"],
                                          "kind": row["kind"], "error": error})
        return summary

    def _outbox_sent(self, row) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE outbox SET status='sent', attempts=attempts+1, "
                "last_error=NULL, updated_at=? WHERE id=?",
                (self.now(), row["id"]))

    def _outbox_retry(self, row, error: str) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE outbox SET status='queued', attempts=attempts+1, "
                "last_error=?, updated_at=? WHERE id=?",
                (error[:500], self.now(), row["id"]))

    def _apply_cancel_decision(self, payload: dict, data: dict) -> None:
        change_no = payload.get("change_no")
        decision = data.get("decision")
        with write_tx(self.conn) as conn:
            cb = _row(conn, "SELECT * FROM changebacks WHERE change_no=?", (change_no,))
            if cb is None or cb["status"] != CB_PENDING:
                return  # already resolved (duplicate response / replay)
            ts = self.now()
            if decision == "waived":
                conn.execute(
                    "UPDATE changebacks SET status='completed', resolved_at=?, "
                    "detail_json=?, updated_at=? WHERE change_no=?",
                    (ts, canonical_json({"decision": "waived",
                                         "peer_status": data.get("agreement_status")}),
                     ts, change_no))
                conn.execute(
                    "UPDATE agreements SET status='cancelled', cancelled_at=?, "
                    "updated_at=? WHERE agreement_no=? AND status IN "
                    "('active','change_pending')",
                    (ts, ts, payload.get("agreement_no")))
                # The rack may now be returned to the original (lender) cabinet.
                conn.execute(
                    "UPDATE loans SET return_cabinet=? WHERE loan_no=? "
                    "AND status='active'",
                    (self.cabinet, payload.get("loan_no")))
                self._event(conn, "changeback_completed", payload.get("rack_code"),
                            change_no, {"agreement_no": payload.get("agreement_no")})
            else:  # already_received (or any explicit refusal)
                conn.execute(
                    "UPDATE changebacks SET status='failed', resolved_at=?, "
                    "detail_json=?, updated_at=? WHERE change_no=?",
                    (ts, canonical_json({"decision": decision or "rejected",
                                          "peer_status": data.get("agreement_status"),
                                          "receipt_no": data.get("receipt_no")}),
                     ts, change_no))
                self._event(conn, "changeback_failed", payload.get("rack_code"),
                            change_no, {"decision": decision})

    # ------------------------------------------------------------------
    # internal cabinet-to-cabinet protocol
    # ------------------------------------------------------------------

    def internal_dispatch(self, path: str, payload, headers: dict | None = None
                          ) -> tuple[int, dict]:
        """Authenticated dispatch of /internal/* calls (used by HTTP and in-proc)."""
        secret = None
        if headers:
            secret = headers.get("X-Rackflow-Secret") or headers.get("x-rackflow-secret")
        if not secret or not _constant_time_eq(str(secret), self.secret):
            raise RackError(401, "unauthorized", "柜间接口需要正确的 X-Rackflow-Secret")
        if not isinstance(payload, dict):
            raise RackError(400, "invalid_request", "柜间消息必须是 JSON 对象")
        if path == "/internal/agreements/push":
            return self.handle_agreement_push(payload)
        if path == "/internal/changebacks/decision":
            return self.handle_cancel_decision(payload)
        if path == "/internal/settlements":
            return self.handle_settlement(payload)
        if path == "/internal/ping":
            return 200, {"ok": True, "cabinet": self.cabinet}
        raise RackError(404, "not_found", f"未知柜间接口 {path}")

    def _internal_once(self, message_id: str, kind: str, payload: dict, fn):
        if not message_id or not REQUEST_ID_PATTERN.match(str(message_id)):
            raise RackError(400, "invalid_internal_message",
                            "柜间消息必须带合法 message_id")
        with write_tx(self.conn) as conn:
            seen = _row(conn,
                        "SELECT status_code, response_json FROM internal_inbox "
                        "WHERE message_id=?", (message_id,))
            if seen is not None:
                return int(seen["status_code"]), json.loads(seen["response_json"])
            status, body = fn(conn, payload)
            conn.execute(
                "INSERT INTO internal_inbox(message_id, kind, status_code, "
                "response_json, created_at) VALUES (?,?,?,?,?)",
                (message_id, kind, status, json.dumps(body, ensure_ascii=False),
                 self.now()))
            return status, body

    def handle_agreement_push(self, payload: dict) -> tuple[int, dict]:
        return self._internal_once(
            payload.get("message_id"), "agreement_push", payload,
            self._do_agreement_push)

    def _do_agreement_push(self, conn, payload: dict) -> tuple[int, dict]:
        required = ("agreement_no", "loan_no", "rack_code", "lender_cabinet",
                    "receiver_cabinet", "credential_id")
        missing = [k for k in required if not payload.get(k)]
        if missing:
            raise RackError(400, "invalid_internal_message",
                            f"约定推送缺少字段: {','.join(missing)}")
        if payload["receiver_cabinet"] != self.cabinet:
            raise RackError(400, "bad_peer_target",
                            f"该约定的接收柜是 {payload['receiver_cabinet']}，"
                            f"本柜是 {self.cabinet}")
        ts = self.now()
        agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                   (payload["agreement_no"],))
        if agr is not None:
            if agr["status"] in (AGR_CANCELLED, AGR_RECEIVED, AGR_SETTLED):
                # Late/duplicate push must never resurrect a terminal state.
                return 200, {"ok": True, "agreement_no": agr["agreement_no"],
                             "status": agr["status"], "idempotent": True,
                             "state_guard": "terminal_state_kept"}
            return 200, {"ok": True, "agreement_no": agr["agreement_no"],
                         "status": agr["status"], "idempotent": True}
        conn.execute(
            "INSERT INTO agreements(agreement_no, loan_no, rack_code, "
            "lender_cabinet, receiver_cabinet, credential_id, status, "
            "request_id, created_at, updated_at, detail_json) "
            "VALUES (?,?,?,?,?,?,'active',NULL,?,?,?)",
            (payload["agreement_no"], payload["loan_no"], payload["rack_code"],
             payload["lender_cabinet"], payload["receiver_cabinet"],
             payload["credential_id"], ts, ts,
             canonical_json({"borrower": payload.get("borrower"),
                             "issued_at": payload.get("issued_at")})))
        self._event(conn, "agreement_pushed", payload["rack_code"],
                    payload["agreement_no"], {"from": payload["lender_cabinet"]})
        return 200, {"ok": True, "agreement_no": payload["agreement_no"],
                     "status": AGR_ACTIVE, "created": True}

    def handle_cancel_decision(self, payload: dict) -> tuple[int, dict]:
        return self._internal_once(
            payload.get("message_id"), "cancel_request", payload,
            self._do_cancel_decision)

    def _do_cancel_decision(self, conn, payload: dict) -> tuple[int, dict]:
        agreement_no = payload.get("agreement_no")
        if not agreement_no:
            raise RackError(400, "invalid_internal_message", "缺少 agreement_no")
        ts = self.now()
        agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                   (agreement_no,))
        if agr is None:
            # Cancellation arrives before the agreement push / credential:
            # record the arrangement as already cancelled so the old credential
            # is rejected whenever it arrives.
            if not payload.get("credential_id"):
                raise RackError(400, "invalid_internal_message",
                                "首次取消消息必须带 credential_id")
            conn.execute(
                "INSERT INTO agreements(agreement_no, loan_no, rack_code, "
                "lender_cabinet, receiver_cabinet, credential_id, status, "
                "request_id, created_at, updated_at, cancelled_at, detail_json) "
                "VALUES (?,?,?,?,?,?,'cancelled',NULL,?,?,?,?)",
                (agreement_no, payload.get("loan_no"), payload.get("rack_code"),
                 payload.get("lender_cabinet"), self.cabinet,
                 payload["credential_id"], ts, ts, ts,
                 canonical_json({"change_no": payload.get("change_no"),
                                 "reason": payload.get("reason"),
                                 "materialised_from": "cancel_request"})))
            self._event(conn, "agreement_cancelled", payload.get("rack_code"),
                        agreement_no, {"change_no": payload.get("change_no")})
            return 200, {"ok": True, "decision": "waived",
                         "agreement_no": agreement_no,
                         "agreement_status": AGR_CANCELLED, "created": True}
        if agr["status"] == AGR_RECEIVED:
            # Receive won the race at this cabinet.
            return 200, {"ok": True, "decision": "already_received",
                         "agreement_no": agreement_no,
                         "agreement_status": AGR_RECEIVED,
                         "receipt_no": agr["receipt_no"]}
        if agr["status"] == AGR_SETTLED:
            return 200, {"ok": True, "decision": "already_received",
                         "agreement_no": agreement_no,
                         "agreement_status": AGR_SETTLED,
                         "receipt_no": agr["receipt_no"]}
        if agr["status"] == AGR_CANCELLED:
            return 200, {"ok": True, "decision": "waived",
                         "agreement_no": agreement_no,
                         "agreement_status": AGR_CANCELLED, "idempotent": True}
        conn.execute(
            "UPDATE agreements SET status='cancelled', cancelled_at=?, "
            "updated_at=? WHERE agreement_no=?", (ts, ts, agreement_no))
        self._event(conn, "agreement_cancelled", agr["rack_code"], agreement_no,
                    {"change_no": payload.get("change_no")})
        return 200, {"ok": True, "decision": "waived",
                     "agreement_no": agreement_no,
                     "agreement_status": AGR_CANCELLED}

    def handle_settlement(self, payload: dict) -> tuple[int, dict]:
        return self._internal_once(
            payload.get("message_id"), "settlement", payload,
            self._do_settlement)

    def _do_settlement(self, conn, payload: dict) -> tuple[int, dict]:
        agreement_no = payload.get("agreement_no")
        if not agreement_no or not payload.get("receipt_no"):
            raise RackError(400, "invalid_internal_message",
                            "结算消息必须带 agreement_no 和 receipt_no")
        agr = _row(conn, "SELECT * FROM agreements WHERE agreement_no=?",
                   (agreement_no,))
        if agr is None:
            # The lender always created the agreement from its borrow; a missing
            # row means a damaged/restored database: ask the sender to retry.
            raise RackError(404, "agreement_not_found",
                            f"本柜没有约定 {agreement_no}，结算将重试")
        ts = self.now()
        if agr["status"] == AGR_SETTLED:
            return 200, {"ok": True, "agreement_no": agreement_no,
                         "agreement_status": AGR_SETTLED, "idempotent": True}
        if agr["status"] == AGR_CANCELLED:
            raise RackError(
                409, "settlement_after_cancel",
                "约定已取消却收到异地收架结算，协议状态矛盾，需人工核对",
                details={"agreement_no": agreement_no})
        inspection = payload.get("inspection") if payload.get("inspection") in (
            INSPECTION_PASSED, INSPECTION_PENDING) else None
        receiver = payload.get("receiver_cabinet") or agr["receiver_cabinet"]
        conn.execute(
            "UPDATE agreements SET status='settled', settled_at=?, inspection=?, "
            "receipt_no=?, return_cabinet=?, updated_at=?, detail_json=? "
            "WHERE agreement_no=?",
            (ts, inspection, payload["receipt_no"], receiver, ts,
             canonical_json(payload), agreement_no))
        conn.execute(
            "UPDATE loans SET status=?, closed_at=?, close_detail_json=? "
            "WHERE loan_no=? AND status='active'",
            (LOAN_CLOSED_CROSS, ts,
             canonical_json({"return_cabinet": receiver,
                             "receipt_no": payload["receipt_no"],
                             "inspection": inspection,
                             "received_at": payload.get("received_at"),
                             "settled_at": ts}),
             agr["loan_no"]))
        # The original cabinet marks the rack transferred out FOREVER.  This
        # must never be overwritten back to available by a late message or a
        # restart; the receiving cabinet may already have re-lent it.
        conn.execute(
            "UPDATE racks SET status=?, location_cabinet=?, inspection=?, "
            "current_loan_no=NULL, updated_at=? WHERE code=?",
            (RACK_TRANSFERRED_OUT, receiver, inspection, ts, agr["rack_code"]))
        # Any still-pending change-back for this agreement now fails: the peer
        # has demonstrably received the rack first.
        conn.execute(
            "UPDATE changebacks SET status='failed', resolved_at=?, updated_at=?, "
            "detail_json=? WHERE agreement_no=? AND status='pending'",
            (ts, ts, canonical_json({"failure": "settlement_received_at_lender",
                                    "receipt_no": payload["receipt_no"]}),
             agreement_no))
        self._event(conn, "cross_settled", agr["rack_code"],
                    payload["receipt_no"],
                    {"agreement_no": agreement_no, "return_cabinet": receiver,
                     "inspection": inspection})
        return 200, {"ok": True, "agreement_no": agreement_no,
                     "agreement_status": AGR_SETTLED,
                     "rack_status": RACK_TRANSFERRED_OUT,
                     "return_cabinet": receiver}


def _constant_time_eq(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a, b)
