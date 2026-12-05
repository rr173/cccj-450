"""Unit tests for the pure printing rules and the planner."""

from __future__ import annotations

import itertools
import random
import unittest

from screenprint import domain


def make_screens(cells, specs):
    return [{"color": color, "cells": list(cs)} for color, cs in specs]


def replay(actual, screens, plan):
    state = [list(stack) for stack in actual]
    for index in plan:
        screen = screens[index]
        for cell in screen["cells"]:
            state[cell].append(screen["color"])
    return state


def brute_force(actual, cells, screens):
    """Exhaustive search over screen subsets, for cross-checking."""
    target = domain.target_stacks(cells, screens)
    for cell, stack in enumerate(actual):
        if stack != target[cell][: len(stack)]:
            return None
    for count in range(len(screens) + 1):
        for chosen in itertools.combinations(range(len(screens)), count):
            state = [list(stack) for stack in actual]
            legal = True
            for index in chosen:
                screen = screens[index]
                for cell in screen["cells"]:
                    state[cell].append(screen["color"])
                    if state[cell] != target[cell][: len(state[cell])]:
                        legal = False
                        break
                if not legal:
                    break
            if legal and state == target:
                return list(chosen)
    return None


class TargetTests(unittest.TestCase):
    def test_target_stacks_are_bottom_to_top(self):
        screens = make_screens(3, [(10, [0, 1]), (20, [0]), (30, [0, 1, 2])])
        stacks = domain.target_stacks(3, screens)
        self.assertEqual(stacks, [[10, 20, 30], [10, 30], [30]])

    def test_empty_plan_when_already_identical(self):
        screens = make_screens(2, [(1, [0]), (2, [0, 1])])
        stacks = domain.target_stacks(2, screens)
        self.assertEqual(domain.plan_indices(stacks, 2, screens), [])
        steps = domain.plan_steps(screens, [])
        self.assertEqual(steps, [])


