"""合印结算纯规则：请求校验、开版费分摊、账单计算与缴款配账。

本模块不接触数据库与 HTTP，所有金额均为整数分（允许为零）。

核心概念
========
* 网版按 ``(核准版 version_id, 版中网版位置 screen_index)`` 识别，称为 *网版键*。
  每个扫描号对应哪道网版由既有的报印记录 ``print_events`` 确定。
* 一场合印中，每种网版只收一次开版费，按各社团在该网版上的实刷次数比例分摊：
  先取整分，再按余数从大到小补一分，余数相同按社团编号字典序。
* 各社团另付自己的实刷次数 × 每刷单价，逐网版合计成社团账单。
* 社团实收款扣减退款后，按场次关账先后逐场抵缴；超过当前全部应收的部分是可退余额。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter

from .domain import DomainError, require_int, require_object, require_text

CLUB_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

MAX_ENTRIES = 10000
MAX_RATES = 1000
MAX_AMOUNT = 10**12  # 一分一档，上限仅用于挡住荒谬输入


# ---------------------------------------------------------------------------
# 校验辅助
# ---------------------------------------------------------------------------
def require_club_code(value, field: str = "club") -> str:
    text = require_text(value, field, max_len=40)
    if not CLUB_CODE_RE.match(text):
        raise DomainError(
            400, "invalid_request",
            f"{field} 只能包含字母、数字、下划线或连字符（1–40 位）",
        )
    return text


def require_request_id(body: dict) -> str:
    """所有结算写请求必须携带 request_id，用于重放幂等。"""
    value = body.get("request_id")
    if not isinstance(value, str) or not REQUEST_ID_RE.match(value.strip()):
        raise DomainError(
            400, "request_id_required",
            "写请求必须携带 request_id（1–80 位字母数字及 _.:-），用于重复请求幂等",
        )
    return value.strip()


def require_money(value, field: str, *, allow_zero: bool) -> int:
    amount = require_int(value, field, 0 if allow_zero else 1, MAX_AMOUNT)
    if not allow_zero and amount <= 0:
        raise DomainError(400, "invalid_request", f"{field} 必须是正整数分")
    return amount


def validate_club_payload(payload) -> dict:
    body = require_object(payload)
    code = require_club_code(body.get("code"), "code")
    name = body.get("name")
    if name is not None:
        name = require_text(name, "name", max_len=80)
    return {"code": code, "name": name}


def validate_session_payload(payload) -> dict:
    """结构校验；社团/扫描/网版是否存在等引用校验留给服务层。"""
    body = require_object(payload)
    note = body.get("note")
    if note is not None:
        note = require_text(note, "note", max_len=200)

    raw_entries = body.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise DomainError(400, "invalid_request", "entries 必须是非空数组，每项含 scan_id 与 club")
    if len(raw_entries) > MAX_ENTRIES:
        raise DomainError(400, "invalid_request", f"单场最多 {MAX_ENTRIES} 次实刷")
    entries = []
    seen_scans = set()
    for index, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise DomainError(400, "invalid_request", f"entries[{index}] 必须是 JSON 对象")
        scan_id = require_text(item.get("scan_id"), f"entries[{index}].scan_id", max_len=80)
        club = require_club_code(item.get("club"), f"entries[{index}].club")
        if scan_id in seen_scans:
            raise DomainError(
                409, "duplicate_scan_in_session",
                f"扫描号 {scan_id} 在同一场次中重复出现",
                {"scan_id": scan_id},
            )
        seen_scans.add(scan_id)
        entries.append({"scan_id": scan_id, "club": club})

    raw_rates = body.get("rates")
    if not isinstance(raw_rates, list) or not raw_rates:
        raise DomainError(
            400, "invalid_request",
            "rates 必须是非空数组，每项含 version_id、screen_index、setup_fee、unit_price",
        )
    if len(raw_rates) > MAX_RATES:
        raise DomainError(400, "invalid_request", f"单场最多 {MAX_RATES} 种网版费率")
    rates = []
    seen_keys = set()
    for index, item in enumerate(raw_rates):
        if not isinstance(item, dict):
            raise DomainError(400, "invalid_request", f"rates[{index}] 必须是 JSON 对象")
        version_id = require_int(item.get("version_id"),
                                 f"rates[{index}].version_id", 1, 2**31 - 1)
        screen_index = require_int(item.get("screen_index"),
                                   f"rates[{index}].screen_index", 0, 2**31 - 1)
        setup_fee = require_money(item.get("setup_fee"),
                                  f"rates[{index}].setup_fee", allow_zero=True)
        unit_price = require_money(item.get("unit_price"),
                                   f"rates[{index}].unit_price", allow_zero=True)
        key = (version_id, screen_index)
        if key in seen_keys:
            raise DomainError(
                409, "duplicate_rate",
                f"网版 v{version_id}#s{screen_index} 的费率提交了两次",
                {"version_id": version_id, "screen_index": screen_index},
            )
        seen_keys.add(key)
        rates.append({
            "version_id": version_id,
            "screen_index": screen_index,
            "setup_fee": setup_fee,
            "unit_price": unit_price,
        })
    return {"note": note, "entries": entries, "rates": rates}


def validate_correction_payload(payload) -> dict:
    body = require_object(payload)
    raw_changes = body.get("changes")
    if not isinstance(raw_changes, list) or not raw_changes:
        raise DomainError(400, "invalid_request",
                          "changes 必须是非空数组，每项含 scan_id 与 club")
    if len(raw_changes) > MAX_ENTRIES:
        raise DomainError(400, "invalid_request", f"单笔更正最多 {MAX_ENTRIES} 条扫描")
    changes = []
    seen = set()
    for index, item in enumerate(raw_changes):
        if not isinstance(item, dict):
            raise DomainError(400, "invalid_request", f"changes[{index}] 必须是 JSON 对象")
        scan_id = require_text(item.get("scan_id"), f"changes[{index}].scan_id", max_len=80)
        club = require_club_code(item.get("club"), f"changes[{index}].club")
        if scan_id in seen:
            raise DomainError(
                409, "duplicate_scan_in_correction",
                f"扫描号 {scan_id} 在同一笔更正中出现两次",
                {"scan_id": scan_id},
            )
        seen.add(scan_id)
        changes.append({"scan_id": scan_id, "club": club})
    return {"changes": changes}


def validate_ledger_payload(payload) -> dict:
    body = require_object(payload)
    amount = require_money(body.get("amount"), "amount", allow_zero=False)
    note = body.get("note")
    if note is not None:
        note = require_text(note, "note", max_len=200)
    return {"amount": amount, "note": note}


# ---------------------------------------------------------------------------
# 请求指纹（幂等用）
# ---------------------------------------------------------------------------
def canonical_json(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=_json_default,
    )


def _json_default(obj):  # pragma: no cover - 防御性
    if isinstance(obj, (set, tuple)):
        return list(obj)
    raise TypeError(f"不可序列化的类型: {type(obj)!r}")


def fingerprint(body) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 网版键与账单计算
# ---------------------------------------------------------------------------
def screen_key(version_id: int, screen_index: int) -> str:
    return f"v{version_id}#s{screen_index}"


def split_setup_fee(setup_fee: int, counts: dict) -> dict:
    """把一笔开版费按实刷次数比例分给若干社团。

    先按 ``setup_fee * n / N`` 向下取整，再把剩余的每一分按余数从大到小
    补给出线社团；余数相同按社团编号字典序靠前的先得。总和恒等于开版费。
    """
    total_presses = sum(counts.values())
    if total_presses <= 0:
        raise DomainError(500, "internal_error", "没有实刷的网版不能分摊开版费")
    shares = {club: setup_fee * n // total_presses for club, n in counts.items()}
    remainders = {club: setup_fee * n % total_presses for club, n in counts.items()}
    leftover = setup_fee - sum(shares.values())
    order = sorted(counts, key=lambda club: (-remainders[club], club))
    for club in order[:leftover]:
        shares[club] += 1
    return shares


def settle(presses: list, rates: dict) -> dict:
    """根据当前归属的全部实刷与固定费率，计算逐网版/逐社团账单。

    ``presses``: ``[(scan_id, club, version_id, screen_index), ...]``，顺序即
    提交顺序；``rates``: ``{(version_id, screen_index): (setup_fee, unit_price)}``。
    每次更正都用同一个费率表、新的归属重新跑一遍本函数。
    """
    by_screen: dict = {}
    for scan_id, club, version_id, screen_index in presses:
        key = (version_id, screen_index)
        if key not in rates:
            raise DomainError(
                409, "rate_coverage_invalid",
                f"网版 {screen_key(version_id, screen_index)} 缺少本场费率",
                {"version_id": version_id, "screen_index": screen_index},
            )
        by_screen.setdefault(key, []).append((scan_id, club))

    screen_bills = []
    club_totals: dict = Counter()
    club_lines: dict = {}
    grand_total = 0

    for key in sorted(by_screen):
        version_id, screen_index = key
        setup_fee, unit_price = rates[key]
        scans = by_screen[key]
        counts = Counter(club for _scan, club in scans)
        setup_shares = split_setup_fee(setup_fee, dict(counts))
        club_rows = []
        screen_total = 0
        for club in sorted(counts):
            n = counts[club]
            press_charge = n * unit_price
            setup_share = setup_shares[club]
            line_total = setup_share + press_charge
            club_rows.append({
                "club": club,
                "presses": n,
                "setup_share": setup_share,
                "press_charge": press_charge,
                "total": line_total,
            })
            club_totals[club] += line_total
            club_lines.setdefault(club, []).append({
                "version_id": version_id,
                "screen_index": screen_index,
                "screen_key": screen_key(version_id, screen_index),
                "presses": n,
                "setup_fee": setup_fee,
                "unit_price": unit_price,
                "setup_share": setup_share,
                "press_charge": press_charge,
                "total": line_total,
            })
            screen_total += line_total
        total_presses = sum(counts.values())
        expected_total = setup_fee + total_presses * unit_price
        if screen_total != expected_total:  # pragma: no cover - 算术不变量
            raise DomainError(500, "internal_error", "开版费分摊总额不平")
        screen_bills.append({
            "version_id": version_id,
            "screen_index": screen_index,
            "screen_key": screen_key(version_id, screen_index),
            "setup_fee": setup_fee,
            "unit_price": unit_price,
            "total_presses": total_presses,
            "total": screen_total,
            "clubs": club_rows,
        })
        grand_total += screen_total

    club_bills = []
    for club in sorted(club_totals):
        club_bills.append({
            "club": club,
            "total": club_totals[club],
            "lines": club_lines[club],
        })
    if sum(club_totals.values()) != grand_total:  # pragma: no cover - 算术不变量
        raise DomainError(500, "internal_error", "社团账单合计与网版账单不平")
    return {
        "screens": screen_bills,
        "clubs": club_bills,
        "grand_total": grand_total,
    }


def bill_totals(bill: dict) -> dict:
    """从账单快照提取 ``{社团: 应付总额}``。"""
    return {row["club"]: row["total"] for row in bill["clubs"]}


def allocation_deltas(old_totals: dict, new_totals: dict) -> list:
    """更正前后各社团应付金额变化（只列非零变化，按社团编号排序）。"""
    deltas = []
    for club in sorted(set(old_totals) | set(new_totals)):
        delta = new_totals.get(club, 0) - old_totals.get(club, 0)
        if delta != 0:
            deltas.append({
                "club": club,
                "before": old_totals.get(club, 0),
                "after": new_totals.get(club, 0),
                "delta": delta,
            })
    return deltas


# ---------------------------------------------------------------------------
# 缴款配账
# ---------------------------------------------------------------------------
def allocate_funds(net_funds: int, charges: list) -> tuple:
    """把社团可用资金按关账先后逐场抵缴。

    ``charges``: 按关账先后排列的 ``[(session_id, current_due), ...]``（只含
    当前应收为正的场次）。返回逐场配账行与可退余额。每场结清后才抵下一场；
    资金超过全部当前应收时，剩下的就是可退余额。
    """
    if net_funds < 0:  # pragma: no cover - 退款上限保证不会发生
        raise DomainError(500, "internal_error", "社团净缴款不可能为负")
    remaining = net_funds
    rows = []
    for session_id, due in charges:
        allocated = min(remaining, due)
        remaining -= allocated
        rows.append({
            "session_id": session_id,
            "current_due": due,
            "allocated": allocated,
            "unpaid": due - allocated,
        })
    return rows, remaining
