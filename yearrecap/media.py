"""
Smart media scanning, date extraction (EXIF, Pillow/HEIC, ffprobe w/ TZ, filename),
and safe incremental assignment merging that preserves manual edits.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import exifread
from PIL import Image

from .config import (
    ALL_SUPPORTED_FORMATS,
    RecapConfig,
    SUPPORTED_IMAGE_FORMATS,
    SUPPORTED_VIDEO_FORMATS,
)

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:
    HEIF_SUPPORTED = False


# --- Media type helpers ---

def get_media_type(filepath: Path | str) -> str:
    ext = Path(filepath).suffix.lower()
    if ext == ".gif":
        return "gif"
    if ext in SUPPORTED_VIDEO_FORMATS:
        return "video"
    if ext in SUPPORTED_IMAGE_FORMATS:
        return "image"
    return "unknown"


def resolve_media_path(stored_path: str, input_dir: Path) -> Path:
    """
    Resolve a stored filepath from media_assignment.json.
    Supports both portable POSIX relative paths (v2) and legacy absolute paths (v1).
    """
    candidate = Path(stored_path)
    if candidate.is_absolute():
        if candidate.exists():
            return candidate
        # Fallback if synced from another OS: try matching basename inside input_dir
        alt = input_dir / candidate.name
        if alt.exists():
            return alt
        return candidate
    return (input_dir / candidate).resolve()


def to_portable_relpath(filepath: Path, input_dir: Path) -> str:
    """Convert an absolute path inside input_dir into a POSIX relative path string."""
    try:
        return filepath.resolve().relative_to(input_dir.resolve()).as_posix()
    except ValueError:
        return str(filepath)


# --- Date extraction ---

def parse_iso_to_local_naive(date_str: str) -> Optional[datetime]:
    """
    Parse ISO-8601 timestamps (with Z, ±HH:MM, or naive) and convert
    timezone-aware timestamps to local naive datetime so late-night videos
    land on the correct local calendar day.
    """
    if not date_str:
        return None
    cleaned = date_str.strip()
    try:
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        pass

    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%d %H:%M:%S",
        "%Y:%m:%d %H:%M:%S",
    ):
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except ValueError:
            continue
    return None


def get_image_exif_date(filepath: Path | str) -> Optional[datetime]:
    """
    Extract capture date from image EXIF metadata.
    Tries exifread first, then Pillow getexif() (crucial for HEIC/WebP/PNG).
    """
    path = Path(filepath)
    # 1. Fast exifread path (JPEG/TIFF)
    if path.suffix.lower() not in {".heic", ".heif", ".webp"}:
        try:
            with open(path, "rb") as f:
                tags = exifread.process_file(f, details=False, stop_tag="DateTimeOriginal")
            for tag in ("EXIF DateTimeOriginal", "EXIF DateTimeDigitized", "Image DateTime"):
                if tag in tags:
                    raw = str(tags[tag]).strip()
                    try:
                        return datetime.strptime(raw, "%Y:%m:%d %H:%M:%S")
                    except ValueError:
                        continue
        except Exception as exc:
            logging.debug(f"exifread failed on {path.name}: {exc}")

    # 2. Pillow EXIF fallback (works on HEIC via pillow-heif, WebP, JPEG, PNG)
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if exif:
                # 36867 = DateTimeOriginal, 36868 = DateTimeDigitized, 306 = DateTime
                exif_ifd = exif.get_ifd(0x8769) if hasattr(exif, "get_ifd") else {}
                for raw in (
                    exif_ifd.get(36867),
                    exif_ifd.get(36868),
                    exif.get(36867),
                    exif.get(36868),
                    exif.get(306),
                ):
                    if raw:
                        try:
                            return datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S")
                        except ValueError:
                            continue
    except Exception as exc:
        logging.debug(f"Pillow EXIF failed on {path.name}: {exc}")

    return None


def get_video_metadata_date(filepath: Path | str) -> Optional[datetime]:
    """Extract creation_time from video metadata via ffprobe, converting UTC to local time."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        cmd = [
            "ffprobe",
            "-v", "quiet",
            "-print_format", "json",
            "-show_entries", "format_tags=creation_time:stream_tags=creation_time",
            str(filepath),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode != 0 or not result.stdout:
            return None
        data = json.loads(result.stdout)
        candidates: List[str] = []
        fmt_ct = data.get("format", {}).get("tags", {}).get("creation_time")
        if fmt_ct:
            candidates.append(fmt_ct)
        for stream in data.get("streams", []):
            s_ct = stream.get("tags", {}).get("creation_time")
            if s_ct:
                candidates.append(s_ct)

        for raw in candidates:
            dt = parse_iso_to_local_naive(raw)
            if dt and 2000 <= dt.year <= 2035:
                return dt
    except Exception as exc:
        logging.debug(f"ffprobe metadata error on {Path(filepath).name}: {exc}")
    return None


