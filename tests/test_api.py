"""HTTP-level tests for the screen-printing continuation service."""

from __future__ import annotations

import unittest

from tests.harness import ServiceTestCase


class WorkAndVersionTests(ServiceTestCase):
    def test_work_and_version_lifecycle(self):
        work = self.make_work("POSTER", "Spring poster")
        version = self.make_version(
            "POSTER",
            [
                {"color": 10, "cells": [0, 1, 2, 3]},
                {"color": 20, "cells": [0, 1]},
            ],
            label="first approval",
        )
        self.assertEqual(version["status"], "pending")
        self.assertEqual(version["screen_count"], 2)

        approved = self.approve(version["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertIsNotNone(approved["approved_at"])

        # Each approval is its own version and never reopens an old one.
        later = self.make_version("POSTER", [{"color": 30, "cells": [0, 1, 2, 3]}])
        self.assertEqual(later["seq"], 2)
        self.assertEqual(later["status"], "pending")
        work_now = self.api.get("/works/POSTER")[1]
        self.assertEqual([v["seq"] for v in work_now["versions"]], [1, 2])

    def test_pending_version_cannot_be_used_to_claim(self):
        self.make_work("W")
        pending = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.add_sheet("A1", "W", 1)
        status, data = self.api.post(f"/versions/{pending['id']}/jobs",
                                     {"sheets": ["A1"]})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "version_not_ready")

    def test_version_validation(self):
        self.make_work("W")
        cases = [
            ({"cells": 2, "screens": []}, "invalid_request"),
            ({"cells": 2, "screens": [{"color": 1, "cells": [0, 5]}]}, "invalid_request"),
            ({"cells": 2, "screens": [{"color": 1, "cells": [0, 0]}]}, "invalid_request"),
            ({"cells": True, "screens": [{"color": 1, "cells": [0]}]}, "invalid_request"),
            ({"cells": 2, "screens": [{"color": 1, "cells": [0]}] * 25}, "too_many_screens"),
        ]
        for body, code in cases:
            status, data = self.api.post("/works/W/versions", body)
            self.assertEqual(status, 409 if code == "too_many_screens" else 400)
            self.assertEqual(data["error"]["code"], code, body)

    def test_twenty_four_screens_allowed_twenty_five_rejected(self):
        self.make_work("W")
        screens = [{"color": i % 5, "cells": [0]} for i in range(24)]
        version = self.make_version("W", screens, cells=1)
        self.assertEqual(version["screen_count"], 24)
        with self.assertRaises(AssertionError):
            self.make_version("W", screens + [{"color": 7, "cells": [0]}])


class PlanningTests(ServiceTestCase):
    def test_plan_skips_screens_when_layers_are_indistinguishable(self):
        """A correction repeats a colour, so the old layer can stand in."""
        self.make_work("W")
        old = self.make_version("W", [
            {"color": 1, "cells": [0]},
            {"color": 2, "cells": [0]},
            {"color": 3, "cells": [0]},
        ], cells=1)
        self.approve(old["id"])
        self.add_sheet("S1", "W", 1)
        job = self.claim(old["id"], ["S1"])
        self.assertEqual(len(job["sheets"][0]["plan"]), 3)
        self.print_screen(job["id"], "S1", 1, "scan-old-1")
        # Stop before screens 2 and 3: the sheet now carries [1].
        self.api.post(f"/jobs/{job['id']}/stop")

        # Corrected approval: 1,2,3,2,3.  Starting from [1], screens 0 and 1
        # (colour 1, 2) can be skipped: the existing 1 and a new 2.
        corrected = self.make_version("W", [
            {"color": 1, "cells": [0]},
            {"color": 2, "cells": [0]},
            {"color": 3, "cells": [0]},
            {"color": 2, "cells": [0]},
            {"color": 3, "cells": [0]},
        ], cells=1, label="correction")
        self.approve(corrected["id"])
        status, plan = self.api.get(f"/sheets/S1/status?version_id={corrected['id']}")
        self.assertEqual(status, 200)
        self.assertTrue(plan["usable"])
        self.assertEqual(plan["remaining_screens"], 4)
        self.assertEqual([s["index"] for s in plan["plan"]], [1, 2, 3, 4])
        job2 = self.claim(corrected["id"], ["S1"])
        self.assertEqual(job2["sheets"][0]["plan"], plan["plan"])
        self.print_all(job2["id"], "S1", len(plan["plan"]), "corrected")
        self.deliver(job2["id"], "S1")
        sheet = self.sheet("S1")
        self.assertEqual(sheet["stacks"], [[1, 2, 3, 2, 3]])

    def test_plan_skips_whole_screen_but_keeps_cells_consistent(self):
        """Skipping is only allowed when every cell of the screen fits."""
        self.make_work("W")
        self.make_version("W", [
            {"color": 1, "cells": [0, 1]},
            {"color": 2, "cells": [0]},
            {"color": 2, "cells": [1]},
        ])
        version = self.api.get("/works/W")[1]["versions"][0]
        self.approve(version["id"])
        self.add_sheet("S", "W", 2)
        job = self.claim(version["id"], ["S"])
        self.print_screen(job["id"], "S", 1, "s1")
        self.api.post(f"/jobs/{job['id']}/stop")
        plan = self.api.get(f"/sheets/S/status?version_id={version['id']}")[1]
        # Both colours are 2, so each cell needs one more layer; either order
        # is legal, and both indixes must be selectable individually.
        self.assertEqual(plan["remaining_screens"], 2)
        self.assertEqual([s["index"] for s in plan["plan"]], [1, 2])

    def test_unusable_sheet_is_reported_not_claimed(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]},
                                   {"color": 2, "cells": [0]},
                                   {"color": 3, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("S", "W", 1)
        job = self.claim(v["id"], ["S"])
        self.print_screen(job["id"], "S", 1, "a")
        self.api.post(f"/jobs/{job['id']}/stop")
        # Target requires colour 5 on top; extra ink 3 would be needed after 2,
        # but the sheet already has 1 only, so it is still usable.
        other = self.make_version("W", [{"color": 2, "cells": [0]}], cells=1)
        self.approve(other["id"])
        status, report = self.api.get(f"/sheets/S/status?version_id={other['id']}")
        self.assertEqual(status, 200)
        self.assertFalse(report["usable"])
        self.assertEqual(report["reason"], "not_usable")
        status, data = self.api.post(f"/versions/{other['id']}/jobs", {"sheets": ["S"]})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["details"]["problems"][0]["reason"], "not_usable")

    def test_other_work_sheet_rejected(self):
        self.make_work("A")
        self.make_work("B")
        v = self.make_version("A", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("BS", "B", 1)
        status, data = self.api.post(f"/versions/{v['id']}/jobs", {"sheets": ["BS"]})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["details"]["problems"][0]["reason"], "wrong_work")


