"""混放纸隔离与召回端到端演示（不起网络端口）。

运行：

    python3 -m screenprint.mix_demo

只用标准库与临时 SQLite 文件；全部操作走与 HTTP 服务完全相同的
service 层，演示到的规则就是线上规则。结束后临时库自动删除。
"""

from __future__ import annotations

import os
import tempfile

from . import isolation, service
from .domain import DomainError
from .storage import connect, init_db


def _line(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def _print(title, payload) -> None:
    import json
    print(f"-- {title}")
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False))


def main() -> int:
    tmp = tempfile.TemporaryDirectory(prefix="mix-demo-")
    db_path = os.path.join(tmp.name, "shop.sqlite3")
    init_db(db_path)
    conn = connect(db_path)
    try:
        _line("1. 既有印刷业务：作品 CARD，两道网版核准")
        service.create_work(conn, "CARD", {"code": "CARD", "title": "贺卡"})
        version = service.create_version(conn, "CARD", {
            "cells": 2,
            "screens": [
                {"color": 100, "cells": [0, 1]},
                {"color": 200, "cells": [0]},
            ],
        })
        vid = version["id"]
        service.approve_version(conn, vid)

        _line("2. 开混放组 G1：两个空箱，B-01/B-02 各一张入箱 1")
        isolation.create_group(conn, {"code": "G1", "spec": "250g 白卡"})
        for lot in ("B-01", "B-02"):
            isolation.intake(conn, "G1",
                             {"lot_code": lot, "bin": 1, "quantity": 1})
        _print("组内状态", isolation.get_group(conn, "G1"))

        _line("3. 取两张纸登记为印纸 C-01、C-02（扣数+登记同一事务）")
        isolation.withdraw(conn, "G1",
                           {"bin": 1, "sheet": "C-01", "work": "CARD", "cells": 2})
        isolation.withdraw(conn, "G1",
                           {"bin": 1, "sheet": "C-02", "work": "CARD", "cells": 2})
        for sheet in ("C-01", "C-02"):
            _print(f"{sheet} 的可能来源", isolation.sheet_origin(conn, sheet))

        _line("4. 两张纸领单报印；C-01 在冻结前交付，C-02 印完待交")
        for sheet in ("C-01", "C-02"):
            service.create_job(conn, vid, {"sheets": [sheet]})
        jobs = service.list_jobs(conn)["jobs"]
        job_by_sheet = {}
        for job in jobs:
            sheet = job["sheets"][0]["sheet"]
            job_by_sheet[sheet] = job["id"]
            for seq in (1, 2):
                service.report_print(conn, job["id"], {
                    "sheet": sheet, "seq": seq,
                    "scan_id": f"{sheet}-s{seq}"})
        service.deliver_sheet(conn, job_by_sheet["C-01"], {"sheet": "C-01"})
        _print("当前召回名单（尚无冻结）", isolation.recall_list(conn))

        _line("5. 纸厂通知 B-01 涂层缺陷：质检员冻结 B-01")
        isolation.freeze_lot(conn, "B-01")
        _print("召回名单", isolation.recall_list(conn))
        try:
            service.deliver_sheet(conn, job_by_sheet["C-02"], {"sheet": "C-02"})
        except DomainError as exc:
            _print("C-02 交付被拦", exc.to_dict())

        _line("6. 纸背批码补录：C-01 实为 B-02")
        _print("补录结果", isolation.confirm_lot(
            conn, {"sheet": "C-01", "lot_code": "B-02"}))
        _print("C-02 被这张确认锁定后的来源",
               isolation.sheet_origin(conn, "C-02"))
        _print("召回名单（C-01 已排除冻结批号）", isolation.recall_list(conn))
        try:
            isolation.confirm_lot(conn, {"sheet": "C-02", "lot_code": "B-02"})
        except DomainError as exc:
            _print("矛盾确认被拒收，原判定保留", exc.to_dict())

        _line("7. 排查后解冻 B-01：C-02 照原规则交付，召回清空")
        isolation.unfreeze_lot(conn, "B-01")
        _print("C-02 交付", service.deliver_sheet(
            conn, job_by_sheet["C-02"], {"sheet": "C-02"}))
        _print("最终召回名单", isolation.recall_list(conn))
        _print("B-01 冻解留痕", isolation.get_lot(conn, "B-01"))
    finally:
        conn.close()
        tmp.cleanup()
    print()
    print("演示完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
