"""混放纸隔离与召回的 HTTP 接口测试。

覆盖：料箱流转登记与库存约束、试点上限、取纸即登记印纸、批码补录的
收窄与无解拒收、批次冻解、交付闸门、召回名单、无混放记录旧印张不受
影响、重启持久化与并发受理顺序。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import http.client

from screenprint.server import build_server

from tests.harness import ApiClient, ServiceTestCase


class MixApiTestCase(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.make_work("CARD")
        version = self.make_version("CARD", [
            {"color": 100, "cells": [0, 1]},
            {"color": 200, "cells": [0]},
        ], cells=2)
        self.vid = version["id"]
        self.approve(self.vid)

    # -- 混放组辅助 -------------------------------------------------------
    def make_group(self, code="G1", spec="250g 白卡"):
        status, data = self.api.post("/mix-groups",
                                     {"code": code, "spec": spec})
        self.assertEqual(status, 201, data)
        return data

    def intake(self, group, lot, bin_no, qty, expect=201):
        status, data = self.api.post(
            f"/mix-groups/{group}/intakes",
            {"lot_code": lot, "bin": bin_no, "quantity": qty})
        self.assertEqual(status, expect, data)
        return data

    def transfer(self, group, src, dst, qty, expect=201):
        status, data = self.api.post(
            f"/mix-groups/{group}/transfers",
            {"from_bin": src, "to_bin": dst, "quantity": qty})
        self.assertEqual(status, expect, data)
        return data

    def withdraw(self, group, bin_no, sheet, work="CARD", cells=2, expect=201):
        status, data = self.api.post(
            f"/mix-groups/{group}/withdrawals",
            {"bin": bin_no, "sheet": sheet, "work": work, "cells": cells})
        self.assertEqual(status, expect, data)
        return data

    def confirm(self, sheet, lot, expect=200):
        status, data = self.api.post("/mix-confirmations",
                                     {"sheet": sheet, "lot_code": lot})
        self.assertEqual(status, expect, data)
        return status, data

    def freeze(self, lot, expect=200):
        status, data = self.api.post(f"/lots/{lot}/freeze")
        self.assertEqual(status, expect, data)
        return data

    def unfreeze(self, lot, expect=200):
        status, data = self.api.post(f"/lots/{lot}/unfreeze")
        self.assertEqual(status, expect, data)
        return data

    def origin(self, sheet):
        status, data = self.api.get(f"/mix-sheets/{sheet}")
        self.assertEqual(status, 200, data)
        return data

    def print_and_deliver(self, sheet):
        job = self.claim(self.vid, [sheet])
        self.print_all(job["id"], sheet, 2, "mix")
        return self.deliver(job["id"], sheet)

    def print_ready(self, sheet):
        """领单并印完但不交付。"""
        job = self.claim(self.vid, [sheet])
        self.print_all(job["id"], sheet, 2, "mix")
        return job

    def deliver_status(self, job_id, sheet):
        return self.api.post(f"/jobs/{job_id}/deliver", {"sheet": sheet})


class GroupAndFlowTests(MixApiTestCase):
    def test_create_group_starts_with_two_empty_bins(self):
        g = self.make_group()
        self.assertEqual(g["received_total"], 0)
        self.assertEqual([b["total"] for b in g["bins"]], [0, 0])
        self.assertEqual(g["limits"], {"max_sheets": 40, "max_lots": 3})

    def test_duplicate_group_is_409(self):
        self.make_group("G1")
        status, data = self.api.post("/mix-groups", {"code": "G1"})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "mix_group_exists")

    def test_unknown_group_is_404(self):
        self.assertEqual(self.api.get("/mix-groups/NOPE")[0], 404)

    def test_intake_updates_bin_and_lot_list(self):
        self.make_group("G1")
        g = self.intake("G1", "B-01", 1, 5)
        self.assertEqual(g["bins"][0]["total"], 5)
        self.assertEqual(g["received_total"], 5)
        self.assertEqual(g["lot_codes"], ["B-01"])

    def test_group_sheet_capacity_40(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 40)
        data = self.intake("G1", "B-01", 1, 1, expect=409)
        self.assertEqual(data["error"]["code"], "group_capacity_exceeded")

    def test_group_lot_capacity_three(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.intake("G1", "B-02", 1, 1)
        self.intake("G1", "B-03", 1, 1)
        data = self.intake("G1", "B-04", 1, 1, expect=409)
        self.assertEqual(data["error"]["code"], "group_lot_limit_exceeded")
        # 已登记批号继续入料不受限。
        self.intake("G1", "B-01", 2, 1)

    def test_transfer_cannot_exceed_bin_count(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 2)
        data = self.transfer("G1", 1, 2, 3, expect=409)
        self.assertEqual(data["error"]["code"], "insufficient_bin_sheets")

    def test_transfer_requires_distinct_bins(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 2)
        status, data = self.api.post(
            "/mix-groups/G1/transfers",
            {"from_bin": 1, "to_bin": 1, "quantity": 1})
        self.assertEqual(status, 400)

    def test_transfer_moves_total_counts(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 5)
        g = self.transfer("G1", 1, 2, 3)
        self.assertEqual([b["total"] for b in g["bins"]], [2, 3])
        g = self.transfer("G1", 2, 1, 1)
        self.assertEqual([b["total"] for b in g["bins"]], [3, 2])

    def test_invalid_bin_rejected(self):
        self.make_group("G1")
        status, data = self.api.post(
            "/mix-groups/G1/intakes",
            {"lot_code": "B-01", "bin": 3, "quantity": 1})
        self.assertEqual(status, 400)

    def test_groups_never_exchange_paper(self):
        self.make_group("G1")
        self.make_group("G2")
        self.intake("G1", "B-01", 1, 2)
        # G2 空箱不能调拨/取纸。
        self.transfer("G2", 1, 2, 1, expect=409)
        self.withdraw("G2", 1, "X", expect=409)


class WithdrawTests(MixApiTestCase):
    def test_withdraw_registers_sheet_and_decrements_bin(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 2)
        g = self.withdraw("G1", 1, "C-01")
        self.assertEqual(g["bins"][0]["total"], 1)
        # 新印纸已在既有印刷业务里可查。
        sheet = self.sheet("C-01")
        self.assertEqual(sheet["work"], "CARD")
        self.assertEqual(sheet["stacks"], [[], []])
        origin = self.origin("C-01")
        self.assertTrue(origin["mix_record"])
        self.assertEqual(origin["possible_lots"], ["B-01"])

    def test_withdraw_from_empty_bin_rejected(self):
        self.make_group("G1")
        data = self.withdraw("G1", 2, "C-01", expect=409)
        self.assertEqual(data["error"]["code"], "insufficient_bin_sheets")

    def test_withdraw_unknown_work_rejected(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        status, data = self.api.post(
            "/mix-groups/G1/withdrawals",
            {"bin": 1, "sheet": "C-01", "work": "NOPE", "cells": 2})
        self.assertEqual(status, 404)

    def test_withdraw_duplicate_sheet_rejected_and_count_kept(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 2)
        self.withdraw("G1", 1, "C-01")
        data = self.withdraw("G1", 1, "C-01", expect=409)
        self.assertEqual(data["error"]["code"], "sheet_exists")
        g = self.api.get("/mix-groups/G1")[1]
        # 第二次取纸被整笔回滚，箱内仍是 1 张。
        self.assertEqual(g["bins"][0]["total"], 1)

    def test_old_sheet_without_mix_record_uses_original_business(self):
        self.add_sheet("OLD-1", "CARD", 2)
        origin = self.origin("OLD-1")
        self.assertFalse(origin["mix_record"])
        self.assertEqual(origin["possible_lots"], [])
        self.assertFalse(origin["delivery_blocked"])
        # 补录混放批码被拒。
        status, data = self.api.post("/mix-confirmations",
                                     {"sheet": "OLD-1", "lot_code": "B-01"})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "no_mix_record")
        # 仍可正常领单、报印、交付。
        self.print_and_deliver("OLD-1")
        origin_after = self.origin("OLD-1")
        self.assertFalse(origin_after["mix_record"])
        self.assertTrue(origin_after["delivered"])


class ConfirmationServiceTests(MixApiTestCase):
    def _two_lot_group(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.intake("G1", "B-02", 1, 1)
        self.withdraw("G1", 1, "C-01")
        self.withdraw("G1", 1, "C-02")

    def test_possible_lots_query_before_confirmation(self):
        self._two_lot_group()
        self.assertEqual(
            self.origin("C-01")["possible_lots"], ["B-01", "B-02"])

    def test_confirmation_narrows_other_sheet(self):
        self._two_lot_group()
        status, out = self.confirm("C-01", "B-02")
        self.assertEqual(out["confirmed_lot"], "B-02")
        # 一张 B-01 一张 B-02：C-01 拿走 B-02 后，C-02 只剩 B-01。
        self.assertEqual(self.origin("C-01")["possible_lots"], ["B-02"])
        self.assertEqual(self.origin("C-02")["possible_lots"], ["B-01"])

    def test_infeasible_confirmation_rejected_and_judgment_kept(self):
        self._two_lot_group()
        # 两张纸都确认成仅有的一张 B-01，无解。
        self.confirm("C-01", "B-01")
        status, data = self.confirm("C-02", "B-01", expect=409)
        self.assertEqual(data["error"]["code"], "confirmation_infeasible")
        # 拒收不写入：C-02 没有确认记录；它的判定仍由既有确认决定——
        # 箱内一张 B-01 已被 C-01 拿走，C-02 只能是 B-02。
        origin = self.origin("C-02")
        self.assertIsNone(origin["confirmed_lot"])
        self.assertEqual(origin["possible_lots"], ["B-02"])
        # C-01 的确认仍然有效。
        self.assertEqual(self.origin("C-01")["confirmed_lot"], "B-01")

    def test_repeated_same_confirmation_is_idempotent(self):
        self._two_lot_group()
        _, first = self.confirm("C-01", "B-01")
        _, second = self.confirm("C-01", "B-01")
        self.assertEqual(second, first)

    def test_changing_confirmed_lot_is_rejected(self):
        self._two_lot_group()
        self.confirm("C-01", "B-01")
        status, data = self.confirm("C-01", "B-02", expect=409)
        self.assertEqual(data["error"]["code"], "confirmation_infeasible")

    def test_confirmation_unknown_sheet_is_404(self):
        status, data = self.api.post("/mix-confirmations",
                                     {"sheet": "GHOST", "lot_code": "B-01"})
        self.assertEqual(status, 404)

    def test_two_sheets_may_share_a_lot_when_stock_allows(self):
        # 每个批号各两张、分箱后各取一张：两张纸可以同为 B-02，确认不矛盾。
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 2)
        self.intake("G1", "B-02", 1, 2)
        self.transfer("G1", 1, 2, 2)
        self.withdraw("G1", 1, "C-01")
        self.withdraw("G1", 2, "C-02")
        self.confirm("C-01", "B-02")
        status, data = self.confirm("C-02", "B-02")
        self.assertEqual(status, 200)
        self.assertEqual(data["confirmed_lot"], "B-02")
        # 两张都确认 B-02 后，组内推理仍有解。
        g = self.api.get("/mix-groups/G1")[1]
        self.assertTrue(g["feasible"])


class FreezeAndDeliveryTests(MixApiTestCase):
    def setUp(self):
        super().setUp()
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.intake("G1", "B-02", 1, 1)
        self.withdraw("G1", 1, "C-01")
        self.withdraw("G1", 1, "C-02")

    def test_freeze_lot_blocks_delivery_while_other_sheet_can_deliver(self):
        self.freeze("B-01")
        # 两张纸起初都可能来自 B-01，全部被拦。
        job1 = self.print_ready("C-01")
        status, data = self.deliver_status(job1["id"], "C-01")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "delivery_quarantined")
        # 补录 C-01 = B-02：它排除了冻结批号，可以交付。
        self.confirm("C-01", "B-02")
        self.assertEqual(
            self.origin("C-01")["frozen_possible_lots"], [])
        self.deliver(job1["id"], "C-01")
        # C-02 因此被锁定为 B-01，继续被拦。
        self.assertEqual(self.origin("C-02")["possible_lots"], ["B-01"])
        job2 = self.print_ready("C-02")
        status, data = self.deliver_status(job2["id"], "C-02")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "delivery_quarantined")
        # 解冻后照原印刷规则办理。
        self.unfreeze("B-01")
        self.deliver(job2["id"], "C-02")

    def test_freeze_unknown_lot_still_registers_it(self):
        # 允许先于入料登记冻结。
        out = self.freeze("FUTURE-9")
        self.assertEqual(out["status"], "frozen")
        status, _ = self.api.post("/lots/FUTURE-9/freeze")
        self.assertEqual(status, 409)
        self.unfreeze("FUTURE-9")
        status, _ = self.api.post("/lots/FUTURE-9/unfreeze")
        self.assertEqual(status, 409)

    def test_lot_events_are_recorded(self):
        self.freeze("B-01")
        self.unfreeze("B-01")
        lot = self.api.get("/lots/B-01")[1]
        self.assertEqual([e["action"] for e in lot["events"]],
                         ["freeze", "unfreeze"])

    def test_freeze_applies_across_groups(self):
        self.make_group("G2")
        self.intake("G2", "B-01", 1, 1)
        self.withdraw("G2", 1, "D-01")
        self.freeze("B-01")
        origin = self.origin("D-01")
        self.assertTrue(origin["delivery_blocked"])
        self.assertEqual(origin["frozen_possible_lots"], ["B-01"])


class RecallTests(MixApiTestCase):
    def test_recall_lists_delivered_sheets_and_tracks_confirmation(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.intake("G1", "B-02", 1, 1)
        self.withdraw("G1", 1, "C-01")
        self.withdraw("G1", 1, "C-02")
        # 冻结前两张都正常交付（交付事实照实保留）。
        self.print_and_deliver("C-01")
        self.print_and_deliver("C-02")
        self.freeze("B-01")
        recalls = self.api.get("/recalls")[1]
        sheets = {item["sheet"]: item for item in recalls["recalls"]}
        self.assertEqual(set(sheets), {"C-01", "C-02"})
        self.assertEqual(sheets["C-01"]["frozen_lots"], ["B-01"])
        self.assertTrue(sheets["C-01"]["last_delivery"]["delivered_at"])
        # 补录 C-01 = B-02：它脱离召回；C-02 被锁成 B-01，仍需追回。
        self.confirm("C-01", "B-02")
        recalls = self.api.get("/recalls")[1]
        names = [item["sheet"] for item in recalls["recalls"]]
        self.assertEqual(names, ["C-02"])
        self.assertEqual(recalls["recalls"][0]["frozen_lots"], ["B-01"])
        # 交付事实没有被回滚。
        self.assertTrue(self.sheet("C-01")["deliveries"])

    def test_recall_empty_when_no_frozen_lot_possible(self):
        self.make_group("G1")
        self.intake("G1", "B-02", 1, 1)
        self.withdraw("G1", 1, "C-09")
        self.print_and_deliver("C-09")
        self.freeze("B-01")  # 与本组无关的批号
        recalls = self.api.get("/recalls")[1]
        self.assertEqual(recalls["recalls"], [])

    def test_undelivered_sheet_not_in_recall_but_blocked_at_counter(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.withdraw("G1", 1, "C-10")
        self.freeze("B-01")
        self.assertEqual(self.api.get("/recalls")[1]["recalls"], [])
        job = self.print_ready("C-10")
        status, data = self.deliver_status(job["id"], "C-10")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "delivery_quarantined")


class PersistenceAndConcurrencyTests(MixApiTestCase):
    def test_state_and_judgment_survive_restart(self):
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.intake("G1", "B-02", 1, 1)
        self.withdraw("G1", 1, "C-01")
        self.confirm("C-01", "B-02")
        self.freeze("B-01")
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
            status, recalls = api.get("/recalls")
            self.assertEqual(status, 200)
            self.assertEqual(recalls["frozen_lots"], ["B-01"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            server.app.conn.close()
        # 重启一个与原端口绑定的服务，避免 tearDownClass 失败。
        self.__class__.server = build_server("127.0.0.1", 0, db_path)
        self.__class__.port = self.__class__.server.server_address[1]
        self.__class__.thread = threading.Thread(
            target=self.__class__.server.serve_forever, daemon=True)
        self.__class__.thread.start()

    def test_concurrent_intakes_apply_in_complete_order(self):
        self.make_group("G1")

        def post_lot(lot):
            return self.api.post(
                "/mix-groups/G1/intakes",
                {"lot_code": lot, "bin": 1, "quantity": 1})

        threads = []
        results = []

        def worker(lot):
            results.append(post_lot(lot))

        for i in range(6):
            t = threading.Thread(target=worker, args=(f"B-{i:02d}",))
            threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 前 3 个新批号成功，第 4 个起撞 3 批号上限；已有的不会重复计数。
        statuses = sorted(s for s, _ in results)
        self.assertEqual(statuses.count(201), 3)
        self.assertEqual(statuses.count(409), 3)
        g = self.api.get("/mix-groups/G1")[1]
        self.assertEqual(len(g["lot_codes"]), 3)
        self.assertEqual(g["received_total"], 3)

    def test_freeze_confirm_deliver_interleave_has_one_total_order(self):
        # 一张 B-01 一张 B-02；C-01 印完待交，冻结/确认/交付三请求并发到达。
        self.make_group("G1")
        self.intake("G1", "B-01", 1, 1)
        self.intake("G1", "B-02", 1, 1)
        self.withdraw("G1", 1, "C-01")
        job = self.print_ready("C-01")
        errors = []

        def freeze():
            status, _ = self.api.post("/lots/B-01/freeze")
            if status != 200:
                errors.append(("freeze", status))

        def confirm():
            status, _ = self.api.post(
                "/mix-confirmations", {"sheet": "C-01", "lot_code": "B-02"})
            if status != 200:
                errors.append(("confirm", status))

        def deliver():
            status, data = self.api.post(
                f"/jobs/{job['id']}/deliver", {"sheet": "C-01"})
            # 交付只有两种合法结局：被冻结拦下，或确认先到而放行；
            # 不可能出现“确认已排除冻结批号却仍被拦”这类半截状态。
            if status == 200:
                return
            if not (status == 409
                    and data["error"]["code"] == "delivery_quarantined"):
                errors.append(("deliver", status))

        threads = [threading.Thread(target=fn)
                   for fn in (freeze, confirm, deliver)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # 最终状态自洽：确认一定生效；冻结一定生效。
        self.assertEqual(self.origin("C-01")["confirmed_lot"], "B-02")
        lot = self.api.get("/lots/B-01")[1]
        self.assertEqual(lot["status"], "frozen")
        # 确认排除了冻结批号：纸要么在并发阶段已经交付，要么现在重试必然
        # 放行——两种结局都自洽，不可能卡在不可交付的中间状态。
        if not self.origin("C-01")["delivered"]:
            status, data = self.api.post(
                f"/jobs/{job['id']}/deliver", {"sheet": "C-01"})
            self.assertEqual(status, 200, data)
        self.assertTrue(self.origin("C-01")["delivered"])


class TransportTests(MixApiTestCase):
    def test_404_and_405_shapes(self):
        status, data = self.api.get("/mix-groups")
        self.assertEqual(status, 200)
        status, data = self.api.request("DELETE", "/mix-groups/G1")
        self.assertEqual(status, 405)
        self.assertEqual(data["error"]["code"], "method_not_allowed")
        status, data = self.api.get("/lots")
        self.assertEqual(status, 200)
        status, data = self.api.get("/lots/UNREGISTERED")
        self.assertEqual(status, 404)
        status, data = self.api.get("/recalls")
        self.assertEqual(status, 200)

    def test_malformed_json(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/mix-groups", body=b"{bad",
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 400)
        data = json.loads(response.read())
        self.assertEqual(data["error"]["code"], "invalid_json")
        conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
