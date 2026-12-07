"""Tests for audio matching, intro/outro crossfade math, and ducking/blend commands."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from yearrecap.audio import (
    build_crossfade_command,
    build_merge_audio_video_command,
    compute_segment_durations,
    find_month_audio_file,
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


if __name__ == "__main__":
    unittest.main()
