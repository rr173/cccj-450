"""合印结算纯规则测试：开版费分摊、账单合计、更正差额与缴款配账。"""

from __future__ import annotations

import unittest

from screenprint import billing
from screenprint.domain import DomainError


def presses(spec):
    """spec: [(scan, club, version, screen_index), ...]"""
    return list(spec)


def rate_map(rows):
    return {(v, s): (setup, unit) for v, s, setup, unit in rows}


class SplitSetupFeeTests(unittest.TestCase):
    def test_exact_proportional_split(self):
        # 100 分按 2:2:1 整除 -> 40/40/20
        shares = billing.split_setup_fee(100, {"A": 2, "B": 2, "C": 1})
        self.assertEqual(shares, {"A": 40, "B": 40, "C": 20})
        self.assertEqual(sum(shares.values()), 100)

    def test_largest_remainder_distributes_every_cent(self):
        # 10 分 / 3 社各 1 刷：每社 3 分余 1，剩 1 分按字典序给 A
        shares = billing.split_setup_fee(10, {"A": 1, "B": 1, "C": 1})
        self.assertEqual(sum(shares.values()), 10)
        self.assertEqual(shares, {"A": 4, "B": 3, "C": 3})

    def test_remainder_order_then_lexicographic_tie(self):
        # 100 分，A 6 刷、B 3 刷、C 1 刷：
        # 60/30/10 整除，无余数；改成 101 分 -> 60(余6) 30(余3) 10(余1)，余 1 分给 A
        shares = billing.split_setup_fee(101, {"A": 6, "B": 3, "C": 1})
        self.assertEqual(shares, {"A": 61, "B": 30, "C": 10})
        # 构造同余数：10 分 / 4 社各 1 刷 -> 各 2 余 2，剩余 2 分按字典序给 A、B
        shares4 = billing.split_setup_fee(10, {"D": 1, "B": 1, "A": 1, "C": 1})
        self.assertEqual(shares4, {"A": 3, "B": 3, "C": 2, "D": 2})

    def test_zero_setup_fee_gives_zero_shares(self):
        shares = billing.split_setup_fee(0, {"A": 2, "B": 3})
        self.assertEqual(shares, {"A": 0, "B": 0})

    def test_single_club_takes_whole_fee(self):
        shares = billing.split_setup_fee(777, {"A": 4})
        self.assertEqual(shares, {"A": 777})

    def test_lexicographic_order_is_code_point_order(self):
        # 字典序：大写字母码位在小写前
        shares = billing.split_setup_fee(3, {"a": 1, "A": 1, "B": 1})
        self.assertEqual(shares, {"A": 1, "B": 1, "a": 1})


class SettleTests(unittest.TestCase):
    def setUp(self):
        # 一道网版 v1#s0：开版 10、单价 5；A 2 刷 B 1 刷
        self.p = presses([
            ("s1", "A", 1, 0), ("s2", "A", 1, 0), ("s3", "B", 1, 0),
        ])
        self.r = rate_map([(1, 0, 10, 5)])

    def test_screen_and_club_totals(self):
        bill = billing.settle(self.p, self.r)
        screen = bill["screens"][0]
        # 开版 10 按 2:1 -> A 7 (20//3=6 余 2 -> +1), B 3
        rows = {c["club"]: c for c in screen["clubs"]}
        self.assertEqual(rows["A"]["setup_share"], 7)
        self.assertEqual(rows["A"]["press_charge"], 10)
        self.assertEqual(rows["A"]["total"], 17)
        self.assertEqual(rows["B"]["setup_share"], 3)
        self.assertEqual(rows["B"]["press_charge"], 5)
        self.assertEqual(rows["B"]["total"], 8)
        clubs = {c["club"]: c["total"] for c in bill["clubs"]}
        self.assertEqual(clubs, {"A": 17, "B": 8})
        self.assertEqual(bill["grand_total"], 25)
        # 恒等式：开版费 + 总刷数 × 单价
        self.assertEqual(screen["total"], 10 + 3 * 5)

    def test_multiple_screens_accumulate_per_club(self):
        p = self.p + [
            ("s4", "B", 1, 1), ("s5", "A", 1, 1),
        ]
        r = self.r
        r[(1, 1)] = (4, 2)  # 第二道网版：开版 4，单价 2
        bill = billing.settle(p, r)
        self.assertEqual(len(bill["screens"]), 2)
        clubs = {c["club"]: c for c in bill["clubs"]}
        # A: 网版0 17 + 网版1（开版 4 平分 2 + 单价 2）= 21
        self.assertEqual(clubs["A"]["total"], 17 + 4)
        # B: 网版0 8 + 网版1（开版 2 + 单价 2）= 12
        self.assertEqual(clubs["B"]["total"], 8 + 4)
        self.assertEqual(bill["grand_total"], 33)
        # 每个社团两条明细，逐网版合计
        self.assertEqual({len(c["lines"]) for c in bill["clubs"]}, {2})

    def test_missing_rate_rejected(self):
        p = self.p + [("s4", "A", 2, 0)]
        with self.assertRaises(DomainError) as ctx:
            billing.settle(p, self.r)
        self.assertEqual(ctx.exception.code, "rate_coverage_invalid")

    def test_zero_fees_allowed(self):
        r = rate_map([(1, 0, 0, 0)])
        bill = billing.settle(self.p, r)
        self.assertEqual(bill["grand_total"], 0)
        for club in bill["clubs"]:
            self.assertEqual(club["total"], 0)

    def test_screen_keys_are_stable(self):
        self.assertEqual(billing.screen_key(7, 3), "v7#s3")


