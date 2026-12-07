"""Tests for the upgraded Flask Web Validator app."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from yearrecap.checkpoint import CheckpointManager
from yearrecap.config import RecapConfig
from yearrecap.web.app import create_app


class TestWebValidatorApp(unittest.TestCase):
    def test_api_data_save_invalidation_and_media_security(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RecapConfig(year=2026, project_root=root)
            cfg.ensure_workspace()

            # Create a valid photo inside input/ and a secret file outside input/
            photo = cfg.input_dir / "20260310_120000.jpg"
            Image.new("RGB", (64, 64), (10, 20, 30)).save(photo)
            secret = root / "secret.txt"
            secret.write_text("do not leak", encoding="utf-8")

            # Seed assignments and checkpoint (months 3 and 4 marked complete)
            initial = {
                "2026-03-10": [
                    {
                        "filepath": "20260310_120000.jpg",
                        "filename": "20260310_120000.jpg",
                        "type": "image",
                        "date": "2026-03-10T12:00:00",
                        "source": "filename",
                        "manual_date": False,
                        "excluded": False,
                        "clip_start": None,
                    }
                ]
            }
            cfg.assignment_file.write_text(json.dumps(initial), encoding="utf-8")
            cp = CheckpointManager(cfg.checkpoint_file)
            cp.mark_month_complete(3)
            cp.mark_month_complete(4)

            app = create_app(cfg)
            client = app.test_client()

            # 1. Index renders with year 2026
            r = client.get("/")
            self.assertEqual(r.status_code, 200)
            self.assertIn("2026", r.get_data(as_text=True))

            # 2. /api/data returns assignments & stats
            r_data = client.get("/api/data")
            self.assertEqual(r_data.status_code, 200)
            payload = r_data.get_json()
            self.assertEqual(payload["year"], 2026)
            self.assertEqual(payload["stats"]["active_clips"], 1)

            # 3. /media serves file inside input_dir, blocks traversal outside input_dir
            r_ok = client.get("/media?path=20260310_120000.jpg")
            self.assertEqual(r_ok.status_code, 200)
            r_ok.close()

            r_forbidden = client.get(f"/media?path={secret}")
            self.assertEqual(r_forbidden.status_code, 403)
            r_traversal = client.get("/media?path=../../../secret.txt")
            self.assertEqual(r_traversal.status_code, 403)

            # 4. /api/save moves item from month 3 to month 5 -> invalidates ONLY month 3 (and 5), keeps month 4!
            updated = {
                "2026-05-01": [
                    {
                        **initial["2026-03-10"][0],
                        "date": "2026-05-01T12:00:00",
                        "manual_date": True,
                        "source": "manual",
                    }
                ]
            }
            r_save = client.post("/api/save", json={"assignments": updated})
            self.assertEqual(r_save.status_code, 200)
            save_json = r_save.get_json()
            self.assertEqual(save_json["changed_months"], [3, 5])
            self.assertEqual(save_json["invalidated_months"], [3])
            self.assertTrue(cfg.assignment_file.with_suffix(".json.bak").exists())

            cp_reloaded = CheckpointManager(cfg.checkpoint_file)
            self.assertFalse(cp_reloaded.is_month_complete(3))
            self.assertTrue(cp_reloaded.is_month_complete(4))

    def test_pin_protection_enforces_basic_auth(self):
        import base64

        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp))
            cfg.ensure_workspace()
            app = create_app(cfg, pin="secret-2026")
            client = app.test_client()

            # No auth -> 401
            self.assertEqual(client.get("/api/data").status_code, 401)

            # Wrong PIN -> 401
            bad_hdr = {"Authorization": "Basic " + base64.b64encode(b"user:wrong").decode()}
            self.assertEqual(client.get("/api/data", headers=bad_hdr).status_code, 401)

            # Correct PIN -> 200
            ok_hdr = {"Authorization": "Basic " + base64.b64encode(b":secret-2026").decode()}
            self.assertEqual(client.get("/api/data", headers=ok_hdr).status_code, 200)


if __name__ == "__main__":
    unittest.main()