class ClaimTests(ServiceTestCase):
    def test_batch_is_all_or_nothing(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        self.add_sheet("B", "W", 1)
        self.add_sheet("C", "W", 1)
        self.claim(v["id"], ["A", "B"])
        status, data = self.claim(v["id"], ["A", "C"], expect=409, return_status=True)
        self.assertEqual(data["error"]["code"], "batch_rejected")
        # C was not touched by the rejected batch.
        report = self.api.get(f"/sheets/C/status?version_id={v['id']}")[1]
        self.assertTrue(report["usable"])

    def test_duplicate_sheet_codes_rejected(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        status, data = self.api.post(f"/versions/{v['id']}/jobs", {"sheets": ["A", "A"]})
        self.assertEqual(status, 400)

    def test_delivered_sheet_frees_it_and_cannot_continue(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v["id"], ["A"])
        self.print_all(job["id"], "A", 1, "p")
        self.deliver(job["id"], "A")
        sheet = self.sheet("A")
        self.assertEqual(sheet["stacks"], [[1]])
        self.assertIsNone(sheet["current_job"])
        status, data = self.print_screen(job["id"], "A", 2, "again")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "job_closed")

    def test_delivery_requires_full_ink(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0, 1]}], cells=2)
        self.approve(v["id"])
        self.add_sheet("A", "W", 2)
        job = self.claim(v["id"], ["A"])
        status, data = self.api.post(f"/jobs/{job['id']}/deliver", {"sheet": "A"})
        self.assertEqual(status, 409, data)
        self.assertEqual(data["error"]["code"], "ink_incomplete")

    def test_wrong_printed_position_rejected(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]},
                                   {"color": 2, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v["id"], ["A"])
        status, data = self.print_screen(job["id"], "A", 2, "skip")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "wrong_position")
        self.assertEqual(data["error"]["details"]["expected_seq"], 1)