class DeltaTests(unittest.TestCase):
    def test_delta_includes_new_and_removed_clubs(self):
        old = {"A": 100, "B": 50}
        new = {"A": 40, "C": 60}  # B 清零移出，C 新挂账
        deltas = billing.allocation_deltas(old, new)
        by_club = {d["club"]: d for d in deltas}
        self.assertEqual(by_club["A"]["delta"], -60)
        self.assertEqual(by_club["B"]["delta"], -50)
        self.assertEqual(by_club["B"]["after"], 0)
        self.assertEqual(by_club["C"]["delta"], 60)
        self.assertEqual(by_club["C"]["before"], 0)
        # 只列非零变化且按社团编号排序
        self.assertEqual([d["club"] for d in deltas], ["A", "B", "C"])

    def test_no_change_means_empty_deltas(self):
        self.assertEqual(billing.allocation_deltas({"A": 10}, {"A": 10}), [])


class AllocateFundsTests(unittest.TestCase):
    def test_fifo_sessions_paid_in_full_then_next(self):
        rows, refundable = billing.allocate_funds(100, [(1, 40), (2, 90), (3, 10)])
        self.assertEqual([r["allocated"] for r in rows], [40, 60, 0])
        self.assertEqual([r["unpaid"] for r in rows], [0, 30, 10])
        self.assertEqual(refundable, 0)

    def test_surplus_becomes_refundable(self):
        rows, refundable = billing.allocate_funds(200, [(1, 40), (2, 60)])
        self.assertEqual([r["unpaid"] for r in rows], [0, 0])
        self.assertEqual(refundable, 100)

    def test_no_funds_nothing_allocated(self):
        rows, refundable = billing.allocate_funds(0, [(1, 40)])
        self.assertEqual(rows[0]["allocated"], 0)
        self.assertEqual(rows[0]["unpaid"], 40)
        self.assertEqual(refundable, 0)

    def test_exact_settlement_leaves_zero_balance(self):
        rows, refundable = billing.allocate_funds(40, [(1, 40)])
        self.assertEqual(rows[0]["unpaid"], 0)
        self.assertEqual(refundable, 0)


class ValidationTests(unittest.TestCase):
    def test_session_requires_entries_and_rates(self):
        for bad in ({}, {"entries": [], "rates": []},
                    {"entries": [{"scan_id": "s", "club": "A"}], "rates": []}):
            with self.assertRaises(DomainError) as ctx:
                billing.validate_session_payload(bad)
            self.assertEqual(ctx.exception.status, 400)

    def test_duplicate_scan_in_one_session(self):
        with self.assertRaises(DomainError) as ctx:
            billing.validate_session_payload({
                "entries": [{"scan_id": "s1", "club": "A"},
                            {"scan_id": "s1", "club": "B"}],
                "rates": [{"version_id": 1, "screen_index": 0,
                           "setup_fee": 1, "unit_price": 1}],
            })
        self.assertEqual(ctx.exception.code, "duplicate_scan_in_session")

    def test_duplicate_rate_rejected(self):
        with self.assertRaises(DomainError) as ctx:
            billing.validate_session_payload({
                "entries": [{"scan_id": "s1", "club": "A"}],
                "rates": [
                    {"version_id": 1, "screen_index": 0, "setup_fee": 1, "unit_price": 1},
                    {"version_id": 1, "screen_index": 0, "setup_fee": 2, "unit_price": 2},
                ],
            })
        self.assertEqual(ctx.exception.code, "duplicate_rate")

    def test_negative_and_boolean_money_rejected(self):
        base = {"entries": [{"scan_id": "s1", "club": "A"}],
                "rates": [{"version_id": 1, "screen_index": 0,
                           "setup_fee": 0, "unit_price": 0}]}
        base["rates"][0]["setup_fee"] = -1
        with self.assertRaises(DomainError):
            billing.validate_session_payload(base)
        base["rates"][0]["setup_fee"] = True  # bool 不是整数
        with self.assertRaises(DomainError):
            billing.validate_session_payload(base)

    def test_request_id_pattern(self):
        with self.assertRaises(DomainError) as ctx:
            billing.require_request_id({})
        self.assertEqual(ctx.exception.code, "request_id_required")
        self.assertEqual(billing.require_request_id({"request_id": "REQ.1:2-x_3"}),
                         "REQ.1:2-x_3")
        with self.assertRaises(DomainError):
            billing.require_request_id({"request_id": "bad id!"})

    def test_ledger_amount_must_be_positive(self):
        with self.assertRaises(DomainError):
            billing.validate_ledger_payload({"amount": 0})
        self.assertEqual(billing.validate_ledger_payload({"amount": 5}),
                         {"amount": 5, "note": None})

    def test_fingerprint_stable_and_order_insensitive(self):
        f1 = billing.fingerprint({"a": 1, "b": [1, 2]})
        f2 = billing.fingerprint({"b": [1, 2], "a": 1})
        f3 = billing.fingerprint({"a": 2, "b": [1, 2]})
        self.assertEqual(f1, f2)
        self.assertNotEqual(f1, f3)


if __name__ == "__main__":
    unittest.main()