def extract_date_from_filename(filename: str) -> Optional[datetime]:
    """
    Extract date (and optional time) from common smartphone/camera/WhatsApp filenames:
    - 20260102_161334.jpg / Screenshot_20260323_181709_App.jpg
    - 2026-03-14_18-22-10.jpg / WhatsApp Image 2026-03-14 at 18.22.10.jpeg
    - IMG-20260105-WA0010.jpg / IMG_20261212.jpg / VID_20260401.mp4
    - 2026-03-14_photo.jpg
    """
    # Pattern 1: YYYYMMDD[_-]HHMMSS
    m = re.search(r"(?<!\d)(\d{8})[_-](\d{6})(?!\d)", filename)
    if m:
        try:
            dt = datetime.strptime(f"{m.group(1)}_{m.group(2)}", "%Y%m%d_%H%M%S")
            if 2000 <= dt.year <= 2035:
                return dt
        except ValueError:
            pass

    # Pattern 2: YYYY-MM-DD with optional time (e.g. WhatsApp "at 18.22.10" or "_18-22-10")
    m = re.search(
        r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?:[\s_T-]+(?:at\s+)?(\d{2})[:.\-](\d{2})[:.\-](\d{2}))?(?!\d)",
        filename,
    )
    if m:
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hh = int(m.group(4)) if m.group(4) else 0
            mm = int(m.group(5)) if m.group(5) else 0
            ss = int(m.group(6)) if m.group(6) else 0
            dt = datetime(y, mo, d, hh, mm, ss)
            if 2000 <= dt.year <= 2035:
                return dt
        except ValueError:
            pass

    # Pattern 3: Standalone YYYYMMDD (not inside a longer number like unix timestamps)
    m = re.search(r"(?<!\d)(\d{8})(?!\d)", filename)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%Y%m%d")
            if 2000 <= dt.year <= 2035:
                return dt
        except ValueError:
            pass

    return None


def find_google_photos_json(filepath: Path) -> Optional[Path]:
    """
    Locate a Google Photos / Takeout JSON metadata sidecar for `filepath`.
    Handles classic (`IMG.jpg.json`), modern (`IMG.jpg.supplemental-metadata.json`),
    numbered duplicate (`IMG(1).jpg` -> `IMG.jpg(1).json`), and truncated 46-char names.
    """
    parent = filepath.parent
    name = filepath.name
    stem = filepath.stem
    suffix = filepath.suffix

    # 1. Exact standard candidates
    candidates = [
        parent / f"{name}.json",
        parent / f"{name}.supplemental-metadata.json",
        parent / f"{name}.suppl.json",
    ]

    # 2. Google Takeout numbered duplicate quirk: "photo(1).jpg" -> "photo.jpg(1).json"
    m_dup = re.match(r"^(.*)\((\d+)\)$", stem)
    if m_dup:
        base, num = m_dup.group(1), m_dup.group(2)
        candidates.extend(
            [
                parent / f"{base}{suffix}({num}).json",
                parent / f"{base}{suffix}.supplemental-metadata({num}).json",
                parent / f"{base}{suffix}.suppl({num}).json",
            ]
        )

    for cand in candidates:
        if cand.is_file():
            return cand

    # 3. Truncated Takeout sidecar fallback (Google truncates long filenames around 46 chars)
    prefix_short = name[:38].lower()
    if len(prefix_short) >= 12 and parent.is_dir():
        try:
            for p in parent.iterdir():
                if p.is_file() and p.suffix.lower() == ".json":
                    if p.name.lower().startswith(prefix_short):
                        return p
        except OSError:
            pass
    return None


def get_google_photos_json_date(filepath: Path | str) -> Optional[datetime]:
    """Extract capture timestamp (`photoTakenTime` / `creationTime`) from Google Photos JSON sidecar."""
    sidecar = find_google_photos_json(Path(filepath))
    if sidecar is None:
        return None
    try:
        with open(sidecar, "r", encoding="utf-8") as f:
            data = json.load(f)
        for field_name in ("photoTakenTime", "creationTime"):
            raw_ts = data.get(field_name, {}).get("timestamp")
            if raw_ts is not None:
                ts = int(str(raw_ts).strip())
                if ts > 0:
                    dt = datetime.fromtimestamp(ts)
                    if 2000 <= dt.year <= 2035:
                        return dt
    except Exception as exc:
        logging.debug(f"Error leyendo Google Photos JSON {sidecar.name}: {exc}")
    return None


