"""Tests for audio matching, intro/outro crossfade math, and ducking/blend commands."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from unittest.mock import MagicMock, patch

from yearrecap.audio import (
    add_audio_to_recap,
    build_crossfade_command,
    build_merge_audio_video_command,
    compute_segment_durations,
    find_month_audio_file,
    has_any_audio_files,
)
from yearrecap.config import RecapConfig


class TestAudioPipeline(unittest.TestCase):
    def test_strict_month_audio_matching(self):
        with TemporaryDirectory() as tmp:
            ad = Path(tmp)
            # Trap file containing "01" in the middle — must NOT match month 1!
            (ad / "track_101.mp3").write_bytes(b"x")
            self.assertIsNone(find_month_audio_file(1, ad))

            # Exact and prefixed matches
            (ad / "01.mp3").write_bytes(b"x")
            (ad / "02_febrero.m4a").write_bytes(b"x")
            (ad / "11 - noviembre.mp3").write_bytes(b"x")
            self.assertEqual(find_month_audio_file(1, ad).name, "01.mp3")
            self.assertEqual(find_month_audio_file(2, ad).name, "02_febrero.m4a")
            self.assertEqual(find_month_audio_file(11, ad).name, "11 - noviembre.mp3")

    def test_segment_durations_with_intro_outro_and_missing_december(self):
        # Months 1, 5, 11 (December missing!)
        plan = compute_segment_durations(
            month_durations={1: 20.0, 5: 30.0, 11: 25.0},
            intro_duration=3.0,
            outro_duration=3.5,
            crossfade=1.5,
        )
        # Month 1 gets +3.0 intro AND +1.5 crossfade
        self.assertEqual(plan[0], (1, 23.0, 24.5))
        # Month 5 gets +1.5 crossfade
        self.assertEqual(plan[1], (5, 30.0, 31.5))
        # Month 11 (last present!) gets +3.5 outro and NO crossfade compensation
        self.assertEqual(plan[2], (11, 28.5, 28.5))

    def test_crossfade_and_ducking_commands(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            segs = [root / "s1.m4a", root / "s2.m4a", root / "s3.m4a"]
            cf_cmd = build_crossfade_command(
                segs, root / "soundtrack.m4a", crossfade=1.5, global_fade=2.0, total_duration_hint=80.0
            )
            fc = cf_cmd[cf_cmd.index("-filter_complex") + 1]
            self.assertEqual(fc.count("acrossfade="), 2)
            self.assertIn("afade=t=in:st=0:d=2.000", fc)
            self.assertIn("afade=t=out:st=78.000:d=2.000", fc)

            cfg = RecapConfig(year=2026, project_root=root, audio_mix_mode="duck", preserve_video_audio=True)
            duck_cmd = build_merge_audio_video_command(
                root / "v.mp4", root / "soundtrack.m4a", root / "out.mp4", cfg, has_original_audio=True
            )
            duck_fc = duck_cmd[duck_cmd.index("-filter_complex") + 1]
            self.assertIn("sidechaincompress=", duck_fc)
            self.assertIn("normalize=0", duck_fc)
            self.assertIn("-c:v", duck_cmd)
            self.assertIn("copy", duck_cmd)

            # Fallback to music_only when video has no audio stream
            no_orig_cmd = build_merge_audio_video_command(
                root / "v.mp4", root / "soundtrack.m4a", root / "out.mp4", cfg, has_original_audio=False
            )
            self.assertNotIn("-filter_complex", no_orig_cmd)
            self.assertIn("1:a:0", no_orig_cmd)

    def test_has_any_audio_files_ignores_non_audio(self):
        with TemporaryDirectory() as tmp:
            ad = Path(tmp)
            (ad / ".gitkeep").write_text("", encoding="utf-8")
            (ad / "notas.txt").write_text("hola", encoding="utf-8")
            self.assertFalse(has_any_audio_files(ad))
            (ad / "01.mp3").write_bytes(b"mp3")
            self.assertTrue(has_any_audio_files(ad))

    def test_missing_month_audio_inserts_silence_to_preserve_sync(self):
        with TemporaryDirectory() as tmp:
            cfg = RecapConfig(year=2026, project_root=Path(tmp), intro_enabled=False, outro_enabled=False)
            cfg.ensure_workspace()
            cfg.final_video_file.write_bytes(b"video")
            # Videos exist for months 1, 5, 6; audio exists ONLY for 1 and 6 (month 5 missing!)
            for m in (1, 5, 6):
                cfg.month_video_file(m).write_bytes(b"mv")
            (cfg.audio_dir / "01.mp3").write_bytes(b"a1")
            (cfg.audio_dir / "06.mp3").write_bytes(b"a6")

            silent_calls = []
            extracted_calls = []

            def fake_extract(inp, out, dur, **kw):
                extracted_calls.append((inp.name, out.name, dur))
                out.write_bytes(b"seg")

            def fake_silent(out, dur, **kw):
                silent_calls.append((out.name, dur))
                out.write_bytes(b"sil")

            def fake_run(cmd, **kw):
                # Touch the output path (last arg) so os.replace succeeds
                Path(cmd[-1]).write_bytes(b"ok")
                m = MagicMock()
                m.returncode = 0
                m.stderr = ""
                return m

            with patch("yearrecap.audio.probe_media_duration", return_value=20.0), \
                 patch("yearrecap.audio.video_has_audio_stream", return_value=True), \
                 patch("yearrecap.audio.extract_audio_segment", side_effect=fake_extract), \
                 patch("yearrecap.audio.generate_silent_audio_segment", side_effect=fake_silent), \
                 patch("subprocess.run", side_effect=fake_run):
                add_audio_to_recap(cfg)

            self.assertEqual([x[0] for x in extracted_calls], ["01.mp3", "06.mp3"])
            self.assertEqual(len(silent_calls), 1)
            self.assertEqual(silent_calls[0][0], "seg_05.m4a")
            self.assertAlmostEqual(silent_calls[0][1], 20.0 + cfg.audio_crossfade)


if __name__ == "__main__":
    unittest.main()
