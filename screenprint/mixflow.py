"""混放纸批号推理：纯规则，不依赖数据库。

一组混放纸固定在两个料箱（``1`` / ``2``）间流转，发生三类事件：

* ``intake``   某供应批号的若干张纸进入某个箱（唯一带批号的事件）；
* ``transfer`` 两箱之间调拨若干张，只知道数量与方向，不知道拿了哪些批号；
* ``withdraw`` 从某个箱取出一张纸登记成印纸，只知道是从该箱拿的。

另外，任意一张已取出的纸都可能补录纸背批码（confirmation），补录后该纸
在**所有**完整解释中都必须按该批号解释。

一个“完整解释”是给每次调拨/取纸分配具体批号，使得：

1. 每次移动不超过当时箱内对应批号的张数；
2. 与全部批码确认相容。

本模块用前向 DP 枚举所有可达的箱内批号计数状态，并在每个取纸事件上用
bitmask 记录该纸在可达解释中出现过的批号集合。试点规模（每组 ≤40 张、
≤3 个批号、两个箱）下状态空间很小，穷举精确且完备。
"""

from __future__ import annotations

MAX_GROUP_SHEETS = 40
MAX_GROUP_LOTS = 3
BIN_COUNT = 2


class MixFlowError(ValueError):
    """纯规则层面的输入结构错误（业务层会转成 DomainError）。"""


# --------------------------------------------------------------------- 小工具
def _compositions(total: int, parts: int):
    """枚举把 ``total`` 拆成 ``parts`` 个非负整数的全部组合。"""
    if parts == 1:
        yield (total,)
        return
    for head in range(total + 1):
        for tail in _compositions(total - head, parts - 1):
            yield (head,) + tail


def _state_key(counts) -> int:
    """把二维计数（箱 × 批号）打包成单个整数 key。

    每个计数 ≤ MAX_GROUP_SHEETS（40），用 6 bit 即可。
    """
    key = 0
    shift = 0
    for b in range(BIN_COUNT):
        for lot in range(len(counts[b])):
            key |= counts[b][lot] << shift
            shift += 6
    return key