def infer_origin_from_relpath(relpath: str) -> str:
    """Infer user-facing source bucket ('google_fotos', 'whatsapp', 'sueltas', etc.) from relative path."""
    parts = Path(relpath).parts
    if len(parts) >= 2:
        return parts[0]
    return "raiz"


def get_media_date(filepath: Path | str, target_year: int) -> Tuple[datetime, str]:
    """
    Determine the most reliable capture date for a media file.
    Priority:
      1. Google Photos Takeout JSON sidecar (`photoTakenTime`) if present and valid.
      2. Compare filename vs EXIF/video metadata (preferring target_year and earlier/more precise).
      3. Fallback to file modification time (`file_mtime`).
    """
    path = Path(filepath)
    ext = path.suffix.lower()

    date_filename = extract_date_from_filename(path.name)
    date_gjson = get_google_photos_json_date(path)
    date_meta: Optional[datetime] = None
    meta_source = "metadata"

    if ext in SUPPORTED_IMAGE_FORMATS and ext != ".gif":
        date_meta = get_image_exif_date(path)
        meta_source = "exif"
    elif ext in SUPPORTED_VIDEO_FORMATS:
        date_meta = get_video_metadata_date(path)
        meta_source = "video_metadata"

    # If EXIF/video metadata is missing (common for WhatsApp/downloaded media), use Google Photos JSON
    if date_meta is None and date_gjson is not None:
        date_meta = date_gjson
        meta_source = "google_photos_json"
    elif date_gjson is not None and date_gjson.year == target_year:
        if date_meta is None or date_meta.year != target_year or date_gjson < date_meta:
            date_meta = date_gjson
            meta_source = "google_photos_json"

    fn_valid = date_filename is not None and date_filename.year == target_year
    meta_valid = date_meta is not None and date_meta.year == target_year

    if fn_valid and meta_valid:
        assert date_filename is not None and date_meta is not None
        if date_filename.date() == date_meta.date():
            # Same calendar day: prefer whichever carries an actual time-of-day
            if date_filename.hour == 0 and date_filename.minute == 0 and date_filename.second == 0:
                return date_meta, meta_source
            return date_filename, "filename"
        if date_filename <= date_meta:
            return date_filename, "filename"
        return date_meta, meta_source

    if fn_valid and date_filename is not None:
        return date_filename, "filename"
    if meta_valid and date_meta is not None:
        return date_meta, meta_source
    if date_filename is not None:
        return date_filename, "filename"
    if date_meta is not None:
        return date_meta, meta_source

    mtime = datetime.fromtimestamp(os.path.getmtime(path))
    return mtime, "file_mtime"


# --- Folder scanning & safe incremental merge ---

def scan_media_folder(folder_path: Path | str) -> List[Path]:
    """Recursively scan input_dir for supported media files, skipping hidden entries."""
    root = Path(folder_path)
    if not root.exists():
        logging.warning(f"Carpeta de entrada no encontrada: {root}")
        return []

    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # Skip hidden / Synology / macOS metadata directories
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.startswith("@"))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            p = Path(dirpath) / fname
            if p.suffix.lower() in ALL_SUPPORTED_FORMATS:
                found.append(p)
    return found


