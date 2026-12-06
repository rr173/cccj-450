"""可执行故事：涂层缺陷批号冻结后的混放纸隔离与召回。

直接跑：
    python3 -m tests.test_mix_story -v

故事时间线
==========
1. 纸厂通知来料批号 B-01 可能有涂层缺陷；库管为同款纸开一组混放记录 G1，
   两个空料箱，B-01 与 B-02 各一张入箱 1（同规格、不同批号混放）。
2. 从箱 1 先后取两张纸登记为印纸 C-01、C-02；取纸只知道数量，所以起初
   两张纸都可能来自 B-01 或 B-02。
3. 两张纸各自领单报印；C-01 在冻结通知到达**之前**已经交付，C-02 印完
   但柜台还没交付。
4. 质检员冻结 B-01（适用于各组）：
   - C-01 已交付且仍可能来自 B-01 → 进入召回名单，交付事实照实保留；
   - C-02 走现有交付入口被 409 delivery_quarantined 暂缓。
5. 纸背批码补录：确认 C-01 实际来自 B-02。
   - C-01 排除冻结批号，移出召回名单；
   - 同组只有一张 B-02，C-02 被锁定为 B-01，继续暂缓；
   - 想把 C-02 也确认成 B-02 会无解，拒收且原判定保留。
6. 纸厂排查后解冻 B-01：C-02 照原印刷规则交付，召回名单清空。
重启后同一套流转与判定仍然成立。
"""

from __future__ import annotations

import threading

from screenprint.server import build_server

from tests.harness import ApiClient, ServiceTestCase


class CoatingDefectRecallStoryTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.make_work("CARD", "贺卡")
        version = self.make_version("CARD", [
            {"color": 100, "cells": [0, 1]},
            {"color": 200, "cells": [0]},
        ], cells=2)
        self.vid = version["id"]
        self.approve(self.vid)

    def _print_all(self, job_id, sheet):
        for seq in (1, 2):
            status, data = self.api.post(
                f"/jobs/{job_id}/print",
                {"sheet": sheet, "seq": seq,
                 "scan_id": f"{sheet}-s{seq}"})
            self.assertEqual(status, 200, data)

    def test_freeze_recall_and_backfilled_confirmation_story(self):
        # --- 1. 开混放组，两个批号各一张入箱 1 -----------------------------
        status, group = self.api.post("/mix-groups",
                                      {"code": "G1", "spec": "250g 白卡"})
        self.assertEqual(status, 201, group)
        self.assertEqual([b["total"] for b in group["bins"]], [0, 0])
        for lot in ("B-01", "B-02"):
            status, _ = self.api.post(
                "/mix-groups/G1/intakes",
                {"lot_code": lot, "bin": 1, "quantity": 1})
            self.assertEqual(status, 201)

        # --- 2. 取两张纸：扣数与新印纸登记同一事务完成 ---------------------
        for sheet in ("C-01", "C-02"):
            status, data = self.api.post(
                "/mix-groups/G1/withdrawals",
                {"bin": 1, "sheet": sheet, "work": "CARD", "cells": 2})
            self.assertEqual(status, 201, data)
        g = self.api.get("/mix-groups/G1")[1]
        self.assertEqual([b["total"] for b in g["bins"]], [0, 0])
        # 批号不可见，两张纸起初都两种可能。
        for sheet in ("C-01", "C-02"):
            origin = self.api.get(f"/mix-sheets/{sheet}")[1]
            self.assertEqual(origin["possible_lots"], ["B-01", "B-02"])

        # --- 3. 两张纸领单报印；C-01 先交付，C-02 印完待交 -----------------
        job1 = self.claim(self.vid, ["C-01"])
        self._print_all(job1["id"], "C-01")
        delivered = self.deliver(job1["id"], "C-01")
        self.assertTrue(delivered["delivered"])

        job2 = self.claim(self.vid, ["C-02"])
        self._print_all(job2["id"], "C-02")
        # 此时还没有冻结，交付本应可行（下一节用冻结把它拦下）。
        self.assertEqual(self.api.get("/recalls")[1]["recalls"], [])

        # --- 4. 冻结通知到达：召回已交付的 C-01，暂缓 C-02 -----------------
        status, frozen = self.api.post("/lots/B-01/freeze")
        self.assertEqual(status, 200, frozen)
        self.assertEqual(frozen["status"], "frozen")

        recalls = self.api.get("/recalls")[1]
        self.assertEqual(len(recalls["recalls"]), 1)
        item = recalls["recalls"][0]
        self.assertEqual(item["sheet"], "C-01")
        self.assertEqual(item["frozen_lots"], ["B-01"])
        self.assertEqual(item["possible_lots"], ["B-01", "B-02"])
        # 交付事实照实保留，没有被回滚。
        self.assertTrue(self.sheet("C-01")["deliveries"])

        status, blocked = self.api.post(
            f"/jobs/{job2['id']}/deliver", {"sheet": "C-02"})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"]["code"], "delivery_quarantined")
        self.assertEqual(
            blocked["error"]["details"]["frozen_possible_lots"], ["B-01"])

        # --- 5. 补录纸背批码：C-01 实为 B-02 -------------------------------
        status, confirmed = self.api.post(
            "/mix-confirmations", {"sheet": "C-01", "lot_code": "B-02"})
        self.assertEqual(status, 200, confirmed)
        self.assertEqual(confirmed["confirmed_lot"], "B-02")
        self.assertEqual(confirmed["possible_lots"], ["B-02"])
        self.assertFalse(confirmed["delivery_blocked"])

        # 召回名单立即变化：C-01 排除冻结批号后移出。
        recalls = self.api.get("/recalls")[1]
        self.assertEqual(recalls["recalls"], [])

        # 一张纸的确认使另一张纸排除来源：箱里只有一张 B-02，C-02 锁定 B-01。
        origin2 = self.api.get("/mix-sheets/C-02")[1]
        self.assertEqual(origin2["possible_lots"], ["B-01"])
        self.assertEqual(origin2["frozen_possible_lots"], ["B-01"])
        self.assertTrue(origin2["delivery_blocked"])
        # 暂缓交付仍然被拦。
        status, blocked = self.api.post(
            f"/jobs/{job2['id']}/deliver", {"sheet": "C-02"})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"]["code"], "delivery_quarantined")

        # 想把 C-02 也确认成 B-02 与只有一张 B-02 的事实矛盾：拒收，
        # 原判定保留。
        status, bad = self.api.post(
            "/mix-confirmations", {"sheet": "C-02", "lot_code": "B-02"})
        self.assertEqual(status, 409)
        self.assertEqual(bad["error"]["code"], "confirmation_infeasible")
        origin2_after = self.api.get("/mix-sheets/C-02")[1]
        self.assertIsNone(origin2_after["confirmed_lot"])
        self.assertEqual(origin2_after["possible_lots"], ["B-01"])

        # --- 6. 解冻 B-01：C-02 照原印刷规则交付，召回清空 -----------------
        status, unfrozen = self.api.post("/lots/B-01/unfreeze")
        self.assertEqual(status, 200, unfrozen)
        self.assertEqual(unfrozen["status"], "active")
        delivered2 = self.deliver(job2["id"], "C-02")
        self.assertTrue(delivered2["delivered"])
        self.assertEqual(self.api.get("/recalls")[1]["recalls"], [])

        # --- 7. 重启后同一套流转记录推出同一判定 ---------------------------
        db_path = self.db_path
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.server.app.conn.close()
        server = build_server("127.0.0.1", 0, db_path)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        api = ApiClient("127.0.0.1", port)
        try:
            status, origin = api.get("/mix-sheets/C-01")
            self.assertEqual(status, 200)
            self.assertEqual(origin["confirmed_lot"], "B-02")
            self.assertEqual(origin["possible_lots"], ["B-02"])
            status, origin2b = api.get("/mix-sheets/C-02")
            self.assertEqual(origin2b["possible_lots"], ["B-01"])
            status, recalls = api.get("/recalls")
            self.assertEqual(recalls["recalls"], [])
            status, lot = api.get("/lots/B-01")
            self.assertEqual(lot["status"], "active")
            self.assertEqual([e["action"] for e in lot["events"]],
                             ["freeze", "unfreeze"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            server.app.conn.close()
        # 恢复类级服务，避免 tearDownClass 操作已关闭对象。
        self.__class__.server = build_server("127.0.0.1", 0, db_path)
        self.__class__.port = self.__class__.server.server_address[1]
        self.__class__.thread = threading.Thread(
            target=self.__class__.server.serve_forever, daemon=True)
        self.__class__.thread.start()


if __name__ == "__main__":
    unittest.main(verbosity=2)
