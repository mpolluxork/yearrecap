"""
Hardware-accelerated H.264 encoder detection with safe CPU fallback.
Linux-first (NVENC / VAAPI / QSV) and Windows-compatible (NVENC / QSV / AMF).
"""
from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass(frozen=True)
class EncoderProfile:
    """FFmpeg arguments required to encode H.264 with a specific backend."""

    name: str  # "libx264", "h264_nvenc", "h264_vaapi", "h264_qsv", "h264_amf"
    is_hardware: bool
    pre_input_args: List[str] = field(default_factory=list)
    vf_suffix: str = ""
    output_args: List[str] = field(default_factory=list)


def build_encoder_profile(
    encoder_name: str,
    crf: int = 22,
    preset: str = "medium",
    pixel_format: str = "yuv420p",
    vaapi_device: str = "/dev/dri/renderD128",
) -> EncoderProfile:
    """Build concrete FFmpeg flags for a given encoder name."""
    if encoder_name == "h264_nvenc":
        # Map x264 presets roughly to NVENC p1..p7
        nvenc_preset_map = {
            "ultrafast": "p1",
            "superfast": "p2",
            "veryfast": "p3",
            "faster": "p3",
            "fast": "p4",
            "medium": "p4",
            "slow": "p5",
            "slower": "p6",
            "veryslow": "p7",
        }
        p_val = nvenc_preset_map.get(preset, "p4")
        return EncoderProfile(
            name="h264_nvenc",
            is_hardware=True,
            output_args=[
                "-c:v", "h264_nvenc",
                "-rc", "vbr",
                "-cq", str(crf),
                "-b:v", "0",
                "-preset", p_val,
                "-pix_fmt", pixel_format,
            ],
        )

    if encoder_name == "h264_vaapi":
        return EncoderProfile(
            name="h264_vaapi",
            is_hardware=True,
            pre_input_args=["-vaapi_device", vaapi_device],
            vf_suffix="format=nv12,hwupload",
            output_args=[
                "-c:v", "h264_vaapi",
                "-qp", str(crf),
            ],
        )

    if encoder_name == "h264_qsv":
        return EncoderProfile(
            name="h264_qsv",
            is_hardware=True,
            output_args=[
                "-c:v", "h264_qsv",
                "-global_quality", str(crf),
                "-preset", "medium",
                "-pix_fmt", "nv12",
            ],
        )

    if encoder_name == "h264_amf":
        return EncoderProfile(
            name="h264_amf",
            is_hardware=True,
            output_args=[
                "-c:v", "h264_amf",
                "-rc", "cqp",
                "-qp_i", str(crf),
                "-qp_p", str(crf),
                "-pix_fmt", pixel_format,
            ],
        )

    # Default: libx264 (CPU)
    return EncoderProfile(
        name="libx264",
        is_hardware=False,
        output_args=[
            "-c:v", "libx264",
            "-crf", str(crf),
            "-preset", preset,
            "-pix_fmt", pixel_format,
        ],
    )


def _list_ffmpeg_encoders(ffmpeg_bin: str = "ffmpeg") -> str:
    """Return output of `ffmpeg -hide_banner -encoders`, or empty string on error."""
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res.stdout if res.returncode == 0 else ""
    except Exception:
        return ""


def _probe_encoder_works(profile: EncoderProfile, ffmpeg_bin: str = "ffmpeg") -> bool:
    """
    Run a tiny 0.1s synthetic encode to verify the hardware encoder actually
    initializes on this machine (driver + device + permissions).
    """
    if profile.name == "h264_vaapi":
        # Check render node exists before even spawning ffmpeg
        dev_idx = profile.pre_input_args.index("-vaapi_device") + 1
        device = profile.pre_input_args[dev_idx]
        if not os.path.exists(device):
            return False

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        *profile.pre_input_args,
        "-f", "lavfi",
        "-i", "color=c=black:s=128x128:d=0.1:r=30",
    ]
    if profile.vf_suffix:
        cmd.extend(["-vf", profile.vf_suffix])
    cmd.extend([*profile.output_args, "-f", "null", "-"])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return res.returncode == 0
    except Exception:
        return False


def detect_encoder(
    preference: str = "auto",
    crf: int = 22,
    preset: str = "medium",
    pixel_format: str = "yuv420p",
    vaapi_device: str = "/dev/dri/renderD128",
    ffmpeg_bin: str = "ffmpeg",
) -> EncoderProfile:
    """
    Select the best usable H.264 encoder according to user preference.

    Args:
        preference: "auto" | "cpu" | "nvenc" | "vaapi" | "qsv" | "amf"
    """
    pref = (preference or "auto").lower().strip()
    cpu_profile = build_encoder_profile("libx264", crf=crf, preset=preset, pixel_format=pixel_format)

    if pref in ("cpu", "libx264"):
        return cpu_profile

    if shutil.which(ffmpeg_bin) is None:
        logging.warning("ffmpeg no encontrado en PATH; usando perfil CPU por defecto.")
        return cpu_profile

    explicit_map = {
        "nvenc": "h264_nvenc",
        "h264_nvenc": "h264_nvenc",
        "vaapi": "h264_vaapi",
        "h264_vaapi": "h264_vaapi",
        "qsv": "h264_qsv",
        "h264_qsv": "h264_qsv",
        "amf": "h264_amf",
        "h264_amf": "h264_amf",
    }

    available_text = _list_ffmpeg_encoders(ffmpeg_bin)

    if pref in explicit_map:
        target = explicit_map[pref]
        candidate = build_encoder_profile(
            target, crf=crf, preset=preset, pixel_format=pixel_format, vaapi_device=vaapi_device
        )
        if target in available_text and _probe_encoder_works(candidate, ffmpeg_bin):
            logging.info(f"🚀 Usando encoder hardware solicitado: {target}")
            return candidate
        logging.warning(f"⚠️ Encoder '{target}' no disponible en este equipo. Haciendo fallback a libx264 (CPU).")
        return cpu_profile

    # Auto mode: test platform-appropriate hardware encoders in priority order
    system = platform.system().lower()
    if system == "linux":
        candidates = ["h264_nvenc", "h264_vaapi", "h264_qsv"]
    elif system == "windows":
        candidates = ["h264_nvenc", "h264_qsv", "h264_amf"]
    else:
        candidates = []

    for enc in candidates:
        if enc not in available_text:
            continue
        profile = build_encoder_profile(
            enc, crf=crf, preset=preset, pixel_format=pixel_format, vaapi_device=vaapi_device
        )
        if _probe_encoder_works(profile, ffmpeg_bin):
            logging.info(f"🚀 GPU detectada automáticamente: usando {enc}")
            return profile

    logging.info("💻 Usando encoder CPU: libx264")
    return cpu_profile
