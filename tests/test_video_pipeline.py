"""Tests for the optimized single-pass video pipeline (Pillow + FFmpeg command builders)."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from yearrecap.config import RecapConfig
from yearrecap.hardware import build_encoder_profile
from yearrecap.video import (
    VideoGenerator,
    VideoProbeInfo,
    escape_drawtext_value,
    format_concat_line,
    format_date_caption,
    prepare_photo_canvas,
    render_title_card_image,
)


class TestVideoPipeline(unittest.TestCase):
    def test_photo_canvas_blur_and_black(self):
        with TemporaryDirectory() as tmp:
            vertical = Path(tmp) / "portrait.jpg"
            # Portrait 600x1000 bright blue image
            Image.new("RGB", (600, 1000), (40, 120, 220)).save(vertical)

            blur_canvas = prepare_photo_canvas(vertical, (1920, 1080), background_mode="blur")
            self.assertEqual(blur_canvas.size, (1920, 1080))
            # Left margin should NOT be pure black when blurred
            self.assertGreater(sum(blur_canvas.getpixel((20, 540))), 20)

            black_canvas = prepare_photo_canvas(vertical, (1920, 1080), background_mode="black")
            self.assertEqual(black_canvas.getpixel((20, 540)), (0, 0, 0))

    def test_title_card_rendering(self):
        img = render_title_card_image(
            (1280, 720),
            title="2026",
            subtitle="Un año en recuerdos",
            footer="250 días · 400 recuerdos",
        )
        self.assertEqual(img.size, (1280, 720))
        self.assertEqual(img.mode, "RGB")

    def test_single_pass_commands_and_vaapi_integration(self):
        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp), preserve_video_audio=True)
            enc = build_encoder_profile("h264_vaapi", crf=22)
            gen = VideoGenerator(cfg, encoder=enc)

            # Photo command: single-pass Ken Burns cosine easing + drawtext + silent audio + VAAPI
            photo_cmd = gen.build_photo_command(
                Path(tmp) / "prep.jpg",
                Path(tmp) / "out.mp4",
                duration=1.0,
                date_str="2026-01-07",
                zoom_in=True,
            )
            vf_val = photo_cmd[photo_cmd.index("-vf") + 1]
            self.assertIn("zoompan=", vf_val)
            self.assertIn("cos(PI*", vf_val)
            self.assertIn("drawtext=", vf_val)
            self.assertIn("7 Ene 2026", vf_val)
            self.assertTrue(vf_val.endswith("format=nv12,hwupload"))
            self.assertIn("anullsrc=channel_layout=stereo:sample_rate=48000", " ".join(photo_cmd))
            self.assertIn("-video_track_timescale", photo_cmd)

            # Vertical video with audio -> blur filter_complex + preserved audio fade
            v_probe = VideoProbeInfo(duration=8.0, width=1080, height=1920, has_audio=True)
            v_cmd = gen.build_video_command(
                Path(tmp) / "clip.mp4",
                Path(tmp) / "out_v.mp4",
                start_time=2.0,
                clip_duration=1.5,
                date_str="2026-05-12",
                probe=v_probe,
            )
            fc_val = v_cmd[v_cmd.index("-filter_complex") + 1]
            self.assertIn("boxblur=", fc_val)
            self.assertIn("overlay=", fc_val)
            self.assertIn("afade=t=in", fc_val)
            self.assertIn("[aout]", v_cmd)

            # Landscape 16:9 video without audio -> skips boxblur and injects silent anullsrc
            l_probe = VideoProbeInfo(duration=4.0, width=1920, height=1080, has_audio=False)
            l_cmd = gen.build_video_command(
                Path(tmp) / "land.mp4",
                Path(tmp) / "out_l.mp4",
                start_time=0.5,
                clip_duration=1.5,
                date_str="2026-05-12",
                probe=l_probe,
            )
            fc_land = l_cmd[l_cmd.index("-filter_complex") + 1]
            self.assertNotIn("boxblur=", fc_land)
            self.assertIn("anullsrc=", " ".join(l_cmd))

    def test_cache_keys_do_not_collide_across_extensions_or_dates(self):
        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp))
            gen = VideoGenerator(cfg, encoder=build_encoder_profile("libx264"))
            f_jpg = cfg.input_dir / "IMG_0001.jpg"
            f_mp4 = cfg.input_dir / "IMG_0001.mp4"
            f_jpg.write_bytes(b"same-size-bytes")
            f_mp4.write_bytes(b"same-size-bytes")

            k1 = gen.compute_clip_cache_key({"filepath": "IMG_0001.jpg"}, f_jpg, "2026-01-01")
            k2 = gen.compute_clip_cache_key({"filepath": "IMG_0001.mp4"}, f_mp4, "2026-01-01")
            k3 = gen.compute_clip_cache_key({"filepath": "IMG_0001.jpg"}, f_jpg, "2026-01-02")
            self.assertNotEqual(k1, k2)
            self.assertNotEqual(k1, k3)

    def test_escaping_helpers(self):
        self.assertEqual(format_date_caption("2026-11-03"), "3 Nov 2026")
        self.assertIn(r"\:", escape_drawtext_value("C:/Windows/Fonts/arial.ttf"))
        line = format_concat_line(Path("foo/bar's clip.mp4"))
        self.assertTrue(line.startswith("file '"))
        self.assertIn(r"'\''", line)

    def test_empty_month_removes_stale_video_and_failed_clip_does_not_mark_complete(self):
        import json
        from unittest.mock import patch
        from yearrecap.checkpoint import CheckpointManager

        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp), intro_enabled=False, outro_enabled=False)
            cfg.ensure_workspace()

            # Create a stale video for month 2 (which now has ONLY an excluded clip)
            stale_feb = cfg.month_video_file(2)
            stale_feb.write_bytes(b"stale-feb-video")
            cp = CheckpointManager(cfg.checkpoint_file)
            cp.mark_month_complete(2)

            assignments = {
                "2026-01-10": [
                    {"filepath": "ok.jpg", "filename": "ok.jpg", "type": "image", "date": "2026-01-10T10:00:00", "excluded": False},
                    {"filepath": "bad.jpg", "filename": "bad.jpg", "type": "image", "date": "2026-01-10T11:00:00", "excluded": False},
                ],
                "2026-02-14": [
                    {"filepath": "excl.jpg", "filename": "excl.jpg", "type": "image", "date": "2026-02-14T10:00:00", "excluded": True},
                ],
            }
            cfg.assignment_file.write_text(json.dumps(assignments), encoding="utf-8")
            gen = VideoGenerator(cfg, encoder=build_encoder_profile("libx264"))

            fake_clip = cfg.cache_dir / "fake_clip.mp4"
            fake_clip.write_bytes(b"clip")
            fake_sep = cfg.cache_dir / "fake_sep.mp4"
            fake_sep.write_bytes(b"sep")

            def fake_render_media(item, date_str):
                return fake_clip if item["filename"] == "ok.jpg" else None

            def fake_concat(clips, out_path):
                out_path.write_bytes(b"concat")
                return out_path

            with patch.object(gen, "render_title_card", return_value=fake_sep), \
                 patch.object(gen, "render_media_clip", side_effect=fake_render_media), \
                 patch.object(gen, "concatenate_clips", side_effect=fake_concat):
                gen.build_year()

            # Stale February video MUST be deleted so audio.py won't measure it!
            self.assertFalse(stale_feb.exists())
            cp_after = CheckpointManager(cfg.checkpoint_file)
            self.assertFalse(cp_after.is_month_complete(2))
            # January had 1 failed clip ("bad.jpg"), so it MUST NOT be marked complete!
            self.assertFalse(cp_after.is_month_complete(1))
            self.assertFalse(cp_after.data["completed"])


if __name__ == "__main__":
    unittest.main()
