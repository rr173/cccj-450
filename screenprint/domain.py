"""Pure domain rules: version normalisation, target colour stacks, planning.

The physical sheet is represented as ``stacks``: one list of colour numbers
per cell, ordered from the bottom-most ink layer to the top-most.  Ink is
never removed.  A cell number denotes the same position across every
approval of the same work, so a prefix of a target stack means the sheet has
received exactly the first layers the target expects on that cell.

All business rules that do not need the database live here so they can be
unit-tested without HTTP or SQLite.
"""

from __future__ import annotations

import re

MAX_SCREENS_PER_VERSION = 24
MAX_CELLS = 10000
MAX_BATCH_SHEETS = 500
MAX_TEXT = 80

WORKS_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class DomainError(Exception):
    """An error that maps directly onto an HTTP error response."""

    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self):
        body = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return {"error": body}


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_object(value, field="body"):
    if not isinstance(value, dict):
        raise DomainError(400, "invalid_request", f"{field} 必须是 JSON 对象")
    return value


def require_int(value, field: str, low: int, high: int) -> int:
    if not is_int(value):
        raise DomainError(400, "invalid_request", f"{field} 必须是整数")
    if value < low or value > high:
        raise DomainError(
            400, "invalid_request", f"{field} 必须在 {low} 到 {high} 之间"
        )
    return value