class PlannerTests(unittest.TestCase):
    def assert_legal(self, actual, cells, screens, plan):
        target = domain.target_stacks(cells, screens)
        state = replay(actual, screens, plan)
        self.assertEqual(state, target)
        self.assertTrue(all(plan[i] < plan[i + 1] for i in range(len(plan) - 1)))
        for cell in range(cells):
            self.assertEqual(state[cell], target[cell])

    def test_prefix_sheet_needs_remaining_screens(self):
        screens = make_screens(2, [(1, [0, 1]), (2, [0]), (3, [0, 1])])
        actual = [[1], [1]]
        plan = domain.plan_indices(actual, 2, screens)
        self.assertEqual(plan, [1, 2])

    def test_layer_with_same_colour_can_stand_in_for_a_skipped_screen(self):
        # Actual [1] is a prefix of target [1, 2, 3, 2, 3]; screen 0 (colour 1)
        # is redundant, and the rest must print in order.
        screens = make_screens(1, [(1, [0]), (2, [0]), (3, [0]), (2, [0]), (3, [0])])
        plan = domain.plan_indices([[1]], 1, screens)
        self.assertEqual(plan, [1, 2, 3, 4])

    def test_skip_is_only_legal_when_all_screen_cells_fit(self):
        # Screen 1 inks cells 0 and 1.  Cell 0 already has colour 1 but cell 1
        # does not, so screen 1 cannot be skipped; it must print on both.
        screens = make_screens(2, [(1, [0]), (2, [0, 1]), (1, [1])])
        actual = [[1], []]
        plan = domain.plan_indices(actual, 2, screens)
        self.assertEqual(plan, [1, 2])

    def test_screen_not_printable_now_is_skipped_but_later_ones_print(self):
        # Screen 0 (colour 3 on cells 0 and 2) cannot print: cell 0 needs
        # colour 1 next.  It is skipped, and the later screens finish the job.
        # A naive "print whenever possible" scan would fail here, because
        # printing screen 1 first burns a layer cell 1 still needs.
        screens = make_screens(
            3,
            [
                (3, [0, 2]),
                (1, [0, 2]),
                (3, [0, 1, 2]),
                (1, [2]),
                (1, [0, 1, 2]),
            ],
        )
        actual = [[3, 1, 3], [3], [3, 1, 3]]
        plan = domain.plan_indices(actual, 3, screens)
        self.assertEqual(plan, [3, 4])
        self.assert_legal(actual, 3, screens, plan)

    def test_wrong_colour_prefix_is_not_usable(self):
        screens = make_screens(1, [(1, [0]), (2, [0])])
        self.assertIsNone(domain.plan_indices([[3]], 1, screens))
        self.assertIsNone(domain.plan_indices([[1, 2, 3]], 1, screens))

    def test_cell_count_mismatch_raises(self):
        screens = make_screens(2, [(1, [0])])
        with self.assertRaises(domain.DomainError) as caught:
            domain.plan_indices([[]], 2, screens)
        self.assertEqual(caught.exception.status, 409)

    def test_planner_matches_brute_force(self):
        rng = random.Random(20261205)
        checked = 0
        for _ in range(4000):
            cells = rng.randint(1, 4)
            screens = []
            for _ in range(rng.randint(1, 6)):
                chosen = sorted(rng.sample(range(cells), rng.randint(1, cells)))
                screens.append({"color": rng.randint(1, 3), "cells": chosen})
            target = domain.target_stacks(cells, screens)
            if rng.random() < 0.9:
                actual = [
                    list(target[c][: rng.randint(0, len(target[c]))]) for c in range(cells)
                ]
            else:
                actual = [[rng.randint(1, 3) for _ in range(rng.randint(0, 2))]
                          for _ in range(cells)]
            expected = brute_force(actual, cells, screens)
            got = domain.plan_indices(actual, cells, screens)
            self.assertEqual(got is None, expected is None,
                             (actual, screens, got, expected))
            if got is not None:
                self.assert_legal(actual, cells, screens, got)
                checked += 1
        self.assertGreater(checked, 1000)

    def test_twenty_four_screens_are_planned_quickly(self):
        cells = 6
        screens = []
        for index in range(24):
            screens.append({"color": (index % 3) + 1,
                            "cells": [index % cells, (index + 2) % cells]})
        target = domain.target_stacks(cells, screens)
        actual = [list(target[c][: len(target[c]) // 2]) for c in range(cells)]
        plan = domain.plan_indices(actual, cells, screens)
        self.assertIsNotNone(plan)
        self.assert_legal(actual, cells, screens, plan)


class ValidationTests(unittest.TestCase):
    def test_version_requires_screens_and_valid_cells(self):
        with self.assertRaises(domain.DomainError):
            domain.validate_new_version({"cells": 2, "screens": []})
        with self.assertRaises(domain.DomainError):
            domain.validate_new_version(
                {"cells": 1, "screens": [{"color": 1, "cells": [1]}]}
            )
        with self.assertRaises(domain.DomainError):
            domain.validate_new_version(
                {"cells": 1, "screens": [{"color": 1, "cells": [0]}] * 25}
            )

    def test_boolean_is_not_an_integer(self):
        with self.assertRaises(domain.DomainError):
            domain.validate_new_version(
                {"cells": True, "screens": [{"color": 1, "cells": [0]}]}
            )

    def test_screens_are_normalised_in_order(self):
        version = domain.validate_new_version({
            "cells": 3,
            "screens": [
                {"color": 9, "cells": [2, 0]},
                {"color": 4, "cells": [1]},
            ],
        })
        self.assertEqual(version["screens"][0], {"color": 9, "cells": [0, 2]})
        self.assertEqual(version["screens"][1], {"color": 4, "cells": [1]})
        self.assertEqual(domain.target_stacks(3, version["screens"]),
                         [[9], [4], [9]])


if __name__ == "__main__":
    unittest.main()
