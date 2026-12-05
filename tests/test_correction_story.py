"""End-to-end story: an approved pattern is corrected mid-batch."""

from __future__ import annotations

import threading
import unittest

from tests.harness import ServiceTestCase


class CorrectionStoryTests(ServiceTestCase):
    """A real shop-floor sequence, asserted step by step.

    Work CARD prints cells 0..3.  Version 1 is approved; three sheets are
    claimed.  While the batch is half printed, a correction arrives as
    version 2: the final gold is replaced by a different colour.  Version 2
    is approved, version 1 is withdrawn, and the sheets that still hold a
    valid prefix are finished under version 2 while the fully printed but
    uncorrected sheet is rejected.
    """

    def test_correction_reuses_partially_printed_paper(self):
        self.make_work("CARD", "Greeting card")
        v1 = self.make_version(
            "CARD",
            [
                # v1: cream background, red, blue, gold
                {"color": 100, "cells": [0, 1, 2, 3]},
                {"color": 200, "cells": [0, 1]},
                {"color": 300, "cells": [2, 3]},
                {"color": 400, "cells": [0, 1, 2, 3]},
            ],
            label="initial approval",
        )
        self.approve(v1["id"])

        sheets = {}
        for code in ("C-01", "C-02", "C-03"):
            sheets[code] = self.add_sheet(code, "CARD", 4)

        job1 = self.claim(v1["id"], ["C-01", "C-02", "C-03"])
        for item in job1["sheets"]:
            self.assertEqual(len(item["plan"]), 4)

        # C-01 is fully printed but not yet delivered; C-02 has the first two
        # screens; C-03 is still blank.
        self.print_all(job1["id"], "C-01", 4, "v1")
        for seq in (1, 2):
            self.assertEqual(
                self.print_screen(job1["id"], "C-02", seq, f"C-02-v1-{seq}")[0], 200
            )
        self.assertEqual(self.sheet("C-01")["stacks"],
                         [[100, 200, 400], [100, 200, 400], [100, 300, 400],
                          [100, 300, 400]])
        self.assertEqual(self.sheet("C-02")["stacks"],
                         [[100, 200], [100, 200], [100], [100]])
        self.assertEqual(self.sheet("C-03")["stacks"], [[], [], [], []])

        # ---- correction arrives -------------------------------------
        # v2 keeps the first three screens but replaces the gold (400) screen
        # with colour 500.  Cell numbering is unchanged and only four screens
        # remain.  Sheets that carry a prefix of v2 can finish; a sheet that
        # already carries 400 on top cannot.
        v2 = self.make_version(
            "CARD",
            [
                {"color": 100, "cells": [0, 1, 2, 3]},
                {"color": 200, "cells": [0, 1]},
                {"color": 300, "cells": [2, 3]},
                {"color": 500, "cells": [0, 1, 2, 3]},
            ],
            label="customer correction",
        )
        self.approve(v2["id"])

        # The old job is still open while v1 remains approved, so C-01 can be
        # delivered under v1 if the shop chooses.  Here we retract v1, since
        # the customer rejected that pattern.
        status, retract = self.api.post(f"/versions/{v1['id']}/retract")
        self.assertEqual(status, 200, retract)
        # All three sheets were still undelivered: C-01 had finished v1 ink but
        # had not been signed off, so it is released too.
        self.assertEqual(sorted(retract["released_sheet_ids"]),
                         sorted(sheets[c]["id"] for c in sheets))
        # Retraction did not erase ink; it only closed the old job.
        self.assertEqual(self.sheet("C-02")["stacks"],
                         [[100, 200], [100, 200], [100], [100]])

        # Inspect each sheet against v2 before claiming.
        report = self.api.get(f"/sheets/C-01/status?version_id={v2['id']}")[1]
        self.assertFalse(report["usable"])
        self.assertEqual(report["reason"], "not_usable")

        report = self.api.get(f"/sheets/C-02/status?version_id={v2['id']}")[1]
        self.assertTrue(report["usable"])
        # Screens 0 and 1 are already on the sheet; only 2 and 3 remain.
        self.assertEqual([step["index"] for step in report["plan"]], [2, 3])
        report = self.api.get(f"/sheets/C-03/status?version_id={v2['id']}")[1]
        self.assertTrue(report["usable"])
        self.assertEqual([step["index"] for step in report["plan"]], [0, 1, 2, 3])

        # Batch rejection is atomic: C-01 cannot join, so nothing is claimed.
        status, data = self.claim(v2["id"], ["C-02", "C-01"], expect=409,
                                  return_status=True)
        self.assertEqual(data["error"]["code"], "batch_rejected")
        self.assertEqual(data["error"]["details"]["problems"],
                         [{"sheet": "C-01", "reason": "not_usable"}])
        self.assertTrue(
            self.api.get(f"/sheets/C-02/status?version_id={v2['id']}")[1]["usable"]
        )

        # The keeper of the rejected sheet is noted; the other two proceed.
        job2 = self.claim(v2["id"], ["C-02", "C-03"])
        plans = {item["sheet"]: item["plan"] for item in job2["sheets"]}
        self.assertEqual([s["index"] for s in plans["C-02"]], [2, 3])
        self.assertEqual([s["index"] for s in plans["C-03"]], [0, 1, 2, 3])

        self.print_all(job2["id"], "C-02", len(plans["C-02"]), "v2")
        self.print_all(job2["id"], "C-03", len(plans["C-03"]), "v2")
        self.deliver(job2["id"], "C-02")
        delivered = self.deliver(job2["id"], "C-03")
        self.assertTrue(delivered["job_completed"])

        # Both delivered sheets carry exactly the v2 target.
        target = [[100, 200, 500], [100, 200, 500],
                  [100, 300, 500], [100, 300, 500]]
        for code in ("C-02", "C-03"):
            sheet = self.sheet(code)
            self.assertEqual(sheet["stacks"], target)
            self.assertEqual(sheet["deliveries"][0]["version_id"], v2["id"])
            self.assertIsNone(sheet["current_job"])

        # C-01 is still untouched by v2 and still holds its v1 ink, with its
        # v1 job closed and its paper free.
        c01 = self.sheet("C-01")
        self.assertEqual(c01["stacks"],
                         [[100, 200, 400], [100, 200, 400], [100, 300, 400],
                          [100, 300, 400]])
        self.assertIsNone(c01["current_job"])

        # A further correction (v3) can again be planned from what is left.
        v3 = self.make_version("CARD", [
            {"color": 100, "cells": [0, 1, 2, 3]},
            {"color": 200, "cells": [0, 1]},
            {"color": 300, "cells": [2, 3]},
        ], label="third approval")
        self.approve(v3["id"])
        report = self.api.get(f"/sheets/C-02/status?version_id={v3['id']}")[1]
        # A delivered sheet is no longer claimable, and its ink (with 500 on
        # top) is not a prefix of v3 either.
        self.assertFalse(report["usable"])

    def test_new_approval_does_not_close_old_job(self):
        """A fresh approval must not disturb work already claimed."""
        self.make_work("W")
        v1 = self.make_version("W", [{"color": 1, "cells": [0]},
                                    {"color": 2, "cells": [0]}], cells=1)
        self.approve(v1["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v1["id"], ["A"])
        v2 = self.make_version("W", [{"color": 1, "cells": [0]},
                                    {"color": 9, "cells": [0]}], cells=1)
        self.approve(v2["id"])
        # Old job still reports and delivers under v1.
        for seq in (1, 2):
            self.assertEqual(
                self.print_screen(job["id"], "A", seq, f"still-v1-{seq}")[0], 200
            )
        self.deliver(job["id"], "A")
        self.assertEqual(self.sheet("A")["deliveries"][0]["version_id"], v1["id"])

    def test_stop_frees_paper_for_new_version(self):
        self.make_work("W")
        v1 = self.make_version("W", [{"color": 1, "cells": [0]},
                                    {"color": 2, "cells": [0]}], cells=1)
        self.approve(v1["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v1["id"], ["A"])
        self.print_screen(job["id"], "A", 1, "one")
        self.api.post(f"/jobs/{job['id']}/stop")
        v2 = self.make_version("W", [{"color": 1, "cells": [0]},
                                    {"color": 2, "cells": [0]}], cells=1)
        self.approve(v2["id"])
        job2 = self.claim(v2["id"], ["A"])
        # The correction is identical, but the existing colour-1 layer means
        # only the remaining screen is planned.
        self.assertEqual([s["index"] for s in job2["sheets"][0]["plan"]], [1])
        self.print_all(job2["id"], "A", 1, "v2")
        self.deliver(job2["id"], "A")
        self.assertEqual(self.sheet("A")["stacks"], [[1, 2]])


class ConcurrencyTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]},
                                   {"color": 2, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        self.version_id = v["id"]

    def test_two_claims_for_one_sheet_have_one_winner(self):
        outcomes = []

        def claim():
            outcomes.append(self.api.post(
                f"/versions/{self.version_id}/jobs", {"sheets": ["A"]}
            ))

        threads = [threading.Thread(target=claim) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [data for status, data in outcomes if status == 201]
        losers = [data for status, data in outcomes if status == 409]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertEqual(len(losers), 7, outcomes)
        for data in losers:
            self.assertEqual(data["error"]["code"], "batch_rejected")
            self.assertEqual(data["error"]["details"]["problems"][0]["reason"],
                             "sheet_busy")

    def test_retraction_and_print_are_applied_in_order(self):
        job = self.claim(self.version_id, ["A"])
        barrier = threading.Barrier(2)
        results = {}

        def print_once():
            barrier.wait()
            results["print"] = self.print_screen(job["id"], "A", 1, "race-print")

        def retract():
            barrier.wait()
            results["retract"] = self.api.post(
                f"/versions/{self.version_id}/retract")

        threads = [threading.Thread(target=print_once),
                   threading.Thread(target=retract)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        print_status, print_body = results["print"]
        retract_status, retract_body = results["retract"]
        self.assertEqual(retract_status, 200, retract_body)
        self.assertEqual(retract_body["version"]["status"], "retracted")
        # Either order ends with the undelivered sheet released for reuse.
        self.assertEqual(retract_body["released_sheet_ids"],
                         [self.sheet("A")["id"]])
        if print_status == 200:
            # Print was accepted first; it stays as real ink on the paper.
            self.assertEqual(self.sheet("A")["stacks"], [[1]])
        else:
            # Retraction was accepted first; the print is refused.
            self.assertEqual(print_status, 409)
            self.assertEqual(self.sheet("A")["stacks"], [[]])


if __name__ == "__main__":
    unittest.main()
