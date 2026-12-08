"""
Optimized single-pass, parallel video generation pipeline for YearRecap v2.

Key upgrades over v1:
- Single-pass rendering per clip (blur/letterbox + Ken Burns + date caption + uniform audio).
- Content + settings hashed cache (zero filename collisions, auto-invalidation on edits).
- Smooth oversampled Ken Burns with real cosine ease_in_out.
- Optional blurred background for vertical smartphone media.
- Intro, month separators, and Outro title cards with subtle dark gradients.
- Parallel clip rendering via ThreadPoolExecutor (FFmpeg subprocesses run concurrently).
- Lossless `-c copy` concatenation for monthly and annual videos (with re-encode fallback).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from .checkpoint import CheckpointManager
from .config import (
    MONTH_NAMES,
    MONTH_NAMES_SHORT,
    RecapConfig,
    find_system_font,
    format_duration,
)
from .hardware import EncoderProfile, detect_encoder
from .jobs import JobCancelledError
from .media import load_assignments, resolve_media_path
from .reports import compute_stats

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass


# --- FFmpeg escaping & probing utilities ---

def escape_drawtext_value(text: str) -> str:
    """Escape special characters for FFmpeg drawtext filter values."""
    return (
        text.replace("\\", "/")
        .replace(":", r"\:")
        .replace("'", r"\'")
        .replace("%", r"\%")
    )


def format_concat_line(path: Path) -> str:
    """Format a safe, cross-platform FFmpeg concat demuxer line."""
    posix = path.resolve().as_posix().replace("'", r"'\''")
    return f"file '{posix}'\n"


def format_date_caption(date_str: str) -> str:
    """Format 'YYYY-MM-DD' into Spanish caption like '7 Ene 2026'."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{dt.day} {MONTH_NAMES_SHORT[dt.month - 1]} {dt.year}"


@dataclass
class VideoProbeInfo:
    duration: float
    width: int
    height: int
    has_audio: bool

    @property
    def aspect_ratio(self) -> float:
        return (self.width / self.height) if self.height > 0 else (16.0 / 9.0)


@dataclass
class MonthBuildResult:
    """Result of building a single month, tracking partial failures for safe retry."""

    path: Optional[Path]
    total_clips: int
    failed_files: List[str]


def probe_video(filepath: Path, ffprobe_bin: str = "ffprobe") -> VideoProbeInfo:
    """Inspect video duration, display dimensions (respecting rotation), and audio presence."""
    cmd = [
        ffprobe_bin,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(filepath),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=20)
    data = json.loads(res.stdout)

    duration = float(data.get("format", {}).get("duration", 0.0) or 0.0)
    width, height = 1920, 1080
    has_audio = False

    for stream in data.get("streams", []):
        ctype = stream.get("codec_type")
        if ctype == "video":
            w = int(stream.get("width", 1920) or 1920)
            h = int(stream.get("height", 1080) or 1080)
            rotation = 0
            tags_rot = stream.get("tags", {}).get("rotate")
            if tags_rot is not None:
                try:
                    rotation = int(float(tags_rot))
                except ValueError:
                    rotation = 0
            for sd in stream.get("side_data_list", []):
                if "rotation" in sd:
                    try:
                        rotation = int(float(sd["rotation"]))
                    except ValueError:
                        pass
            if abs(rotation) % 180 == 90:
                w, h = h, w
            width, height = w, h
            if duration <= 0 and stream.get("duration"):
                duration = float(stream["duration"])
        elif ctype == "audio":
            has_audio = True

    return VideoProbeInfo(duration=duration, width=width, height=height, has_audio=has_audio)


# --- Image preparation (Pillow) ---

def _load_rgb_image(filepath: Path) -> Image.Image:
    """Open image (including HEIC), apply EXIF orientation, and convert cleanly to RGB."""
    with Image.open(filepath) as raw:
        img = ImageOps.exif_transpose(raw)
        if img.mode in ("RGBA", "LA", "P"):
            if img.mode == "P":
                img = img.convert("RGBA")
            bg = Image.new("RGB", img.size, (0, 0, 0))
            mask = img.split()[-1] if img.mode in ("RGBA", "LA") else None
            bg.paste(img, mask=mask)
            return bg
        if img.mode != "RGB":
            return img.convert("RGB")
        return img.copy()


