"""Tests for date detection, incremental merge preserving manual edits, and leap-year reports."""
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from yearrecap.config import RecapConfig
from yearrecap.media import (
    extract_date_from_filename,
    parse_iso_to_local_naive,
    sync_assignments,
)
from yearrecap.reports import compute_stats, days_in_year, generate_csv_rows, generate_visual_report


class TestMediaAndReports(unittest.TestCase):
    def test_filename_date_patterns(self):
        cases = {
            "IMG_20261212.jpg": (2026, 12, 12, 0, 0),
            "IMG-20260105-WA0010.jpg": (2026, 1, 5, 0, 0),
            "Screenshot_20260323_181709_AppSheet.jpg": (2026, 3, 23, 18, 17),
            "20260102_161334.jpg": (2026, 1, 2, 16, 13),
            "2026-03-14_photo.jpg": (2026, 3, 14, 0, 0),
            "WhatsApp Image 2026-08-19 at 21.45.10.jpeg": (2026, 8, 19, 21, 45),
        }
        for name, expected in cases.items():
            dt = extract_date_from_filename(name)
            self.assertIsNotNone(dt, f"Failed on {name}")
            self.assertEqual((dt.year, dt.month, dt.day, dt.hour, dt.minute), expected)

        # Should reject invalid/old/unix-timestamp digit runs
        self.assertIsNone(extract_date_from_filename("vacation.jpg"))
        self.assertIsNone(extract_date_from_filename("photo_19951231.jpg"))
        self.assertIsNone(extract_date_from_filename("1736202601019.jpg"))

    def test_iso_timezone_parsing(self):
        dt_utc = parse_iso_to_local_naive("2026-07-15T18:30:00.000000Z")
        self.assertIsNotNone(dt_utc)
        self.assertIsNone(dt_utc.tzinfo)
        self.assertEqual(dt_utc.year, 2026)

        dt_offset = parse_iso_to_local_naive("2026-07-15T12:00:00-06:00")
        self.assertIsNotNone(dt_offset)
        self.assertIsNone(dt_offset.tzinfo)

    def test_incremental_sync_preserves_manual_edits_and_prunes_deleted(self):
        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp))
            cfg.ensure_workspace()

            # Create 2 images (one in a subfolder!)
            img1 = cfg.input_dir / "20260110_100000.jpg"
            sub = cfg.input_dir / "vacaciones"
            sub.mkdir()
            img2 = sub / "20260215_153000.jpg"
            Image.new("RGB", (100, 100), (255, 0, 0)).save(img1)
            Image.new("RGB", (100, 100), (0, 255, 0)).save(img2)

            assignments, summary = sync_assignments(cfg)
            self.assertEqual(summary.added_new, 2)
            self.assertIn("2026-01-10", assignments)
            self.assertIn("2026-02-15", assignments)
            # Stored paths must be POSIX relative paths
            self.assertEqual(assignments["2026-02-15"][0]["filepath"], "vacaciones/20260215_153000.jpg")

            # Simulate user manual edit in validator: move img1 to March 5 & exclude img2
            moved_item = assignments["2026-01-10"][0]
            moved_item["manual_date"] = True
            moved_item["source"] = "manual"
            moved_item["date"] = "2026-03-05T10:00:00"
            assignments["2026-03-05"] = [moved_item]
            del assignments["2026-01-10"]
            assignments["2026-02-15"][0]["excluded"] = True
            cfg.assignment_file.write_text(json.dumps(assignments, indent=2), encoding="utf-8")

            # Add a 3rd photo in July and re-scan
            img3 = cfg.input_dir / "20260720_090000.jpg"
            Image.new("RGB", (100, 100), (0, 0, 255)).save(img3)

            merged, summary2 = sync_assignments(cfg)
            self.assertEqual(summary2.added_new, 1)
            self.assertEqual(summary2.preserved_existing, 2)
            self.assertEqual(summary2.affected_months, {7})
            # Manual move & exclusion MUST survive!
            self.assertIn("2026-03-05", merged)
            self.assertNotIn("2026-01-10", merged)
            self.assertTrue(merged["2026-02-15"][0]["excluded"])
            self.assertIn("2026-07-20", merged)

            # Delete img3 and re-scan -> pruned & month 7 affected
            img3.unlink()
            merged2, summary3 = sync_assignments(cfg)
            self.assertEqual(summary3.removed_deleted, 1)
            self.assertEqual(summary3.affected_months, {7})
            self.assertNotIn("2026-07-20", merged2)

    def test_reports_leap_year_and_stats(self):
        with TemporaryDirectory() as tmp:
            cfg_leap = RecapConfig(year=2028, project_root=Path(tmp))
            self.assertEqual(days_in_year(2028), 366)
            self.assertEqual(days_in_year(2026), 365)

            assignments = {
                "2028-02-29": [
                    {"filename": "a.jpg", "type": "image", "source": "file_mtime", "excluded": False},
                    {"filename": "b.mp4", "type": "video", "source": "filename", "excluded": True},
                ]
            }
            rows = generate_csv_rows(assignments, cfg_leap)
            # Header + 365 single-row days + 2 rows on Feb 29 = 368 rows
            self.assertEqual(len(rows), 368)
            stats = compute_stats(assignments, cfg_leap)
            self.assertEqual(stats["days_covered"], 1)
            self.assertEqual(stats["active_clips"], 1)
            self.assertEqual(stats["excluded_clips"], 1)
            self.assertEqual(stats["dubious_dates"], 1)

            visual = generate_visual_report(assignments, cfg_leap)
            self.assertIn("RECAP 2028", visual)
            self.assertIn("Febrero 2028", visual)

    def test_wrong_year_files_are_cached_between_scans(self):
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp))
            cfg.ensure_workspace()
            old_img = cfg.input_dir / "20240501_120000.jpg"
            Image.new("RGB", (32, 32), (10, 10, 10)).save(old_img)

            # First scan inspects old_img and records it in scan_cache.json
            _, s1 = sync_assignments(cfg)
            self.assertEqual(s1.skipped_wrong_year, 1)
            self.assertTrue(cfg.scan_cache_file.exists())

            # Second scan MUST skip old_img via cache without calling get_media_date
            with patch("yearrecap.media.get_media_date", side_effect=AssertionError("Should not re-probe cached wrong-year file!")):
                _, s2 = sync_assignments(cfg)
            self.assertEqual(s2.skipped_wrong_year, 1)


if __name__ == "__main__":
    unittest.main()
