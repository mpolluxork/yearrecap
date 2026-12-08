"""End-to-end tests for the YearRecap Studio Wizard Flask API."""
import base64
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from yearrecap.audio import parse_urls_file
from yearrecap.config import RecapConfig
from yearrecap.web.app import create_app


class TestStudioWizardAPI(unittest.TestCase):
    def test_studio_wizard_endpoints_end_to_end(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RecapConfig(year=2026, project_root=root)
            cfg.ensure_workspace()
            app = create_app(cfg)
            client = app.test_client()

            # 1. Studio HTML & Doctor & Years
            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("YearRecap Studio", r_home.get_data(as_text=True))

            r_doc = client.get("/api/doctor")
            self.assertEqual(r_doc.status_code, 200)
            self.assertIn("cpu_cores", r_doc.get_json())

            r_new_yr = client.post("/api/years", json={"year": 2027})
            self.assertEqual(r_new_yr.status_code, 200)
            self.assertIn(2027, r_new_yr.get_json()["years"])

            # 2. Step 1: Upload photo into whatsapp bucket + auto_scan
            buf = io.BytesIO()
            Image.new("RGB", (64, 64), (50, 100, 150)).save(buf, format="JPEG")
            buf.seek(0)
            r_up = client.post(
                "/api/import/upload",
                data={
                    "year": "2026",
                    "bucket": "whatsapp",
                    "auto_scan": "true",
                    "files": (buf, "IMG-20260412-WA0005.jpg"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(r_up.status_code, 200)
            up_json = r_up.get_json()
            self.assertEqual(up_json["import"]["extracted"], 1)
            self.assertEqual(up_json["stats"]["active_clips"], 1)

            # 3. Step 2: /api/data lists origin 'whatsapp'
            r_data = client.get("/api/data?year=2026")
            self.assertEqual(r_data.status_code, 200)
            self.assertIn("whatsapp", r_data.get_json()["origins"])

            # 4. Step 3: Config save & live Pillow card preview
            r_cfg = client.post(
                "/api/config",
                json={
                    "year": 2026,
                    "config": {
                        "background_mode": "black",
                        "photo_duration": 0.9,
                        "intro_title": "Mi 2026",
                    },
                },
            )
            self.assertEqual(r_cfg.status_code, 200)
            self.assertEqual(r_cfg.get_json()["config"]["intro_title"], "Mi 2026")

            r_prev = client.get("/api/preview/card?year=2026&kind=intro&title=Hola+2026")
            self.assertEqual(r_prev.status_code, 200)
            self.assertEqual(r_prev.mimetype, "image/jpeg")
            r_prev.close()

            # 5. Step 4: Build status reflects 1 clip in April
            r_bs = client.get("/api/build/status?year=2026")
            self.assertEqual(r_bs.status_code, 200)
            april = r_bs.get_json()["months"][3]
            self.assertEqual(april["name"], "Abril")
            self.assertEqual(april["active_clips"], 1)

            # 6. Step 5: Save sparse URLs (only Jan & Jun!) + upload MP3 for June
            r_urls = client.post(
                "/api/audio/urls",
                json={
                    "year": 2026,
                    "urls": {
                        "1": "https://www.youtube.com/watch?v=january123",
                        "6": "https://www.youtube.com/watch?v=june456",
                    },
                },
            )
            self.assertEqual(r_urls.status_code, 200)
            parsed = parse_urls_file(cfg.urls_file)
            self.assertEqual(parsed, {1: "https://www.youtube.com/watch?v=january123", 6: "https://www.youtube.com/watch?v=june456"})

            r_aud_up = client.post(
                "/api/audio/upload",
                data={"year": "2026", "month": "6", "file": (io.BytesIO(b"fake-mp3"), "song.mp3")},
                content_type="multipart/form-data",
            )
            self.assertEqual(r_aud_up.status_code, 200)
            self.assertEqual(r_aud_up.get_json()["filename"], "06.mp3")

            r_ast = client.get("/api/audio/status?year=2026")
            self.assertEqual(r_ast.status_code, 200)
            june_track = r_ast.get_json()["tracks"][5]
            self.assertTrue(june_track["has_file"])
            self.assertEqual(june_track["filename"], "06.mp3")

    def test_pin_protects_all_studio_routes(self):
        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp))
            cfg.ensure_workspace()
            app = create_app(cfg, pin="9988")
            client = app.test_client()

            for endpoint in ("/", "/api/doctor", "/api/years", "/api/config", "/api/build/status", "/api/audio/status"):
                self.assertEqual(client.get(endpoint).status_code, 401, f"{endpoint} must require PIN")

            hdr = {"Authorization": "Basic " + base64.b64encode(b"me:9988").decode()}
            self.assertEqual(client.get("/api/doctor", headers=hdr).status_code, 200)


if __name__ == "__main__":
    unittest.main()
