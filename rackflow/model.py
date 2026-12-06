"""Pure domain rules for drying-rack turnover.

No database or HTTP here: cabinet/rack status vocabulary, request validation,
canonical request fingerprinting and the HMAC handover credential.

State vocabulary (the four statuses a clerk can query at *their own* cabinet):

=====================  ==============  ======================================
code                   中文            meaning
=====================  ==============  ======================================
``available``          可借            rack is physically at this cabinet,
                                       inspection passed, lendable
``on_loan``            在借            rack was borrowed from this cabinet
                                       and the loan is still open
``receive_pending``     接收待检        rack was just received here but the
                                       inspection result is ``pending``;
                                       not lendable until re-inspected pass
``transferred_out``     已转出          rack was settled at the other cabinet
                                       after a cross-cabinet return; this
                                       cabinet must never lend it again
=====================  ==============  ======================================

Cross-cabinet agreements have their own lifecycle (``active`` ->
``change_pending`` -> ``cancelled``, or ``active`` -> ``received`` ->
``settled``).  The race between *receive at the designated cabinet* and
*cancellation of the arrangement* is resolved by a single serialised state
transition at the designated cabinet (see ``CabinetNode``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time

from .errors import RackError

CABINET_A = "A"
CABINET_B = "B"
CABINETS = (CABINET_A, CABINET_B)
CABINET_NAMES = {CABINET_A: "甲柜", CABINET_B: "乙柜"}

RACK_AVAILABLE = "available"
RACK_ON_LOAN = "on_loan"
RACK_RECEIVE_PENDING = "receive_pending"
RACK_TRANSFERRED_OUT = "transferred_out"
RACK_STATUSES = (
    RACK_AVAILABLE,
    RACK_ON_LOAN,
    RACK_RECEIVE_PENDING,
    RACK_TRANSFERRED_OUT,
)
RACK_STATUS_TEXT = {
    RACK_AVAILABLE: "可借",
    RACK_ON_LOAN: "在借",
    RACK_RECEIVE_PENDING: "接收待检",
    RACK_TRANSFERRED_OUT: "已转出",
}

INSPECTION_PASSED = "passed"
INSPECTION_PENDING = "pending"
INSPECTION_RESULTS = (INSPECTION_PASSED, INSPECTION_PENDING)
INSPECTION_TEXT = {INSPECTION_PASSED: "验收合格", INSPECTION_PENDING: "待复检"}

LOAN_ACTIVE = "active"
LOAN_CLOSED_LOCAL = "closed_local"
LOAN_CLOSED_CROSS = "closed_cross"
LOAN_STATUSES = (LOAN_ACTIVE, LOAN_CLOSED_LOCAL, LOAN_CLOSED_CROSS)

AGR_ACTIVE = "active"
AGR_CHANGE_PENDING = "change_pending"
AGR_CANCELLED = "cancelled"
AGR_RECEIVED = "received"
AGR_SETTLED = "settled"
AGREEMENT_STATUSES = (
    AGR_ACTIVE,
    AGR_CHANGE_PENDING,
    AGR_CANCELLED,
    AGR_RECEIVED,
    AGR_SETTLED,
)

CB_PENDING = "pending"
CB_COMPLETED = "completed"
CB_FAILED = "failed"
CHANGEBACK_STATUSES = (CB_PENDING, CB_COMPLETED, CB_FAILED)

CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
MAX_TEXT = 60


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------

def require_object(value, field: str = "body") -> dict:
    if not isinstance(value, dict):
        raise RackError(400, "invalid_request", f"{field} 必须是 JSON 对象")
    return value


def require_code(value, field: str) -> str:
    if not isinstance(value, str) or not CODE_RE.match(value.strip()):
        raise RackError(
            400, "invalid_request",
            f"{field} 必须是 1–40 位字母/数字/下划线/连字符，且以字母或数字开头",
        )
    return value.strip()


def require_request_id(body: dict) -> str:
    value = body.get("request_id")
    if not isinstance(value, str) or not REQUEST_ID_RE.match(value.strip()):
        raise RackError(
            400, "request_id_required",
            "写请求必须携带 request_id（1–80 位字母数字及 _.:-），用于重复请求幂等",
        )
    return value.strip()


def require_text(value, field: str, *, max_len: int = MAX_TEXT, required: bool = True):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise RackError(400, "invalid_request", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        if required:
            raise RackError(400, "invalid_request", f"{field} 不能为空")
        return None
    if len(text) > max_len:
        raise RackError(400, "invalid_request", f"{field} 不能超过 {max_len} 个字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise RackError(400, "invalid_request", f"{field} 不能包含控制字符")
    return text


def require_cabinet(value, field: str = "return_cabinet") -> str:
    if value not in CABINETS:
        raise RackError(
            400, "invalid_request",
            f"{field} 必须是 {CABINET_A}（甲柜）或 {CABINET_B}（乙柜）",
            details={"allowed": list(CABINETS)},
        )
    return value


def require_inspection(value) -> str:
    if value not in INSPECTION_RESULTS:
        raise RackError(
            400, "invalid_request",
            "inspection 必须是 passed（验收合格）或 pending（接收待检）",
            details={"allowed": list(INSPECTION_RESULTS)},
        )
    return value


# ---------------------------------------------------------------------------
# canonical JSON + idempotency fingerprint
# ---------------------------------------------------------------------------

def canonical_json(value) -> str:
    """Deterministic JSON text used for request fingerprints and HMAC claims."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=_json_default,
    )