# --------------------------------------------------------------------- 主推理
def analyze(moves: list, confirmations: dict | None = None) -> dict:
    """对一组混放记录做完整批号推理。

    参数
    ----
    moves: 按受理顺序排列的事件字典，字段随 ``kind`` 而定：
        intake:   ``{kind, lot_code, to_bin, quantity}``
        transfer: ``{kind, from_bin, to_bin, quantity}``
        withdraw: ``{kind, bin_no, sheet_code, seq(可选)}``
    confirmations: ``{sheet_code: lot_code}``，已确认的纸背批码。

    返回
    ----
    ``{"feasible", "lot_codes", "withdrawals", "final_states"}``：
        feasible: 与全部确认是否相容（False 时 withdrawals 仍给出不含待判
                  确认时的判定，业务层据此“保留原来的判定”）；
        withdrawals: 每次取纸的纸号、箱号与可能批号集合；
        final_states: 终局箱内批号构成的全部可能状态（含计数）。
    """
    confirmations = confirmations or {}

    lot_codes: list[str] = []
    lot_index: dict[str, int] = {}
    for mv in moves:
        if mv["kind"] == "intake":
            lot = mv["lot_code"]
            if lot not in lot_index:
                lot_index[lot] = len(lot_codes)
                lot_codes.append(lot)
    lot_n = len(lot_codes)

    # sheet_code -> 该纸取纸事件的序号（withdrawals 列表下标）
    sheet_slot: dict[str, int] = {}
    withdrawals: list[dict] = []
    for mv in moves:
        if mv["kind"] == "withdraw":
            sheet = mv["sheet_code"]
            sheet_slot[sheet] = len(withdrawals)
            withdrawals.append({
                "sheet_code": sheet,
                "bin": mv["bin_no"],
                "possible_lots": set(),
            })

    # 确认记录在 DP 中直接作为取纸事件的强制批号：不允许的解释分支根本不展开。
    # 先做结构性校验（纸号/批号必须在本组出现过）。
    structural_conflicts = []
    forced_lot: dict[int, int] = {}
    for sheet, lot in confirmations.items():
        slot = sheet_slot.get(sheet)
        if slot is None or lot not in lot_index:
            structural_conflicts.append(
                {"sheet": sheet, "lot_code": lot,
                 "reason": "unknown_sheet_or_lot"})
            continue
        forced_lot[slot] = lot_index[lot]

    def empty_counts():
        return [[0] * lot_n for _ in range(BIN_COUNT)]

    # state_key -> 每个批号的 bitmask（bit k 置位表示取纸 k 可能来自该批号）
    states: dict[int, int] = {}
    initial = empty_counts()
    states[_state_key(initial)] = 0

    def unpack(key: int):
        counts = empty_counts()
        shift = 0
        for b in range(BIN_COUNT):
            for lot in range(lot_n):
                counts[b][lot] = (key >> shift) & 0x3F
                shift += 6
        return counts

    for mv in moves:
        kind = mv["kind"]

        if kind == "intake":
            bin_idx = mv["to_bin"] - 1
            lot_idx = lot_index[mv["lot_code"]]
            qty = mv["quantity"]
            nxt: dict[int, int] = {}
            for key, masks in states.items():
                counts = unpack(key)
                counts[bin_idx][lot_idx] += qty
                nxt[_state_key(counts)] = masks
            states = nxt

        elif kind == "transfer":
            src = mv["from_bin"] - 1
            dst = mv["to_bin"] - 1
            qty = mv["quantity"]
            nxt = {}
            for key, masks in states.items():
                counts = unpack(key)
                available = sum(counts[src])
                take = min(qty, available)
                for comp in _compositions(take, lot_n):
                    if any(comp[lot] > counts[src][lot] for lot in range(lot_n)):
                        continue
                    moved = [row[:] for row in counts]
                    for lot in range(lot_n):
                        moved[src][lot] -= comp[lot]
                        moved[dst][lot] += comp[lot]
                    nk = _state_key(moved)
                    nxt[nk] = masks | nxt.get(nk, 0)
            states = nxt

        else:  # withdraw
            bin_idx = mv["bin_no"] - 1
            slot = sheet_slot[mv["sheet_code"]]
            bit = 1 << slot
            forced = forced_lot.get(slot)
            nxt = {}
            for key, masks in states.items():
                counts = unpack(key)
                lot_options = (forced,) if forced is not None else range(lot_n)
                for lot in lot_options:
                    if counts[bin_idx][lot] <= 0:
                        continue
                    moved = [row[:] for row in counts]
                    moved[bin_idx][lot] -= 1
                    nk = _state_key(moved)
                    nxt[nk] = masks | (bit << (lot * 64)) | nxt.get(nk, 0)
            states = nxt

    # 汇总每张纸在全部可达解释中出现过的批号
    sheet_masks = [0] * len(withdrawals)
    for masks in states.values():
        for slot in range(len(withdrawals)):
            bit = 1 << slot
            for lot in range(lot_n):
                if masks & (bit << (lot * 64)):
                    sheet_masks[slot] |= 1 << lot
    for slot, item in enumerate(withdrawals):
        item["possible_lots"] = {
            lot_codes[lot]
            for lot in range(lot_n)
            if sheet_masks[slot] & (1 << lot)
        }

    # 终局箱内构成（去重后的计数状态）
    final_states = [unpack(key) for key in states]

    # 批码确认相容性：结构错误（纸号/批号不属于本组）或强制批号在所有解释中
    # 都取不到（DP 沿该分支走空）都判无解。
    feasible = True
    conflicts = list(structural_conflicts)
    for sheet, lot in confirmations.items():
        slot = sheet_slot.get(sheet)
        if slot is None or lot not in lot_index:
            continue  # 已记入 structural_conflicts
        if lot not in withdrawals[slot]["possible_lots"]:
            feasible = False
            conflicts.append({"sheet": sheet, "lot_code": lot,
                              "reason": "lot_not_possible"})
    if structural_conflicts:
        feasible = False

    return {
        "feasible": feasible,
        "lot_codes": list(lot_codes),
        "withdrawals": withdrawals,
        "final_states": final_states,
        "conflicts": conflicts,
    }


def possible_lots_with_confirmation(moves: list, confirmations: dict,
                                    sheet_code: str) -> set:
    """在既有确认集合上再尝试加入（或覆盖）一张纸的确认，返回仍可能的批号。

    业务层用于拒收前的判定；这里保持纯函数风格，方便单测。
    """
    result = analyze(moves, confirmations)
    for item in result["withdrawals"]:
        if item["sheet_code"] == sheet_code:
            return set(item["possible_lots"])
    raise MixFlowError(f"未知取纸纸号: {sheet_code}")