def prepare_photo_canvas(
    filepath: Path,
    canvas_size: Tuple[int, int],
    background_mode: str = "blur",
    blur_radius: int = 35,
    blur_brightness: float = 0.55,
) -> Image.Image:
    """
    Build a 16:9 canvas for a photo using either a darkened Gaussian-blurred
    background (for vertical/non-16:9 photos) or classic black letterboxing.
    """
    target_w, target_h = canvas_size
    target_ratio = target_w / target_h
    img = _load_rgb_image(filepath)
    img_ratio = img.width / max(1, img.height)

    # Fit foreground inside canvas
    if img_ratio > target_ratio:
        fg_w = target_w
        fg_h = max(1, int(round(target_w / img_ratio)))
    else:
        fg_h = target_h
        fg_w = max(1, int(round(target_h * img_ratio)))

    fg = img.resize((fg_w, fg_h), Image.Resampling.LANCZOS)
    needs_bg = abs(img_ratio - target_ratio) > 0.03

    if background_mode == "blur" and needs_bg:
        # Scale to cover canvas, center-crop, blur, and darken subtly
        if img_ratio > target_ratio:
            bg_h = target_h
            bg_w = max(target_w, int(round(target_h * img_ratio)))
        else:
            bg_w = target_w
            bg_h = max(target_h, int(round(target_w / img_ratio)))

        # Downscale before heavy Gaussian blur for speed, then upscale cleanly
        blur_scale = 0.25
        small_w = max(64, int(bg_w * blur_scale))
        small_h = max(64, int(bg_h * blur_scale))
        bg = img.resize((small_w, small_h), Image.Resampling.BILINEAR)
        crop_w = max(32, int(target_w * blur_scale))
        crop_h = max(32, int(target_h * blur_scale))
        left = max(0, (small_w - crop_w) // 2)
        top = max(0, (small_h - crop_h) // 2)
        bg = bg.crop((left, top, left + crop_w, top + crop_h))
        effective_radius = max(4, int(blur_radius * blur_scale * (target_w / 1920.0)))
        bg = bg.filter(ImageFilter.GaussianBlur(radius=effective_radius))
        bg = ImageEnhance.Brightness(bg).enhance(blur_brightness)
        canvas = bg.resize((target_w, target_h), Image.Resampling.BICUBIC)
    else:
        canvas = Image.new("RGB", (target_w, target_h), (0, 0, 0))

    x_off = (target_w - fg_w) // 2
    y_off = (target_h - fg_h) // 2
    canvas.paste(fg, (x_off, y_off))
    return canvas


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_path = find_system_font(bold=bold)
    if font_path:
        try:
            return ImageFont.truetype(font_path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def render_title_card_image(
    size: Tuple[int, int],
    title: str,
    subtitle: str = "",
    footer: str = "",
    title_size: int = 96,
    subtitle_size: int = 38,
    accent_line: bool = True,
) -> Image.Image:
    """Create a sleek dark-gradient title card for Intro, Month Separators, and Outro."""
    w, h = size
    # Subtle vertical dark gradient (#101218 -> #050608)
    img = Image.new("RGB", (w, h), (8, 10, 14))
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = abs((y / max(1, h - 1)) - 0.5) * 2.0  # 0 at center, 1 at top/bottom
        v = int(round(20 * (1.0 - t) + 5 * t))
        draw.line([(0, y), (w, y)], fill=(v, v + 2, v + 6))

    title_font = _load_font(title_size, bold=True)
    sub_font = _load_font(subtitle_size, bold=False)
    foot_font = _load_font(max(22, int(subtitle_size * 0.72)), bold=False)

    t_bbox = draw.textbbox((0, 0), title, font=title_font)
    t_w, t_h = t_bbox[2] - t_bbox[0], t_bbox[3] - t_bbox[1]

    s_w = s_h = 0
    if subtitle:
        s_bbox = draw.textbbox((0, 0), subtitle, font=sub_font)
        s_w, s_h = s_bbox[2] - s_bbox[0], s_bbox[3] - s_bbox[1]

    f_w = f_h = 0
    if footer:
        f_bbox = draw.textbbox((0, 0), footer, font=foot_font)
        f_w, f_h = f_bbox[2] - f_bbox[0], f_bbox[3] - f_bbox[1]

    gap = 28
    total_h = t_h + (gap + s_h if subtitle else 0) + (gap + f_h if footer else 0)
    cur_y = (h - total_h) // 2

    draw.text(((w - t_w) // 2, cur_y - t_bbox[1]), title, fill=(248, 250, 252), font=title_font)
    cur_y += t_h

    if accent_line:
        line_w = min(220, max(90, t_w // 2))
        line_y = cur_y + gap // 2
        draw.line(
            [((w - line_w) // 2, line_y), ((w + line_w) // 2, line_y)],
            fill=(148, 163, 184),
            width=3,
        )

    if subtitle:
        cur_y += gap
        draw.text(((w - s_w) // 2, cur_y - s_bbox[1]), subtitle, fill=(203, 213, 225), font=sub_font)
        cur_y += s_h

    if footer:
        cur_y += gap
        draw.text(((w - f_w) // 2, cur_y - f_bbox[1]), footer, fill=(148, 163, 184), font=foot_font)

    return img


# --- Core VideoGenerator ---

class VideoGenerator:
    """Single-pass, parallel video generator with hardware acceleration and lossless concat."""

    def __init__(
        self,
        config: RecapConfig,
        encoder: Optional[EncoderProfile] = None,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.config = config
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.config.ensure_workspace()

        self.encoder = encoder or detect_encoder(
            preference=config.video_encoder,
            crf=config.crf,
            preset=config.preset,
            pixel_format=config.pixel_format,
            vaapi_device=config.vaapi_device,
            ffmpeg_bin=ffmpeg_bin,
        )
        self.fingerprint = config.render_fingerprint(self.encoder.name)
        self.month_fingerprint = config.month_fingerprint(self.encoder.name)
        self.caption_font = find_system_font(bold=False)

    # --- Filter & command builders (pure, testable) ---

    def build_drawtext_filter(self, date_str: Optional[str]) -> str:
        """Return FFmpeg drawtext filter fragment, or empty string if disabled."""
        if not self.config.date_caption_enabled or not date_str:
            return ""
        caption_text = escape_drawtext_value(format_date_caption(date_str))
        margin = self.config.date_caption_margin
        pos = self.config.date_caption_position

        if pos == "top_left":
            x, y = str(margin), str(margin)
        elif pos == "top_right":
            x, y = f"w-text_w-{margin}", str(margin)
        elif pos == "bottom_left":
            x, y = str(margin), f"h-text_h-{margin}"
        else:
            x, y = f"w-text_w-{margin}", f"h-text_h-{margin}"

        parts = []
        if self.caption_font:
            parts.append(f"fontfile='{escape_drawtext_value(self.caption_font)}'")
        parts.extend(
            [
                f"text='{caption_text}'",
                f"fontsize={self.config.date_caption_font_size}",
                f"fontcolor={self.config.date_caption_font_color}",
                f"x={x}",
                f"y={y}",
                "shadowcolor=black@0.85",
                "shadowx=2",
                "shadowy=2",
            ]
        )
        return "drawtext=" + ":".join(parts)

    def build_ken_burns_filter(self, duration: float, zoom_in: bool) -> str:
        """Build smooth Ken Burns zoompan filter with cosine ease_in_out or linear easing."""
        frames = max(2, int(round(duration * self.config.fps)))
        denom = max(1, frames - 1)
        z0 = self.config.ken_burns_zoom_min
        z1 = self.config.ken_burns_zoom_max
        if not zoom_in:
            z0, z1 = z1, z0
        dz = z1 - z0

        if self.config.ken_burns_easing == "ease_in_out":
            z_expr = f"max(1.0,{z0:.4f}+({dz:.4f})*(1-cos(PI*min(1,on/{denom})))/2)"
        else:
            z_expr = f"max(1.0,{z0:.4f}+({dz:.4f})*min(1,on/{denom}))"

        return (
            f"zoompan=z='{z_expr}':"
            f"d={frames}:"
            f"x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)':"
            f"s={self.config.width}x{self.config.height}:"
            f"fps={self.config.fps}"
        )

    def _uniform_audio_args(self) -> List[str]:
        return [
            "-c:a", "aac",
            "-ar", str(self.config.audio_sample_rate),
            "-ac", str(self.config.audio_channels),
            "-b:a", self.config.audio_bitrate,
        ]

    def _anullsrc_input(self, duration: float) -> List[str]:
        layout = "stereo" if self.config.audio_channels == 2 else "mono"
        return [
            "-f", "lavfi",
            "-t", f"{duration:.3f}",
            "-i", f"anullsrc=channel_layout={layout}:sample_rate={self.config.audio_sample_rate}",
        ]

    def build_photo_command(
        self,
        prepared_jpg: Path,
        output_path: Path,
        duration: float,
        date_str: Optional[str],
        zoom_in: bool,
    ) -> List[str]:
        """Build single-pass FFmpeg command for a photo (Ken Burns + caption + silent audio)."""
        vf_parts: List[str] = []
        if self.config.ken_burns_enabled:
            input_args = ["-i", str(prepared_jpg)]
            vf_parts.append(self.build_ken_burns_filter(duration, zoom_in))
            vf_parts.append("setsar=1")
        else:
            input_args = [
                "-loop", "1",
                "-framerate", str(self.config.fps),
                "-t", f"{duration:.3f}",
                "-i", str(prepared_jpg),
            ]
            vf_parts.append(f"scale={self.config.width}:{self.config.height},setsar=1,fps={self.config.fps}")

        dt = self.build_drawtext_filter(date_str)
        if dt:
            vf_parts.append(dt)
        if self.encoder.vf_suffix:
            vf_parts.append(self.encoder.vf_suffix)

        return [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            *self.encoder.pre_input_args,
            *input_args,
            *self._anullsrc_input(duration),
            "-vf", ",".join(vf_parts),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-t", f"{duration:.3f}",
            "-r", str(self.config.fps),
            "-video_track_timescale", "90000",
            *self.encoder.output_args,
            *self._uniform_audio_args(),
            "-shortest",
            "-y",
            str(output_path),
        ]

    def build_video_command(
        self,
        input_path: Path,
        output_path: Path,
        start_time: float,
        clip_duration: float,
        date_str: Optional[str],
        probe: VideoProbeInfo,
    ) -> List[str]:
        """Build single-pass FFmpeg command for a video clip (blur/pad + caption + audio)."""
        w, h, fps = self.config.width, self.config.height, self.config.fps
        target_ratio = w / h
        needs_blur = (
            self.config.background_mode == "blur"
            and abs(probe.aspect_ratio - target_ratio) > 0.03
        )

        post_filters: List[str] = ["setsar=1"]
        dt = self.build_drawtext_filter(date_str)
        if dt:
            post_filters.append(dt)
        if self.encoder.vf_suffix:
            post_filters.append(self.encoder.vf_suffix)
        post_chain = ",".join(post_filters)

        if needs_blur:
            eq_b = round((self.config.blur_brightness - 1.0) * 0.4, 3)
            v_graph = (
                f"[0:v]fps={fps},split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},boxblur=25:5,eq=brightness={eq_b}[bg_b];"
                f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fg_s];"
                f"[bg_b][fg_s]overlay=(W-w)/2:(H-h)/2,{post_chain}[vout]"
            )
        else:
            v_graph = (
                f"[0:v]fps={fps},"
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"{post_chain}[vout]"
            )

        keep_audio = self.config.preserve_video_audio and probe.has_audio
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            *self.encoder.pre_input_args,
            "-ss", f"{start_time:.3f}",
            "-t", f"{clip_duration:.3f}",
            "-i", str(input_path),
        ]

        if keep_audio:
            fade_d = min(0.05, clip_duration / 4.0)
            fade_out_st = max(0.0, clip_duration - fade_d)
            a_graph = (
                f"[0:a]aresample={self.config.audio_sample_rate},"
                f"aformat=channel_layouts=stereo,"
                f"volume={self.config.video_audio_volume},"
                f"afade=t=in:st=0:d={fade_d:.3f},"
                f"afade=t=out:st={fade_out_st:.3f}:d={fade_d:.3f}[aout]"
            )
            filter_complex = f"{v_graph};{a_graph}"
            cmd.extend(["-filter_complex", filter_complex, "-map", "[vout]", "-map", "[aout]"])
        else:
            cmd.extend(self._anullsrc_input(clip_duration))
            cmd.extend(["-filter_complex", v_graph, "-map", "[vout]", "-map", "1:a:0"])

        cmd.extend(
            [
                "-t", f"{clip_duration:.3f}",
                "-r", str(fps),
                "-video_track_timescale", "90000",
                *self.encoder.output_args,
                *self._uniform_audio_args(),
                "-shortest",
                "-y",
                str(output_path),
            ]
        )
        return cmd

    def build_gif_command(
        self,
        input_path: Path,
        output_path: Path,
        date_str: Optional[str],
    ) -> List[str]:
        """Build single-pass FFmpeg command for an animated GIF."""
        w, h, fps = self.config.width, self.config.height, self.config.fps
        dur = self.config.gif_max_duration

        post_filters: List[str] = ["setsar=1"]
        dt = self.build_drawtext_filter(date_str)
        if dt:
            post_filters.append(dt)
        if self.encoder.vf_suffix:
            post_filters.append(self.encoder.vf_suffix)
        post_chain = ",".join(post_filters)

        if self.config.background_mode == "blur":
            eq_b = round((self.config.blur_brightness - 1.0) * 0.4, 3)
            v_graph = (
                f"[0:v]fps={fps},split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},boxblur=25:5,eq=brightness={eq_b}[bg_b];"
                f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fg_s];"
                f"[bg_b][fg_s]overlay=(W-w)/2:(H-h)/2,{post_chain}[vout]"
            )
        else:
            v_graph = (
                f"[0:v]fps={fps},"
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"{post_chain}[vout]"
            )

        return [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            *self.encoder.pre_input_args,
            "-ignore_loop", "0",
            "-t", f"{dur:.3f}",
            "-i", str(input_path),
            *self._anullsrc_input(dur),
            "-filter_complex", v_graph,
            "-map", "[vout]",
            "-map", "1:a:0",
            "-t", f"{dur:.3f}",
            "-r", str(fps),
            "-video_track_timescale", "90000",
            *self.encoder.output_args,
            *self._uniform_audio_args(),
            "-shortest",
            "-y",
            str(output_path),
        ]

    def build_title_card_command(
        self,
        card_jpg: Path,
        output_path: Path,
        duration: float,
        fade_in: float,
        fade_out: float,
    ) -> List[str]:
        """Build FFmpeg command for a title card with fade in/out and silent audio."""
        fade_out_start = max(0.0, duration - fade_out)
        vf_parts = [
            f"fps={self.config.fps}",
            "setsar=1",
            f"fade=t=in:st=0:d={fade_in:.3f}",
            f"fade=t=out:st={fade_out_start:.3f}:d={fade_out:.3f}",
        ]
        if self.encoder.vf_suffix:
            vf_parts.append(self.encoder.vf_suffix)

        return [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            *self.encoder.pre_input_args,
            "-loop", "1",
            "-framerate", str(self.config.fps),
            "-t", f"{duration:.3f}",
            "-i", str(card_jpg),
            *self._anullsrc_input(duration),
            "-vf", ",".join(vf_parts),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-t", f"{duration:.3f}",
            "-r", str(self.config.fps),
            "-video_track_timescale", "90000",
            *self.encoder.output_args,
            *self._uniform_audio_args(),
            "-shortest",
            "-y",
            str(output_path),
        ]

    # --- Cache key & execution helpers ---

    def compute_clip_cache_key(self, item: Dict[str, Any], abs_path: Path, date_str: str) -> str:
        """Unique content + config cache key (prevents extension collisions & stale clips)."""
        stat = abs_path.stat()
        key_payload = (
            f"{self.fingerprint}|{item.get('filepath')}|{stat.st_size}|{stat.st_mtime_ns}|"
            f"{date_str}|{item.get('clip_start')}"
        )
        return hashlib.sha1(key_payload.encode("utf-8")).hexdigest()[:16]

    def _run_ffmpeg(
        self,
        cmd: List[str],
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if cancel_event is None:
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"FFmpeg error ({res.returncode}): {res.stderr.strip()[:600]}")
            return

        if cancel_event.is_set():
            raise JobCancelledError("Cancelado antes de ejecutar FFmpeg.")

        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        stderr_chunks: List[str] = []

        def _drain() -> None:
            if proc.stderr:
                stderr_chunks.append(proc.stderr.read())

        t = threading.Thread(target=_drain, daemon=True)
        t.start()
        try:
            while proc.poll() is None:
                if cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise JobCancelledError("FFmpeg cancelado por el usuario.")
                time.sleep(0.15)
        finally:
            t.join(timeout=2)

        if proc.returncode != 0:
            err_txt = "".join(stderr_chunks).strip()[:600]
            raise RuntimeError(f"FFmpeg error ({proc.returncode}): {err_txt}")

    def _choose_video_start(
        self,
        relpath: str,
        video_duration: float,
        target_duration: float,
        explicit_start: Optional[float],
    ) -> Tuple[float, float]:
        if video_duration <= target_duration:
            return 0.0, max(0.2, video_duration)

        max_start = max(0.0, video_duration - target_duration)
        if explicit_start is not None:
            start = max(0.0, min(float(explicit_start), max_start))
            return start, target_duration

        # Deterministic selection based on seed + relpath; skip tiny 0.3s edge wobble when long enough
        seed_int = int(hashlib.sha1(f"{self.config.random_seed}:{relpath}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed_int)
        margin = 0.3 if max_start > 1.0 else 0.0
        start = rng.uniform(margin, max(margin, max_start - margin))
        return start, target_duration

    def render_media_clip(
        self,
        item: Dict[str, Any],
        date_str: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[Path]:
        """Render (or retrieve from cache) a single media clip."""
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Cancelado")
        abs_path = resolve_media_path(item["filepath"], self.config.input_dir)
        if not abs_path.exists():
            logging.warning(f"Archivo no encontrado, omitiendo: {abs_path}")
            return None

        cache_key = self.compute_clip_cache_key(item, abs_path, date_str)
        cached_path = self.config.cache_dir / f"clip_{cache_key}.mp4"
        if cached_path.exists() and cached_path.stat().st_size > 0:
            return cached_path

        mtype = item.get("type", "image")
        tmp_out = self.config.temp_dir / f"clip_{cache_key}.tmp.mp4"

        try:
            if mtype == "image":
                if self.config.ken_burns_enabled:
                    os_factor = max(1.0, self.config.ken_burns_oversample)
                    cw = int(round(self.config.width * os_factor)) // 2 * 2
                    ch = int(round(self.config.height * os_factor)) // 2 * 2
                else:
                    cw, ch = self.config.width, self.config.height

                canvas = prepare_photo_canvas(
                    abs_path,
                    (cw, ch),
                    background_mode=self.config.background_mode,
                    blur_radius=self.config.blur_radius,
                    blur_brightness=self.config.blur_brightness,
                )
                tmp_jpg = self.config.temp_dir / f"prep_{cache_key}.jpg"
                canvas.save(tmp_jpg, "JPEG", quality=95)
                try:
                    zoom_in = (int(cache_key[:2], 16) % 2) == 0
                    cmd = self.build_photo_command(
                        tmp_jpg, tmp_out, self.config.photo_duration, date_str, zoom_in
                    )
                    self._run_ffmpeg(cmd, cancel_event=cancel_event)
                finally:
                    if tmp_jpg.exists():
                        tmp_jpg.unlink()

            elif mtype == "video":
                probe = probe_video(abs_path, self.ffprobe_bin)
                start, clip_dur = self._choose_video_start(
                    item["filepath"],
                    probe.duration,
                    self.config.video_duration,
                    item.get("clip_start"),
                )
                cmd = self.build_video_command(abs_path, tmp_out, start, clip_dur, date_str, probe)
                self._run_ffmpeg(cmd, cancel_event=cancel_event)

            elif mtype == "gif":
                cmd = self.build_gif_command(abs_path, tmp_out, date_str)
                self._run_ffmpeg(cmd, cancel_event=cancel_event)

            else:
                logging.warning(f"Tipo de archivo no soportado: {abs_path.name}")
                return None

            os.replace(tmp_out, cached_path)
            return cached_path

        except JobCancelledError:
            if tmp_out.exists():
                tmp_out.unlink()
            raise
        except Exception as exc:
            logging.error(f"❌ Error procesando {abs_path.name}: {exc}")
            if tmp_out.exists():
                tmp_out.unlink()
            return None

    def render_title_card(
        self,
        cache_name: str,
        title: str,
        subtitle: str,
        duration: float,
        footer: str = "",
        title_size: int = 96,
        fade_in: Optional[float] = None,
        fade_out: Optional[float] = None,
    ) -> Path:
        """Render (or reuse cached) Intro, Month Separator, or Outro clip."""
        key = hashlib.sha1(
            f"{self.fingerprint}|{cache_name}|{title}|{subtitle}|{footer}|{duration}|{title_size}".encode()
        ).hexdigest()[:12]
        out_path = self.config.cache_dir / f"{cache_name}_{key}.mp4"
        if out_path.exists() and out_path.stat().st_size > 0:
            return out_path

        fi = self.config.fade_duration if fade_in is None else fade_in
        fo = self.config.fade_duration if fade_out is None else fade_out

        img = render_title_card_image(
            (self.config.width, self.config.height),
            title=title,
            subtitle=subtitle,
            footer=footer,
            title_size=title_size,
        )
        tmp_jpg = self.config.temp_dir / f"{cache_name}_{key}.jpg"
        tmp_mp4 = self.config.temp_dir / f"{cache_name}_{key}.tmp.mp4"
        img.save(tmp_jpg, "JPEG", quality=95)
        try:
            cmd = self.build_title_card_command(tmp_jpg, tmp_mp4, duration, fi, fo)
            self._run_ffmpeg(cmd)
            os.replace(tmp_mp4, out_path)
        finally:
            if tmp_jpg.exists():
                tmp_jpg.unlink()
            if tmp_mp4.exists():
                tmp_mp4.unlink()
        return out_path

    def concatenate_clips(self, clip_paths: List[Path], output_path: Path) -> Path:
        """
        Concatenate uniform clips using lossless `-c copy` (instant, zero quality loss).
        Automatically falls back to re-encoding if stream copy fails.
        """
        if not clip_paths:
            raise ValueError("No hay clips para concatenar.")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        concat_list = self.config.temp_dir / f"concat_{output_path.stem}.txt"
        with open(concat_list, "w", encoding="utf-8") as f:
            for clip in clip_paths:
                f.write(format_concat_line(clip))

        tmp_out = output_path.with_suffix(".tmp.mp4")
        copy_cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_list),
            "-c", "copy",
            "-movflags", "+faststart",
            "-y",
            str(tmp_out),
        ]

        try:
            self._run_ffmpeg(copy_cmd)
            os.replace(tmp_out, output_path)
            return output_path
        except Exception as exc:
            logging.warning(f"⚠️ Concat `-c copy` falló ({exc}); re-codificando como respaldo...")
            if tmp_out.exists():
                tmp_out.unlink()

            reencode_cmd = [
                self.ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "error",
                *self.encoder.pre_input_args,
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_list),
            ]
            if self.encoder.vf_suffix:
                reencode_cmd.extend(["-vf", self.encoder.vf_suffix])
            reencode_cmd.extend(
                [
                    "-r", str(self.config.fps),
                    "-video_track_timescale", "90000",
                    *self.encoder.output_args,
                    *self._uniform_audio_args(),
                    "-movflags", "+faststart",
                    "-y",
                    str(tmp_out),
                ]
            )
            self._run_ffmpeg(reencode_cmd)
            os.replace(tmp_out, output_path)
            return output_path
        finally:
            if concat_list.exists():
                concat_list.unlink()

    # --- High-level month & full-year orchestration ---

    def _active_tasks_for_month(
        self,
        month: int,
        assignments: Dict[str, List[Dict[str, Any]]],
    ) -> List[Tuple[int, str, Dict[str, Any]]]:
        prefix = f"{self.config.year}-{month:02d}-"
        month_dates = sorted(d for d in assignments.keys() if d.startswith(prefix))
        tasks: List[Tuple[int, str, Dict[str, Any]]] = []
        seq = 0
        for date_str in month_dates:
            for item in assignments[date_str]:
                if item.get("excluded"):
                    continue
                tasks.append((seq, date_str, item))
                seq += 1
        return tasks

    def build_month(
        self,
        month: int,
        assignments: Dict[str, List[Dict[str, Any]]],
        progress_cb: Optional[Callable[[int, str, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_range: Tuple[int, int] = (0, 100),
    ) -> MonthBuildResult:
        """Render all active clips for a month in parallel and concatenate into month_XX.mp4."""
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Cancelado")

        tasks = self._active_tasks_for_month(month, assignments)
        month_out = self.config.month_video_file(month)

        if not tasks:
            if month_out.exists():
                month_out.unlink()
                logging.info(f"🗑️  Eliminado video obsoleto de mes vacío: {month_out.name}")
            logging.info(f"⏭️  {MONTH_NAMES[month - 1]}: sin clips activos, omitiendo.")
            return MonthBuildResult(path=None, total_clips=0, failed_files=[])

        m_name = MONTH_NAMES[month - 1]
        p_start, p_end = progress_range
        if progress_cb:
            progress_cb(p_start, f"Procesando {m_name}", f"0/{len(tasks)} clips ({self.encoder.name})")

        logging.info(
            f"\n{'=' * 60}\n📅 {m_name} {self.config.year} — {len(tasks)} clips "
            f"(workers={self.config.effective_workers()}, encoder={self.encoder.name})\n{'=' * 60}"
        )

        # Month separator card
        sep_subtitle = str(self.config.year) if self.config.month_separator_show_year else ""
        separator_clip = self.render_title_card(
            cache_name=f"sep_{month:02d}",
            title=m_name,
            subtitle=sep_subtitle,
            duration=self.config.month_separator_duration,
            title_size=self.config.month_separator_font_size,
        )

        # Parallel clip rendering
        rendered: Dict[int, Path] = {}
        failed_files: List[str] = []
        workers = self.config.effective_workers()
        completed = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    self.render_media_clip,
                    item,
                    date_str,
                    *([] if cancel_event is None else [cancel_event]),
                ): (idx, item["filename"])
                for idx, date_str, item in tasks
            }
            for fut in as_completed(future_map):
                idx, fname = future_map[fut]
                completed += 1
                clip_path = fut.result()
                if clip_path:
                    rendered[idx] = clip_path
                else:
                    failed_files.append(fname)
                if progress_cb and (completed % 3 == 0 or completed == len(tasks)):
                    pct = p_start + int((completed / len(tasks)) * max(1, (p_end - p_start) - 1))
                    progress_cb(pct, f"Procesando {m_name}", f"{completed}/{len(tasks)} clips listos")
                if completed % 10 == 0 or completed == len(tasks):
                    logging.info(f"   Progreso {m_name}: {completed}/{len(tasks)} clips listos")

        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Cancelado")

        if failed_files:
            logging.warning(
                f"⚠️  {m_name}: {len(failed_files)} clip(s) fallaron ({', '.join(failed_files[:5])}). "
                f"El mes NO se marcará como completo para reintentar en la siguiente ejecución."
            )

        if not rendered:
            if month_out.exists():
                month_out.unlink()
            return MonthBuildResult(path=None, total_clips=len(tasks), failed_files=failed_files)

        ordered_clips = [separator_clip] + [rendered[i] for i in sorted(rendered.keys())]
        logging.info(f"🔗 Ensamblando {month_out.name} ({len(ordered_clips) - 1} clips) con -c copy...")
        if progress_cb:
            progress_cb(max(p_start, p_end - 1), f"Ensamblando {m_name}", f"{len(ordered_clips) - 1} clips (-c copy)")
        self.concatenate_clips(ordered_clips, month_out)
        return MonthBuildResult(path=month_out, total_clips=len(tasks), failed_files=failed_files)

    def build_year(
        self,
        months_to_force: Optional[List[int]] = None,
        clean_temp: bool = True,
        progress_cb: Optional[Callable[[int, str, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        """Build all (or invalidated) months plus Intro/Outro into the final year video."""
        assignments = load_assignments(self.config.assignment_file)
        if not assignments:
            raise FileNotFoundError(
                f"No hay asignaciones en {self.config.assignment_file}. Ejecuta primero `recap.py scan`."
            )

        checkpoint = CheckpointManager(self.config.checkpoint_file)
        checkpoint.sync_fingerprint(self.month_fingerprint)

        if months_to_force:
            checkpoint.invalidate_months(months_to_force)
            for m in months_to_force:
                mv = self.config.month_video_file(m)
                if mv.exists():
                    mv.unlink()

        stats = compute_stats(assignments, self.config)
        final_segments: List[Path] = []
        all_failed_files: List[str] = []

        if progress_cb:
            progress_cb(2, "Preparando render", f"Encoder: {self.encoder.name} · Workers: {self.config.effective_workers()}")

        # Optional Intro card
        if self.config.intro_enabled:
            if cancel_event and cancel_event.is_set():
                raise JobCancelledError("Cancelado")
            logging.info(f"🎬 Generando Intro ({self.config.intro_title})...")
            if progress_cb:
                progress_cb(4, "Generando Intro", self.config.intro_title)
            intro_clip = self.render_title_card(
                cache_name="intro",
                title=self.config.intro_title,
                subtitle=self.config.intro_subtitle,
                duration=self.config.intro_duration,
                title_size=128,
                fade_in=0.7,
                fade_out=0.7,
            )
            final_segments.append(intro_clip)

        active_months = [m for m in range(1, 13) if self._active_tasks_for_month(m, assignments)]
        total_active_months = max(1, len(active_months))
        processed_idx = 0

        # Build or reuse each month
        for month in range(1, 13):
            if cancel_event and cancel_event.is_set():
                raise JobCancelledError("Cancelado")

            month_out = self.config.month_video_file(month)
            has_active = month in active_months

            if not has_active:
                if month_out.exists():
                    month_out.unlink()
                    logging.info(f"🗑️  Eliminado video obsoleto de mes vacío: {month_out.name}")
                if checkpoint.is_month_complete(month):
                    checkpoint.invalidate_months([month])
                continue

            p_start = 6 + int((processed_idx / total_active_months) * 84)
            p_end = 6 + int(((processed_idx + 1) / total_active_months) * 84)
            processed_idx += 1

            if checkpoint.is_month_complete(month) and month_out.exists():
                logging.info(f"✅ {MONTH_NAMES[month - 1]}: reutilizando {month_out.name}")
                if progress_cb:
                    progress_cb(p_end, f"{MONTH_NAMES[month - 1]} (caché)", f"Reutilizando {month_out.name}")
                final_segments.append(month_out)
                continue

            res = self.build_month(
                month,
                assignments,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                progress_range=(p_start, p_end),
            )
            if res.failed_files:
                all_failed_files.extend(res.failed_files)
            if res.path is not None:
                final_segments.append(res.path)
                if not res.failed_files:
                    checkpoint.mark_month_complete(month)

        # Optional Outro card
        if self.config.outro_enabled:
            if cancel_event and cancel_event.is_set():
                raise JobCancelledError("Cancelado")
            footer = (
                f"{stats['days_covered']} días  ·  {stats['active_clips']} recuerdos"
                if self.config.outro_show_stats
                else ""
            )
            logging.info(f"🎬 Generando Outro ({self.config.outro_title})...")
            if progress_cb:
                progress_cb(92, "Generando Outro", self.config.outro_title)
            outro_clip = self.render_title_card(
                cache_name="outro",
                title=self.config.outro_title,
                subtitle=self.config.outro_subtitle,
                footer=footer,
                duration=self.config.outro_duration,
                title_size=92,
                fade_in=0.7,
                fade_out=1.0,
            )
            final_segments.append(outro_clip)

        if not final_segments:
            raise RuntimeError(f"No se generó ningún clip para el año {self.config.year}.")

        logging.info(
            f"\n{'=' * 60}\n🎬 CONCATENANDO VIDEO FINAL ({len(final_segments)} segmentos)\n{'=' * 60}"
        )
        if progress_cb:
            progress_cb(95, "Concatenando video final", f"{len(final_segments)} segmentos con -c copy")
        final_path = self.concatenate_clips(final_segments, self.config.final_video_file)
        if not all_failed_files:
            checkpoint.mark_all_complete()
        else:
            logging.warning(
                f"⚠️  Video ensamblado con {len(all_failed_files)} clip(s) fallido(s). "
                f"Vuelve a ejecutar `build` para reintentar automáticamente los meses pendientes."
            )

        if clean_temp and self.config.temp_dir.exists():
            shutil.rmtree(self.config.temp_dir, ignore_errors=True)
            self.config.temp_dir.mkdir(parents=True, exist_ok=True)

        logging.info(f"✨ Video listo: {final_path}")
        if progress_cb:
            progress_cb(100, "Video generado", final_path.name)
        return final_path