def load_assignments(assignment_file: Path | str) -> Dict[str, List[Dict[str, Any]]]:
    path = Path(assignment_file)
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_assignments(assignments: Dict[str, List[Dict[str, Any]]], assignment_file: Path | str, backup: bool = False) -> None:
    path = Path(assignment_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        shutil.copy2(path, path.with_suffix(".json.bak"))
    sorted_data = {k: assignments[k] for k in sorted(assignments.keys()) if assignments[k]}
    tmp_path = path.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(sorted_data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


@dataclass
class ScanSummary:
    total_on_disk: int = 0
    preserved_existing: int = 0
    added_new: int = 0
    removed_deleted: int = 0
    skipped_wrong_year: int = 0
    affected_months: Set[int] = field(default_factory=set)
    date_sources: Dict[str, int] = field(default_factory=dict)


def _month_from_date_key(date_key: str) -> Optional[int]:
    try:
        return int(date_key.split("-")[1])
    except (IndexError, ValueError):
        return None


def _file_signature(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}_{st.st_mtime_ns}"


def _load_scan_cache(cache_file: Path) -> Dict[str, Dict[str, Any]]:
    if not cache_file.exists():
        return {}
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_scan_cache(cache: Dict[str, Dict[str, Any]], cache_file: Path) -> None:
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_file.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, cache_file)


def sync_assignments(
    config: RecapConfig,
    force_rescan: bool = False,
    progress_cb: Optional[Any] = None,
) -> Tuple[Dict[str, List[Dict[str, Any]]], ScanSummary]:
    """
    Incrementally sync input_dir with media_assignment.json:
      - Preserves all existing entries, manual date moves, ordering, exclusions, and clip_start.
      - Adds newly discovered files (parallel date extraction).
      - Removes entries whose files were deleted from disk.
      - Tracks which months changed so only those months need rebuilding.
    """
    summary = ScanSummary()
    all_files = scan_media_folder(config.input_dir)
    summary.total_on_disk = len(all_files)

    # Map normalized relative path -> absolute Path on disk
    disk_by_rel: Dict[str, Path] = {
        to_portable_relpath(p, config.input_dir): p for p in all_files
    }

    existing = {} if force_rescan else load_assignments(config.assignment_file)
    scan_cache = {} if force_rescan else _load_scan_cache(config.scan_cache_file)

    merged: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    known_relpaths: Set[str] = set()

    # 1. Preserve existing entries still present on disk
    for date_key, items in existing.items():
        for item in items:
            resolved = resolve_media_path(item["filepath"], config.input_dir)
            rel = to_portable_relpath(resolved, config.input_dir)
            if rel in disk_by_rel:
                # Normalize stored path to portable relative path & backfill v2 fields
                normalized = dict(item)
                normalized["filepath"] = rel
                normalized.setdefault("filename", resolved.name)
                normalized.setdefault("type", get_media_type(resolved))
                normalized.setdefault("manual_date", False)
                normalized.setdefault("excluded", False)
                normalized.setdefault("clip_start", None)
                normalized["origin"] = infer_origin_from_relpath(rel)
                merged[date_key].append(normalized)
                known_relpaths.add(rel)
                summary.preserved_existing += 1
            else:
                summary.removed_deleted += 1
                m = _month_from_date_key(date_key)
                if m:
                    summary.affected_months.add(m)

    # 2. Filter out unchanged wrong-year files via scan_cache (avoids repeated ffprobe/EXIF)
    unassigned_relpaths = [rel for rel in sorted(disk_by_rel.keys()) if rel not in known_relpaths]
    new_relpaths: List[str] = []
    sigs_by_rel: Dict[str, str] = {}

    for rel in unassigned_relpaths:
        sig = _file_signature(disk_by_rel[rel])
        sigs_by_rel[rel] = sig
        cached = scan_cache.get(rel)
        if cached and cached.get("sig") == sig and cached.get("year") != config.year:
            summary.skipped_wrong_year += 1
            continue
        new_relpaths.append(rel)

    source_counts: Dict[str, int] = defaultdict(int)

    def _inspect(rel: str) -> Tuple[str, Path, Optional[datetime], str]:
        abs_path = disk_by_rel[rel]
        try:
            dt, src = get_media_date(abs_path, config.year)
            return rel, abs_path, dt, src
        except Exception as exc:
            logging.error(f"Error analizando {abs_path.name}: {exc}")
            return rel, abs_path, None, "error"

    if new_relpaths:
        if progress_cb:
            progress_cb(15, "Analizando fechas", f"Analizando {len(new_relpaths)} archivo(s) nuevos...")
        workers = min(8, max(2, os.cpu_count() or 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_inspect, new_relpaths))

        touched_dates: Set[str] = set()
        for rel, abs_path, dt, src in results:
            if dt is None:
                continue
            scan_cache[rel] = {"sig": sigs_by_rel[rel], "year": dt.year}
            if dt.year != config.year:
                summary.skipped_wrong_year += 1
                logging.debug(f"Omitido {abs_path.name} (año {dt.year} != {config.year})")
                continue

            date_key = dt.strftime("%Y-%m-%d")
            merged[date_key].append(
                {
                    "filepath": rel,
                    "filename": abs_path.name,
                    "type": get_media_type(abs_path),
                    "date": dt.isoformat(),
                    "source": src,
                    "origin": infer_origin_from_relpath(rel),
                    "manual_date": False,
                    "excluded": False,
                    "clip_start": None,
                }
            )
            touched_dates.add(date_key)
            summary.added_new += 1
            source_counts[src] += 1
            summary.affected_months.add(dt.month)

        # Sort only days that received new files (preserve manual order on untouched days!)
        for date_key in touched_dates:
            merged[date_key].sort(key=lambda x: x.get("date", ""))

    # Prune deleted files from scan_cache and persist
    pruned_cache = {rel: entry for rel, entry in scan_cache.items() if rel in disk_by_rel}
    _save_scan_cache(pruned_cache, config.scan_cache_file)

    # Count all sources across merged assignments
    for items in merged.values():
        for item in items:
            if not item.get("excluded"):
                s = item.get("source", "unknown")
                summary.date_sources[s] = summary.date_sources.get(s, 0) + 1

    final_assignments = {k: merged[k] for k in sorted(merged.keys()) if merged[k]}
    save_assignments(final_assignments, config.assignment_file)
    return final_assignments, summary
