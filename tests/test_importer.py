"""Tests for Google Photos ZIP importer, Zip Slip defense, Takeout JSON dates, and SHA-256 deduplication."""
import io
import json
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image
from werkzeug.datastructures import FileStorage

from yearrecap.config import RecapConfig
from yearrecap.importer import (
    import_uploaded_files,
    import_zip_archive,
    sanitize_zip_member,
)
from yearrecap.media import get_google_photos_json_date, get_media_date, sync_assignments


def _jpeg_bytes(color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="JPEG")
    return buf.getvalue()


class TestImporterAndGooglePhotos(unittest.TestCase):
    def test_sanitize_zip_member_blocks_zip_slip_and_junk(self):
        self.assertIsNone(sanitize_zip_member("../../evil.jpg"))
        self.assertIsNone(sanitize_zip_member("/etc/passwd"))
        self.assertIsNone(sanitize_zip_member("C:\\Windows\\evil.jpg"))
        self.assertIsNone(sanitize_zip_member("__MACOSX/Album/._photo.jpg"))
        self.assertIsNone(sanitize_zip_member("Album/.DS_Store"))
        self.assertIsNotNone(sanitize_zip_member("Takeout/Google Fotos/Album/IMG_001.jpg"))

    def test_google_takeout_json_dates_including_numbered_duplicate_quirk(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Modern supplemental-metadata.json
            img1 = root / "photo_no_date.jpg"
            img1.write_bytes(_jpeg_bytes((1, 2, 3)))
            ts1 = int(datetime(2026, 4, 18, 15, 30, 0).timestamp())
            (root / "photo_no_date.jpg.supplemental-metadata.json").write_text(
                json.dumps({"photoTakenTime": {"timestamp": str(ts1)}}), encoding="utf-8"
            )
            dt1, src1 = get_media_date(img1, target_year=2026)
            self.assertEqual(src1, "google_photos_json")
            self.assertEqual((dt1.year, dt1.month, dt1.day), (2026, 4, 18))

            # 2. Classic Google Takeout numbered duplicate: "pic(1).jpg" -> "pic.jpg(1).json"
            img2 = root / "pic(1).jpg"
            img2.write_bytes(_jpeg_bytes((4, 5, 6)))
            ts2 = int(datetime(2026, 9, 3, 20, 0, 0).timestamp())
            (root / "pic.jpg(1).json").write_text(
                json.dumps({"photoTakenTime": {"timestamp": str(ts2)}}), encoding="utf-8"
            )
            dt2 = get_google_photos_json_date(img2)
            self.assertIsNotNone(dt2)
            self.assertEqual((dt2.year, dt2.month, dt2.day), (2026, 9, 3))

    def test_zip_import_with_json_sidecars_and_sha256_dedup(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RecapConfig(year=2026, project_root=root)
            cfg.ensure_workspace()

            img_a = _jpeg_bytes((200, 10, 10))
            img_b = _jpeg_bytes((10, 200, 10))
            ts_a = int(datetime(2026, 7, 4, 14, 0, 0).timestamp())

            zip_path = root / "album_2026.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("Takeout/Google Fotos/Verano/sin_fecha.jpg", img_a)
                zf.writestr(
                    "Takeout/Google Fotos/Verano/sin_fecha.jpg.supplemental-metadata.json",
                    json.dumps({"photoTakenTime": {"timestamp": str(ts_a)}}),
                )
                # Exact duplicate inside same ZIP with different filename!
                zf.writestr("Takeout/Google Fotos/Verano/IMG-20260704-WA0001.jpg", img_a)
                zf.writestr("Takeout/Google Fotos/Verano/20260812_100000.jpg", img_b)
                # Zip Slip attack + macOS junk
                zf.writestr("../../escape.jpg", img_b)
                zf.writestr("__MACOSX/Verano/._sin_fecha.jpg", b"junk")

            res = import_zip_archive(zip_path, cfg, bucket="google_fotos", deduplicate=True)
            self.assertEqual(res.extracted, 2)
            self.assertEqual(res.duplicates_skipped, 1)
            self.assertEqual(res.sidecars_kept, 1)
            self.assertFalse((root / "escape.jpg").exists())

            # Scan should pick up Google Photos JSON date AND tag origin='google_fotos'
            assignments, summary = sync_assignments(cfg)
            self.assertEqual(summary.added_new, 2)
            self.assertIn("2026-07-04", assignments)
            self.assertEqual(assignments["2026-07-04"][0]["source"], "google_photos_json")
            self.assertEqual(assignments["2026-07-04"][0]["origin"], "google_fotos")
            self.assertIn("2026-08-12", assignments)

            # Re-uploading the exact same image via WhatsApp bucket MUST be deduplicated!
            fs = FileStorage(stream=io.BytesIO(img_b), filename="IMG-20260812-WA0099.jpg")
            up_res = import_uploaded_files([fs], cfg, bucket="whatsapp", deduplicate=True)
            self.assertEqual(up_res.extracted, 0)
            self.assertEqual(up_res.duplicates_skipped, 1)


if __name__ == "__main__":
    unittest.main()
