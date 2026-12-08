"""
Per-year configuration and path management for YearRecap v2.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


SUPPORTED_IMAGE_FORMATS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif"}
SUPPORTED_VIDEO_FORMATS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".webm"}
ALL_SUPPORTED_FORMATS = SUPPORTED_IMAGE_FORMATS | SUPPORTED_VIDEO_FORMATS

MONTH_NAMES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]

MONTH_NAMES_SHORT = [
    "Ene", "Feb", "Mar", "Abr", "May", "Jun",
    "Jul", "Ago", "Sep", "Oct", "Nov", "Dic",
]


@dataclass
class RecapConfig:
    """Complete configuration for a single year's recap workspace."""

    year: int = 2026
    project_root: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    workspace_dir: Optional[Path] = None

    # Video settings
    width: int = 1920
    height: int = 1080
    fps: int = 30
    crf: int = 22
    preset: str = "medium"
    pixel_format: str = "yuv420p"
    video_encoder: str = "auto"  # auto | cpu | nvenc | vaapi | qsv | amf
    vaapi_device: str = "/dev/dri/renderD128"
    max_workers: int = 0  # 0 = auto (up to 4)

    # Audio encoding (uniform across all clips for lossless -c copy concat)
    audio_sample_rate: int = 48000
    audio_channels: int = 2
    audio_bitrate: str = "192k"

    # Durations (seconds)
    photo_duration: float = 0.8
    video_duration: float = 1.25
    gif_max_duration: float = 1.25
    month_separator_duration: float = 1.0
    fade_duration: float = 0.3

    # Visual styling
    background_mode: str = "blur"  # "blur" | "black"
    blur_radius: int = 35
    blur_brightness: float = 0.55

    # Ken Burns effect
    ken_burns_enabled: bool = True
    ken_burns_zoom_min: float = 1.0
    ken_burns_zoom_max: float = 1.12
    ken_burns_easing: str = "ease_in_out"  # "ease_in_out" | "linear"
    ken_burns_oversample: float = 1.5  # Higher internal canvas for smoother zoompan

    # Intro & Outro
    intro_enabled: bool = True
    intro_duration: float = 3.0
    intro_title: str = ""  # Defaults to "{year}"
    intro_subtitle: str = "Un año en recuerdos"

    outro_enabled: bool = True
    outro_duration: float = 3.5
    outro_title: str = ""  # Defaults to "Fin de {year}"
    outro_subtitle: str = ""  # Defaults to "¡Por un gran {year + 1}!"
    outro_show_stats: bool = True

    # Month separators
    month_separator_font_size: int = 84
    month_separator_show_year: bool = True

    # Date caption overlay
    date_caption_enabled: bool = True
    date_caption_font_size: int = 26
    date_caption_font_color: str = "white@0.8"
    date_caption_position: str = "bottom_right"  # top_left | top_right | bottom_left | bottom_right
    date_caption_margin: int = 24

    # Original video audio + background music mixing
    preserve_video_audio: bool = False
    video_audio_volume: float = 1.0
    audio_mix_mode: str = "music_only"  # "music_only" | "duck" | "blend"
    music_volume: float = 0.85
    duck_threshold: float = 0.02
    duck_ratio: float = 6.0
    audio_crossfade: float = 1.0
    audio_global_fade: float = 2.0
    random_seed: int = 42  # Deterministic video & audio clip selection

    # Logging
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        self.project_root = Path(self.project_root).resolve()
        if self.workspace_dir is None:
            self.workspace_dir = self.project_root / "recaps" / str(self.year)
        else:
            self.workspace_dir = Path(self.workspace_dir).resolve()

        if not self.intro_title:
            self.intro_title = str(self.year)
        if not self.outro_title:
            self.outro_title = f"Fin de {self.year}"
        if not self.outro_subtitle:
            self.outro_subtitle = f"¡Por un gran {self.year + 1}!"

    # --- Workspace paths ---

    @property
    def input_dir(self) -> Path:
        return self.workspace_dir / "input"

    @property
    def audio_dir(self) -> Path:
        return self.workspace_dir / "audio"

    @property
    def cache_dir(self) -> Path:
        return self.workspace_dir / "cache"

    @property
    def temp_dir(self) -> Path:
        return self.workspace_dir / "temp"

    @property
    def output_dir(self) -> Path:
        return self.workspace_dir / "output"

    @property
    def config_file(self) -> Path:
        return self.workspace_dir / "config.json"

    @property
    def urls_file(self) -> Path:
        return self.workspace_dir / "urls.txt"

    @property
    def assignment_file(self) -> Path:
        return self.workspace_dir / "media_assignment.json"

    @property
    def checkpoint_file(self) -> Path:
        return self.workspace_dir / "checkpoint.json"

    @property
    def scan_cache_file(self) -> Path:
        return self.workspace_dir / "scan_cache.json"

    @property
    def report_visual_file(self) -> Path:
        return self.workspace_dir / "report_visual.txt"

    @property
    def report_csv_file(self) -> Path:
        return self.workspace_dir / "report_detailed.csv"

    @property
    def final_video_file(self) -> Path:
        return self.output_dir / f"{self.year}_recap.mp4"

    @property
    def final_video_with_audio_file(self) -> Path:
        return self.output_dir / f"{self.year}_recap_with_audio.mp4"

    def month_video_file(self, month: int) -> Path:
        return self.output_dir / f"month_{month:02d}_{MONTH_NAMES[month - 1]}.mp4"

    def effective_workers(self) -> int:
        if self.max_workers > 0:
            return self.max_workers
        cpu_count = os.cpu_count() or 2
        return max(1, min(4, cpu_count // 2 or 1))

    def ensure_workspace(self) -> None:
        """Create the full per-year folder structure."""
        for folder in (
            self.workspace_dir,
            self.input_dir,
            self.audio_dir,
            self.cache_dir,
            self.temp_dir,
            self.output_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)

    def render_fingerprint(self, encoder_name: str = "libx264") -> str:
        """
        Stable hash of rendering settings that affect cached clip pixels/audio.
        Changing any of these automatically invalidates affected cached clips.
        """
        payload = {
            "w": self.width,
            "h": self.height,
            "fps": self.fps,
            "crf": self.crf,
            "encoder": encoder_name,
            "pix_fmt": self.pixel_format,
            "sr": self.audio_sample_rate,
            "ch": self.audio_channels,
            "photo_d": self.photo_duration,
            "video_d": self.video_duration,
            "gif_d": self.gif_max_duration,
            "bg": self.background_mode,
            "blur_r": self.blur_radius,
            "blur_b": self.blur_brightness,
            "kb": self.ken_burns_enabled,
            "kb_min": self.ken_burns_zoom_min,
            "kb_max": self.ken_burns_zoom_max,
            "kb_ease": self.ken_burns_easing,
            "kb_os": self.ken_burns_oversample,
            "cap": self.date_caption_enabled,
            "cap_fs": self.date_caption_font_size,
            "cap_fc": self.date_caption_font_color,
            "cap_pos": self.date_caption_position,
            "cap_m": self.date_caption_margin,
            "vaudio": self.preserve_video_audio,
            "vvol": self.video_audio_volume,
            "seed": self.random_seed,
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:10]

    def month_fingerprint(self, encoder_name: str = "libx264") -> str:
        """
        Hash used for monthly checkpoint invalidation.
        Includes month separator settings so changing separator duration, fade,
        font size, or show_year regenerates monthly videos without invalidating
        individual cached photo/video clips.
        """
        payload = {
            "clip_fp": self.render_fingerprint(encoder_name),
            "sep_dur": self.month_separator_duration,
            "fade": self.fade_duration,
            "sep_fs": self.month_separator_font_size,
            "sep_yr": self.month_separator_show_year,
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:10]

    def to_user_dict(self) -> Dict[str, Any]:
        """Serialize user-editable settings (excluding derived Path objects)."""
        data = asdict(self)
        data.pop("project_root", None)
        data.pop("workspace_dir", None)
        return data

    def save_config_file(self, overwrite: bool = False) -> Path:
        """Write config.json inside the year workspace."""
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        if self.config_file.exists() and not overwrite:
            return self.config_file
        with open(self.config_file, "w", encoding="utf-8") as f:
            json.dump(self.to_user_dict(), f, indent=2, ensure_ascii=False)
        return self.config_file

    @classmethod
    def load(
        cls,
        year: int,
        project_root: Optional[Path] = None,
        workspace_dir: Optional[Path] = None,
        overrides: Optional[Dict[str, Any]] = None,
    ) -> "RecapConfig":
        """Load config for a given year, merging workspace config.json and CLI overrides."""
        base_kwargs: Dict[str, Any] = {"year": year}
        if project_root is not None:
            base_kwargs["project_root"] = Path(project_root)
        if workspace_dir is not None:
            base_kwargs["workspace_dir"] = Path(workspace_dir)

        cfg = cls(**base_kwargs)
        valid_fields = set(cls.__dataclass_fields__.keys()) - {"project_root", "workspace_dir"}

        merged: Dict[str, Any] = dict(base_kwargs)
        if cfg.config_file.exists():
            try:
                with open(cfg.config_file, "r", encoding="utf-8") as f:
                    file_data = json.load(f)
                for k, v in file_data.items():
                    if k in valid_fields and k != "year":
                        merged[k] = v
            except Exception as exc:
                logging.warning(f"No se pudo leer {cfg.config_file}: {exc}. Usando defaults.")

        if overrides:
            for k, v in overrides.items():
                if v is not None and k in valid_fields:
                    merged[k] = v

        return cls(**merged)


def setup_logging(log_level: str = "INFO") -> None:
    """Configure root logging cleanly."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )


def find_system_font(bold: bool = False) -> Optional[str]:
    """
    Locate a clean sans-serif TrueType font on Linux, Windows, or macOS.
    Returns an absolute path or None if unavailable.
    """
    system = platform.system().lower()
    if bold:
        linux_candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
            "/usr/share/fonts/truetype/ubuntu/Ubuntu-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        win_candidates = [
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ]
        mac_candidates = [
            "/System/Library/Fonts/Helvetica.ttc",
            "/Library/Fonts/Arial Bold.ttf",
        ]
    else:
        linux_candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/TTF/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
            "/usr/share/fonts/truetype/ubuntu/Ubuntu-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        ]
        win_candidates = [
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/calibri.ttf",
        ]
        mac_candidates = [
            "/System/Library/Fonts/Helvetica.ttc",
            "/Library/Fonts/Arial.ttf",
        ]

    if system == "linux":
        ordered = linux_candidates + win_candidates + mac_candidates
    elif system == "windows":
        ordered = win_candidates + linux_candidates + mac_candidates
    else:
        ordered = mac_candidates + linux_candidates + win_candidates

    for candidate in ordered:
        if os.path.isfile(candidate):
            return candidate
    return None


def format_duration(seconds: float) -> str:
    """Format seconds as MM:SS."""
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"
