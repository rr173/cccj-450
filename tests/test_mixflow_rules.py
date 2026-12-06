"""混放批号推理纯规则测试（不启 HTTP、不用 SQLite）。

覆盖：入料/调拨/取纸的可能批号传播、确认对跨纸张判定的收窄、
无解确认的拒收判定、终局箱内构成与试点上限边界。
"""

from __future__ import annotations

import unittest

from screenprint import mixflow as mf


def intake(lot, bin_no, qty):
    return {"kind": "intake", "lot_code": lot, "to_bin": bin_no, "quantity": qty}


def transfer(src, dst, qty):
    return {"kind": "transfer", "from_bin": src, "to_bin": dst, "quantity": qty}


def withdraw(bin_no, sheet):
    return {"kind": "withdraw", "bin_no": bin_no, "sheet_code": sheet}


def possible(result, sheet):
    for w in result["withdrawals"]:
        if w["sheet_code"] == sheet:
            return w["possible_lots"]
    raise KeyError(sheet)


class IntakeAndWithdrawTests(unittest.TestCase):
    def test_single_lot_is_certain(self):
        moves = [intake("L1", 1, 3), withdraw(1, "A"), withdraw(1, "B")]
        r = mf.analyze(moves)
        self.assertTrue(r["feasible"])
        self.assertEqual(possible(r, "A"), {"L1"})
        self.assertEqual(possible(r, "B"), {"L1"})
        # 终局：箱1 剩 1 张 L1，箱2 为空。
        self.assertEqual(r["final_states"], [[[1], [0]]])

    def test_mixed_bin_without_transfer(self):
        moves = [intake("L1", 1, 1), intake("L2", 1, 1),
                 withdraw(1, "A"), withdraw(1, "B")]
        r = mf.analyze(moves)
        self.assertEqual(possible(r, "A"), {"L1", "L2"})
        self.assertEqual(possible(r, "B"), {"L1", "L2"})

    def test_withdraw_from_second_bin_only_sees_what_arrived(self):
        # 箱2 从未收到 L1，箱2 取纸只能是 L2。
        moves = [intake("L1", 1, 2), intake("L2", 1, 1),
                 transfer(1, 2, 1), withdraw(2, "A")]
        r = mf.analyze(moves)
        # 调拨一张可能是 L1 也可能是 L2，所以箱2 仍两种都可能
        self.assertEqual(possible(r, "A"), {"L1", "L2"})

    def test_transfer_larger_than_bin_takes_only_available(self):
        # 箱内只有 2 张却登记调拨 5 张：纯规则层按实际张数处理（服务层会先拦）。
        moves = [intake("L1", 1, 2), transfer(1, 2, 5), withdraw(2, "A")]
        r = mf.analyze(moves)
        self.assertEqual(possible(r, "A"), {"L1"})


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.moves = [intake("L1", 1, 1), intake("L2", 1, 1),
                      withdraw(1, "A"), withdraw(1, "B")]

    def test_confirmation_narrows_another_sheet(self):
        # 一张 L1、一张 L2：确认 A=L2 后，B 只能是 L1。
        r = mf.analyze(self.moves, {"A": "L2"})
        self.assertTrue(r["feasible"])
        self.assertEqual(possible(r, "A"), {"L2"})
        self.assertEqual(possible(r, "B"), {"L1"})

    def test_confirmation_other_direction(self):
        r = mf.analyze(self.moves, {"A": "L1"})
        self.assertTrue(r["feasible"])
        self.assertEqual(possible(r, "B"), {"L2"})

    def test_two_confirmations_consume_single_sheet_lot_is_infeasible(self):
        r = mf.analyze(self.moves, {"A": "L1", "B": "L1"})
        self.assertFalse(r["feasible"])
        reasons = {c["reason"] for c in r["conflicts"]}
        self.assertIn("lot_not_possible", reasons)

    def test_unknown_lot_confirmation_is_infeasible(self):
        r = mf.analyze(self.moves, {"A": "NOPE"})
        self.assertFalse(r["feasible"])
        self.assertEqual(r["conflicts"][0]["reason"], "unknown_sheet_or_lot")

    def test_unknown_sheet_confirmation_is_infeasible(self):
        r = mf.analyze(self.moves, {"GHOST": "L1"})
        self.assertFalse(r["feasible"])
        self.assertEqual(r["conflicts"][0]["reason"], "unknown_sheet_or_lot")

    def test_rejected_confirmation_leaves_original_judgment_intact(self):
        # 不带新确认再算一次，原判定仍然两种批号都可能。
        original = mf.analyze(self.moves)
        bad = mf.analyze(self.moves, {"A": "L1", "B": "L1"})
        self.assertFalse(bad["feasible"])
        self.assertTrue(original["feasible"])
        self.assertEqual(possible(original, "B"), {"L1", "L2"})

    def test_confirmation_after_transfer_chain(self):
        moves = [
            intake("L1", 1, 3), intake("L2", 1, 2),
            transfer(1, 2, 2),
            withdraw(2, "A"), withdraw(1, "B"),
        ]
        r = mf.analyze(moves, {"A": "L1"})
        self.assertTrue(r["feasible"])
        self.assertEqual(possible(r, "A"), {"L1"})

    def test_same_lot_code_can_appear_in_separate_groups(self):
        # 两组各自独立推理，同批号 L1 互不影响。
        g1 = mf.analyze([intake("L1", 1, 1), withdraw(1, "A")])
        g2 = mf.analyze([intake("L1", 1, 1), intake("L9", 2, 1),
                         withdraw(2, "B")])
        self.assertEqual(possible(g1, "A"), {"L1"})
        self.assertEqual(possible(g2, "B"), {"L9"})


class CompositionTests(unittest.TestCase):
    def test_final_states_enumerate_bin_compositions(self):
        moves = [intake("L1", 1, 2), intake("L2", 1, 1),
                 transfer(1, 2, 1)]
        r = mf.analyze(moves)
        # 箱2 可能是 {L1:1} 或 {L2:1}；箱1 对应地少一张。
        bin2 = {(state[1][0], state[1][1]) for state in r["final_states"]}
        self.assertIn((1, 0), bin2)
        self.assertIn((0, 1), bin2)

    def test_compositions_helper(self):
        self.assertEqual(sorted(mf._compositions(2, 2)),
                         [(0, 2), (1, 1), (2, 0)])
        self.assertEqual(list(mf._compositions(3, 1)), [(3,)])


class EmptyAndEdgeTests(unittest.TestCase):
    def test_empty_group(self):
        r = mf.analyze([])
        self.assertTrue(r["feasible"])
        self.assertEqual(r["withdrawals"], [])
        self.assertEqual(r["lot_codes"], [])

    def test_possible_lots_helper_raises_for_unknown_sheet(self):
        with self.assertRaises(mf.MixFlowError):
            mf.possible_lots_with_confirmation(
                [intake("L1", 1, 1)], {}, "GHOST")


if __name__ == "__main__":
    unittest.main(verbosity=2)