class StopRetractTests(ServiceTestCase):
    def test_stop_keeps_ink_and_releases_undelivered_sheets(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]},
                                   {"color": 2, "cells": [0]}], cells=1)
        self.approve(v["id"])
        a = self.add_sheet("A", "W", 1)
        b = self.add_sheet("B", "W", 1)
        job = self.claim(v["id"], ["A", "B"])
        self.print_screen(job["id"], "A", 1, "a1")
        status, data = self.api.post(f"/jobs/{job['id']}/stop")
        self.assertEqual(status, 200, data)
        self.assertEqual(sorted(data["released_sheet_ids"]), sorted([a["id"], b["id"]]))
        self.assertEqual(data["job"]["status"], "stopped")
        self.assertEqual(self.sheet("A")["stacks"], [[1]])
        self.assertEqual(self.sheet("A")["current_job"], None)
        # Both sheets are usable again for the same approved version.
        status, data = self.api.post(f"/versions/{v['id']}/jobs", {"sheets": ["A", "B"]})
        self.assertEqual(status, 201, data)

    def test_stop_then_report_rejected(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v["id"], ["A"])
        self.api.post(f"/jobs/{job['id']}/stop")
        status, data = self.print_screen(job["id"], "A", 1, "late")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "job_closed")

    def test_retraction_releases_sheets_and_keeps_delivered(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        b = self.add_sheet("B", "W", 1)
        job = self.claim(v["id"], ["A", "B"])
        self.print_all(job["id"], "A", 1, "a")
        self.deliver(job["id"], "A")
        status, data = self.api.post(f"/versions/{v['id']}/retract")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["version"]["status"], "retracted")
        self.assertEqual(data["released_sheet_ids"], [b["id"]])
        sheet_a = self.sheet("A")
        self.assertEqual(sheet_a["stacks"], [[1]])
        # Delivered paper keeps its history; B is free for another approval.
        status, data = self.api.post(f"/versions/{v['id']}/jobs", {"sheets": ["B"]})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "version_not_ready")
        status, data = self.api.post(f"/versions/{v['id']}/approve")
        self.assertEqual(status, 409)

    def test_retraction_leaves_old_job_reportable_until_retracted(self):
        """New approval does not close old jobs; retraction does."""
        self.make_work("W")
        v1 = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v1["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v1["id"], ["A"])
        # Approve a second version: old job still open.
        v2 = self.make_version("W", [{"color": 2, "cells": [0]}], cells=1)
        self.approve(v2["id"])
        status, data = self.print_screen(job["id"], "A", 1, "old-still-works")
        self.assertEqual(status, 200, data)
        # Now retract v1: the old job stops and A is released.
        self.api.post(f"/versions/{v1['id']}/retract")
        status, data = self.print_screen(job["id"], "A", 2, "too-late")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "job_closed")


class ScanTests(ServiceTestCase):
    def test_scan_id_is_globally_unique(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        self.add_sheet("B", "W", 1)
        job = self.claim(v["id"], ["A", "B"])
        self.assertEqual(self.print_screen(job["id"], "A", 1, "same")[0], 200)
        status, data = self.print_screen(job["id"], "B", 1, "same")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "duplicate_scan")
        # B has no ink from the rejected scan.
        self.assertEqual(self.sheet("B")["stacks"], [[]])

    def test_duplicate_scan_wins_over_position_error(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v["id"], ["A"])
        self.print_screen(job["id"], "A", 1, "once")
        status, data = self.print_screen(job["id"], "A", 1, "once")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "duplicate_scan")


if __name__ == "__main__":
    unittest.main()


class EmptyPlanTests(ServiceTestCase):
    def test_already_identical_sheet_gets_empty_plan_and_delivers(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]},
                                   {"color": 2, "cells": [0]}], cells=1)
        self.approve(v["id"])
        self.add_sheet("A", "W", 1)
        job = self.claim(v["id"], ["A"])
        self.print_all(job["id"], "A", 2, "first")
        # Stop instead of delivering: the ink is already the full target.
        self.api.post(f"/jobs/{job['id']}/stop")
        report = self.api.get(f"/sheets/A/status?version_id={v['id']}")[1]
        self.assertTrue(report["usable"])
        self.assertEqual(report["plan"], [])
        self.assertEqual(report["remaining_screens"], 0)
        # Claiming is still allowed; the empty plan can be delivered as is.
        job2 = self.claim(v["id"], ["A"])
        self.assertEqual(job2["sheets"][0]["plan"], [])
        self.deliver(job2["id"], "A")
        self.assertTrue(self.sheet("A")["deliveries"])

    def test_already_identical_sheet_status_for_pending_version(self):
        self.make_work("W")
        v = self.make_version("W", [{"color": 1, "cells": [0]}], cells=1)
        self.add_sheet("A", "W", 1)
        status, data = self.api.get(f"/sheets/A/status?version_id={v['id']}")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "version_not_ready")