def _json_default(obj):  # pragma: no cover - defensive
    if isinstance(obj, (set, tuple)):
        return list(obj)
    raise TypeError(f"不可序列化的类型: {type(obj)!r}")


def fingerprint(body) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def new_message_id() -> str:
    return "MSG-" + secrets.token_hex(12)


# ---------------------------------------------------------------------------
# handover credential (随架携带的交接凭据)
# ---------------------------------------------------------------------------

CREDENTIAL_VERSION = 1


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_credential(secret: str, claims: dict) -> str:
    body = _b64e(canonical_json(claims).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                   hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def issue_credential(secret: str, *, agreement_no: str, credential_id: str,
                     loan_no: str, rack: str, lender: str, receiver: str,
                     borrower: str, generation: int = 1,
                     issued_at: int | None = None) -> tuple[str, dict]:
    claims = {
        "v": CREDENTIAL_VERSION,
        "cid": credential_id,
        "agr": agreement_no,
        "loan": loan_no,
        "rack": rack,
        "lender": lender,
        "receiver": receiver,
        "borrower": borrower,
        "gen": generation,
        "iat": int(time.time()) if issued_at is None else issued_at,
        "nonce": secrets.token_hex(6),
    }
    return sign_credential(secret, claims), claims


def verify_credential(secret: str, token: str, *,
                      expected_receiver: str | None = None,
                      expected_rack: str | None = None) -> dict:
    """Verify the HMAC credential and return its claims.

    Raises :class:`RackError` (401 ``credential_invalid``) when the token is
    malformed or tampered with, and 409 ``credential_wrong_cabinet`` /
    ``credential_rack_mismatch`` on claims that do not match the presentation.
    """
    if not isinstance(token, str) or token.count(".") != 1:
        raise RackError(401, "credential_invalid", "交接凭据格式错误")
    body, sig = token.split(".", 1)
    expected_sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                            hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise RackError(401, "credential_invalid", "交接凭据签名校验失败")
    try:
        claims = json.loads(_b64d(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        raise RackError(401, "credential_invalid", "交接凭据内容无法解析")
    if claims.get("v") != CREDENTIAL_VERSION:
        raise RackError(401, "credential_invalid", "交接凭据版本不受支持")
    if expected_receiver is not None and claims.get("receiver") != expected_receiver:
        raise RackError(
            409, "credential_wrong_cabinet",
            f"该凭据指定的接收柜是 {CABINET_NAMES.get(claims.get('receiver'), claims.get('receiver'))}，"
            f"不是本柜 {CABINET_NAMES.get(expected_receiver, expected_receiver)}",
            details={"claims_receiver": claims.get("receiver"),
                     "presenting_cabinet": expected_receiver},
        )
    if expected_rack is not None and claims.get("rack") != expected_rack:
        raise RackError(
            409, "credential_rack_mismatch",
            f"凭据对应架号 {claims.get('rack')}，与收架架号 {expected_rack} 不一致",
        )
    return claims