def require_text(value, field: str, *, max_len: int = MAX_TEXT) -> str:
    if not isinstance(value, str):
        raise DomainError(400, "invalid_request", f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        raise DomainError(400, "invalid_request", f"{field} 不能为空")
    if len(text) > max_len:
        raise DomainError(
            400, "invalid_request", f"{field} 不能超过 {max_len} 个字符"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise DomainError(400, "invalid_request", f"{field} 不能包含控制字符")
    return text


def validate_new_version(payload) -> dict:
    """Validate POST /works/{code}/versions and return a canonical version.

    ``cells`` is the fixed cell count of sheets for this version.
    ``screens`` is an ordered list (1..24), each with a colour number and a
    non-empty, duplicate-free set of cell numbers in ``[0, cells)``.
    """
    body = require_object(payload)
    cells = require_int(body.get("cells"), "cells", 1, MAX_CELLS)
    label = body.get("label")
    if label is not None:
        label = require_text(label, "label", max_len=MAX_TEXT)

    screens_raw = body.get("screens")
    if not isinstance(screens_raw, list):
        raise DomainError(400, "invalid_request", "screens 必须是数组")
    if not screens_raw:
        raise DomainError(400, "invalid_request", "screens 至少需要一道网版")
    if len(screens_raw) > MAX_SCREENS_PER_VERSION:
        raise DomainError(
            409,
            "too_many_screens",
            f"单张纸的目标版最多有 {MAX_SCREENS_PER_VERSION} 道网版",
            {"screen_count": len(screens_raw), "limit": MAX_SCREENS_PER_VERSION},
        )

    screens = []
    for index, raw in enumerate(screens_raw):
        if not isinstance(raw, dict):
            raise DomainError(
                400, "invalid_request", f"screens[{index}] 必须是 JSON 对象"
            )
        color = require_int(raw.get("color"), f"screens[{index}].color", 0, 2**31 - 1)
        cells_raw = raw.get("cells")
        if not isinstance(cells_raw, list) or not cells_raw:
            raise DomainError(
                400, "invalid_request", f"screens[{index}].cells 必须是非空数组"
            )
        seen = set()
        cell_list = []
        for cell in cells_raw:
            if not is_int(cell):
                raise DomainError(
                    400,
                    "invalid_request",
                    f"screens[{index}].cells 只能包含整数格号",
                )
            if cell < 0 or cell >= cells:
                raise DomainError(
                    400,
                    "invalid_request",
                    f"screens[{index}].cells 含越界格号 {cell}（应在 0..{cells - 1}）",
                )
            if cell in seen:
                raise DomainError(
                    400,
                    "invalid_request",
                    f"screens[{index}].cells 含重复格号 {cell}",
                )
            seen.add(cell)
            cell_list.append(cell)
        cell_list.sort()
        screens.append({"color": color, "cells": cell_list})

    return {"cells": cells, "label": label, "screens": screens}


def target_stacks(cells: int, screens) -> list:
    """Colour stack each cell must end up with, bottom to top."""
    stacks = [[] for _ in range(cells)]
    for screen in screens:
        color = screen["color"]
        for cell in screen["cells"]:
            stacks[cell].append(color)
    return stacks


def _is_prefix(actual, wanted) -> bool:
    if len(actual) > len(wanted):
        return False
    return actual == wanted[: len(actual)]


def plan_indices(actual_stacks, cells: int, screens):
    """Return screen indexes of one legal continuation plan, or ``None``.

    A sheet may only carry a prefix of the target on every cell: ink cannot be
    erased and the finished sheet must equal the target exactly.

    Choosing screens to skip is not simply "skip whatever does not fit right
    now".  A screen that cannot print yet may become printable after another
    screen advances a shared cell, so the planner searches selections in
    target order.  With at most 24 screens the search is small; the only
    pruning used is a necessary condition: of the occurrences of a cell at or
    after the current position, at most one layer each can be printed, so if
    fewer remain than the cell still needs, skipping the current screen is
    impossible and it must be printed.  Printing is tried before skipping, so
    the returned plan is the earliest legal one.

    Completeness follows because every screen is either printed or skipped,
    and the search explores each still-possible branch.
    """
    if not isinstance(actual_stacks, list) or len(actual_stacks) != cells:
        raise DomainError(
            409,
            "cell_count_mismatch",
            "纸张格数与目标版格数不同",
            {"sheet_cells": len(actual_stacks) if isinstance(actual_stacks, list) else None,
             "version_cells": cells},
        )
    target = target_stacks(cells, screens)
    for index, stack in enumerate(actual_stacks):
        if not isinstance(stack, list) or not all(is_int(c) for c in stack):
            raise DomainError(409, "not_usable", "纸张印迹数据不合法")
        if not _is_prefix(stack, target[index]):
            return None

    screen_cells = [sorted(screen["cells"]) for screen in screens]
    screen_colors = [screen["color"] for screen in screens]
    screen_count = len(screens)
    needed = [len(target[c]) for c in range(cells)]
    inked = [len(stack) for stack in actual_stacks]
    # Occurrences of each screen's cells at or after the position being
    # decided.  Initialised with the full count, decremented as we pass.
    remaining = [0] * cells
    for cells_of_screen in screen_cells:
        for c in cells_of_screen:
            remaining[c] += 1

    chosen = []
    answer = []

    def search(pos: int) -> bool:
        if pos == screen_count:
            if all(inked[c] == needed[c] for c in range(cells)):
                answer[:] = chosen
                return True
            return False

        cs = screen_cells[pos]
        color = screen_colors[pos]
        for c in cs:
            remaining[c] -= 1

        can_print = all(
            inked[c] < needed[c] and target[c][inked[c]] == color for c in cs
        )
        can_skip = all(needed[c] - inked[c] <= remaining[c] for c in cs)
        found = False
        if can_print:
            for c in cs:
                inked[c] += 1
            chosen.append(pos)
            if search(pos + 1):
                found = True
            chosen.pop()
            for c in cs:
                inked[c] -= 1
        if not found and can_skip:
            found = search(pos + 1)
        for c in cs:
            remaining[c] += 1
        return found

    return list(answer) if search(0) else None


def plan_steps(screens, indexes) -> list:
    return [
        {
            "index": index,
            "color": screens[index]["color"],
            "cells": list(screens[index]["cells"]),
        }
        for index in indexes
    ]


def stacks_equal(actual_stacks, target) -> bool:
    return actual_stacks == target
