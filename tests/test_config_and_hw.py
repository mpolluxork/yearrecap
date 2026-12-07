"""Tests for RecapConfig, hardware encoder profiles, and CheckpointManager."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from yearrecap.checkpoint import CheckpointManager
from yearrecap.config import RecapConfig
from yearrecap.hardware import build_encoder_profile, detect_encoder


class TestConfigAndHardware(unittest.TestCase):
    def test_per_year_workspace_and_overrides(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RecapConfig(year=2026, project_root=root)
            cfg.ensure_workspace()
            self.assertEqual(cfg.workspace_dir, (root / "recaps" / "2026").resolve())
            self.assertTrue(cfg.input_dir.is_dir())
            self.assertEqual(cfg.intro_title, "2026")
            self.assertEqual(cfg.outro_title, "Fin de 2026")
            self.assertEqual(cfg.outro_subtitle, "¡Por un gran 2027!")

            # Save config.json with custom background_mode & reload with CLI override
            cfg.background_mode = "black"
            cfg.photo_duration = 1.25
            cfg.save_config_file(overwrite=True)

            loaded = RecapConfig.load(year=2026, project_root=root, overrides={"fps": 60})
            self.assertEqual(loaded.background_mode, "black")
            self.assertEqual(loaded.photo_duration, 1.25)
            self.assertEqual(loaded.fps, 60)

    def test_render_fingerprint_changes_on_visual_edit(self):
        with TemporaryDirectory() as tmp:
            c1 = RecapConfig(year=2026, project_root=Path(tmp), background_mode="blur")
            c2 = RecapConfig(year=2026, project_root=Path(tmp), background_mode="black")
            self.assertNotEqual(c1.render_fingerprint("libx264"), c2.render_fingerprint("libx264"))
            self.assertNotEqual(c1.render_fingerprint("libx264"), c1.render_fingerprint("h264_nvenc"))

    def test_month_fingerprint_tracks_separator_changes_without_busting_clip_cache(self):
        with TemporaryDirectory() as tmp:
            c1 = RecapConfig(year=2026, project_root=Path(tmp), month_separator_duration=1.0, fade_duration=0.3)
            c2 = RecapConfig(year=2026, project_root=Path(tmp), month_separator_duration=2.5, fade_duration=0.3)
            c3 = RecapConfig(year=2026, project_root=Path(tmp), month_separator_show_year=False)
            # Clip cache fingerprint stays identical (don't re-render 400 clips)
            self.assertEqual(c1.render_fingerprint("libx264"), c2.render_fingerprint("libx264"))
            self.assertEqual(c1.render_fingerprint("libx264"), c3.render_fingerprint("libx264"))
            # Month fingerprint changes so monthly videos regenerate with new separators
            self.assertNotEqual(c1.month_fingerprint("libx264"), c2.month_fingerprint("libx264"))
            self.assertNotEqual(c1.month_fingerprint("libx264"), c3.month_fingerprint("libx264"))

    def test_encoder_profiles(self):
        vaapi = build_encoder_profile("h264_vaapi", crf=22, vaapi_device="/dev/dri/renderD128")
        self.assertTrue(vaapi.is_hardware)
        self.assertIn("-vaapi_device", vaapi.pre_input_args)
        self.assertEqual(vaapi.vf_suffix, "format=nv12,hwupload")
        self.assertNotIn("-pix_fmt", vaapi.output_args)

        nvenc = build_encoder_profile("h264_nvenc", crf=20, preset="slow")
        self.assertIn("h264_nvenc", nvenc.output_args)
        self.assertIn("p5", nvenc.output_args)

        # Fallback to CPU when ffmpeg is missing
        with patch("shutil.which", return_value=None):
            enc = detect_encoder(preference="auto")
            self.assertEqual(enc.name, "libx264")
            self.assertFalse(enc.is_hardware)

    def test_checkpoint_migration_and_invalidation(self):
        with TemporaryDirectory() as tmp:
            cp_file = Path(tmp) / "checkpoint.json"
            # Write v1 style checkpoint
            cp_file.write_text(
                json.dumps(
                    {
                        "last_update": "2025-12-31T10:00:00",
                        "steps_completed": {
                            "media_scan": True,
                            "media_assignment": True,
                            "months_processed": [1, 2, 7],
                        },
                        "completed": True,
                    }
                ),
                encoding="utf-8",
            )
            cp = CheckpointManager(cp_file)
            self.assertTrue(cp.is_month_complete(7))
            cp.invalidate_months([7])
            self.assertFalse(cp.is_month_complete(7))
            self.assertTrue(cp.is_month_complete(1))
            self.assertFalse(cp.data["completed"])

            # Fingerprint change invalidates remaining months
            cp.sync_fingerprint("abc123")
            self.assertTrue(cp.is_month_complete(1))
            invalidated = cp.sync_fingerprint("xyz999")
            self.assertTrue(invalidated)
            self.assertFalse(cp.is_month_complete(1))

    def test_cli_init_and_scan(self):
        import recap
        from PIL import Image

        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "2026_ws"
            rc_init = recap.main(["init", "--year", "2026", "--workspace", str(ws)])
            self.assertEqual(rc_init, 0)
            self.assertTrue((ws / "config.json").is_file())
            self.assertTrue((ws / "urls.txt").is_file())
            self.assertTrue((ws / "input").is_dir())

            Image.new("RGB", (64, 64), (100, 150, 200)).save(ws / "input" / "20260615_140000.jpg")
            rc_scan = recap.main(["scan", "--year", "2026", "--workspace", str(ws)])
            self.assertEqual(rc_scan, 0)
            self.assertTrue((ws / "media_assignment.json").is_file())
            self.assertTrue((ws / "report_visual.txt").is_file())
            self.assertTrue((ws / "report_detailed.csv").is_file())


if __name__ == "__main__":
    unittest.main()
