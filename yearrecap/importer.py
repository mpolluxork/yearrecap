"""
Safe Google Photos / Takeout ZIP importer, drag-and-drop uploader, and lazy SHA-256 deduplicator.

Key design points:
- Streaming extraction entry-by-entry (handles multi-GB Google Photos ZIPs with minimal RAM).
- Strict Zip Slip protection (rejects traversal paths, absolute paths, drive letters).
- Lazy HashIndex: indexes existing files by byte size first, computing SHA-256 only on
  size collisions (milliseconds instead of hashing gigabytes of existing media).
- Preserves Google Photos / Takeout `.json` metadata sidecars next to extracted media.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .config import ALL_SUPPORTED_FORMATS, RecapConfig
from .media import scan_media_folder


ProgressCallback = Callable[[int, str, str], None]

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming chunks


def compute_file_hash(filepath: Path) -> str:
    """Compute SHA-256 digest of a file using streaming chunks."""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class LazyHashIndex:
    """
    Fast content-deduplication index over an existing directory.
    Groups files by byte size first and computes SHA-256 lazily only when sizes collide.
    """

    def __init__(self, root_dir: Optional[Path] = None) -> None:
        self._unhashed_by_size: Dict[int, List[Path]] = {}
        self._hashes_by_size: Dict[int, Set[str]] = {}
        if root_dir and root_dir.exists():
            for p in scan_media_folder(root_dir):
                try:
                    sz = p.stat().st_size
                except OSError:
                    continue
                self._unhashed_by_size.setdefault(sz, []).append(p)

    def _ensure_size_hashed(self, size: int) -> Set[str]:
        hashes = self._hashes_by_size.setdefault(size, set())
        pending = self._unhashed_by_size.pop(size, [])
        for p in pending:
            try:
                hashes.add(compute_file_hash(p))
            except OSError:
                continue
        return hashes

    def contains_or_add(self, size: int, sha256: str) -> bool:
        """
        Return True if (size, sha256) already exists in the index.
        Otherwise add it and return False.
        """
        if size not in self._unhashed_by_size and size not in self._hashes_by_size:
            self._hashes_by_size[size] = {sha256}
            return False

        hashes = self._ensure_size_hashed(size)
        if sha256 in hashes:
            return True
        hashes.add(sha256)
        return False


def sanitize_bucket_name(bucket: str) -> str:
    """Restrict bucket name to a safe single folder segment."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", (bucket or "sueltas").strip().lower()).strip("_")
    return cleaned or "sueltas"


def sanitize_zip_member(member_name: str) -> Optional[PurePosixPath]:
    """
    Validate and normalize a ZIP entry path against Zip Slip & junk files.
    Returns a safe relative PurePosixPath, or None if the entry should be ignored/rejected.
    """
    if not member_name or "\x00" in member_name:
        return None
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[a-zA-Z]:", normalized):
        return None

    parts = [p for p in normalized.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    if any(p.startswith(".") or p == "__MACOSX" or p.lower() in ("thumbs.db", "desktop.ini") for p in parts):
        return None

    return PurePosixPath(*parts)


def _unique_destination(dest: Path) -> Path:
    """Avoid overwriting a different file that happens to share the same filename."""
    if not dest.exists():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    counter = 2
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


@dataclass
class ImportResult:
    source: str
    bucket: str
    extracted: int = 0
    duplicates_skipped: int = 0
    sidecars_kept: int = 0
    unsupported_skipped: int = 0
    cancelled: bool = False
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "bucket": self.bucket,
            "extracted": self.extracted,
            "duplicates_skipped": self.duplicates_skipped,
            "sidecars_kept": self.sidecars_kept,
            "unsupported_skipped": self.unsupported_skipped,
            "cancelled": self.cancelled,
            "errors": self.errors[:20],
        }


def import_zip_archive(
    zip_path: Path | str,
    config: RecapConfig,
    bucket: str = "google_fotos",
    deduplicate: bool = True,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> ImportResult:
    """
    Safely stream-extract media and Google Photos JSON sidecars from a ZIP archive
    into `config.input_dir / bucket`, skipping exact SHA-256 duplicates.
    """
    zpath = Path(zip_path).resolve()
    if not zpath.is_file():
        raise FileNotFoundError(f"Archivo ZIP no encontrado: {zpath}")

    safe_bucket = sanitize_bucket_name(bucket)
    config.ensure_workspace()
    dest_root = config.input_dir / safe_bucket
    dest_root.mkdir(parents=True, exist_ok=True)

    result = ImportResult(source=zpath.name, bucket=safe_bucket)
    hash_index = LazyHashIndex(config.input_dir) if deduplicate else None

    if progress_cb:
        progress_cb(2, "Analizando ZIP", f"Leyendo contenido de {zpath.name}...")

    with zipfile.ZipFile(zpath, "r") as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        media_entries: List[Tuple[zipfile.ZipInfo, PurePosixPath]] = []
        json_entries: List[Tuple[zipfile.ZipInfo, PurePosixPath]] = []

        for info in infos:
            rel = sanitize_zip_member(info.filename)
            if rel is None:
                result.unsupported_skipped += 1
                continue
            ext = rel.suffix.lower()
            if ext in ALL_SUPPORTED_FORMATS:
                media_entries.append((info, rel))
            elif ext == ".json":
                json_entries.append((info, rel))
            else:
                result.unsupported_skipped += 1

        total = max(1, len(media_entries))
        # Map original posix path -> final extracted destination Path (for placing JSON sidecars)
        extracted_map: Dict[str, Path] = {}
        tmp_dir = config.temp_dir / "zip_import"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        try:
            for idx, (info, rel) in enumerate(media_entries, start=1):
                if cancel_event and cancel_event.is_set():
                    result.cancelled = True
                    break

                # Flatten overly deep Takeout roots ("Takeout/Google Fotos/Album/img.jpg" -> "Album/img.jpg")
                parts = list(rel.parts)
                if len(parts) >= 3 and parts[0].lower() == "takeout":
                    parts = parts[2:]
                rel_clean = Path(*parts)
                target_path = dest_root / rel_clean
                target_path.parent.mkdir(parents=True, exist_ok=True)

                tmp_file = tmp_dir / f"entry_{idx}_{rel.name}"
                try:
                    hasher = hashlib.sha256()
                    written = 0
                    with zf.open(info, "r") as src, open(tmp_file, "wb") as dst:
                        while True:
                            chunk = src.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            dst.write(chunk)
                            hasher.update(chunk)
                            written += len(chunk)

                    if hash_index is not None and hash_index.contains_or_add(written, hasher.hexdigest()):
                        tmp_file.unlink(missing_ok=True)
                        result.duplicates_skipped += 1
                    else:
                        final_dest = _unique_destination(target_path)
                        shutil.move(str(tmp_file), str(final_dest))
                        extracted_map[rel.as_posix()] = final_dest
                        result.extracted += 1
                except Exception as exc:
                    tmp_file.unlink(missing_ok=True)
                    result.errors.append(f"{rel.name}: {exc}")
                    logging.warning(f"Error extrayendo {rel.name}: {exc}")

                if progress_cb and (idx % 5 == 0 or idx == len(media_entries)):
                    pct = 5 + int((idx / total) * 85)
                    progress_cb(
                        pct,
                        "Extrayendo recuerdos",
                        f"{idx}/{len(media_entries)} · {result.extracted} nuevos, {result.duplicates_skipped} duplicados",
                    )

            # Extract matching Google Photos JSON sidecars next to extracted media
            if not result.cancelled and json_entries and extracted_map:
                if progress_cb:
                    progress_cb(92, "Metadatos Google Fotos", "Copiando archivos JSON de fechas...")

                # Index extracted files by parent folder posix for quick sidecar association
                by_parent: Dict[str, List[Tuple[str, Path]]] = {}
                for orig_posix, dest_path in extracted_map.items():
                    parent = str(PurePosixPath(orig_posix).parent)
                    by_parent.setdefault(parent, []).append((PurePosixPath(orig_posix).name, dest_path))

                for info, rel in json_entries:
                    if cancel_event and cancel_event.is_set():
                        result.cancelled = True
                        break
                    parent_key = str(rel.parent)
                    siblings = by_parent.get(parent_key)
                    if not siblings:
                        continue
                    # Place JSON in the same directory as the extracted siblings
                    target_dir = siblings[0][1].parent
                    # Only keep JSONs that look like metadata sidecars (not huge arbitrary files)
                    if info.file_size > 512 * 1024:
                        continue
                    json_dest = target_dir / rel.name
                    try:
                        with zf.open(info, "r") as src, open(json_dest, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        result.sidecars_kept += 1
                    except Exception:
                        continue
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if progress_cb:
        progress_cb(
            100,
            "Importación completada" if not result.cancelled else "Importación cancelada",
            f"{result.extracted} importados, {result.duplicates_skipped} duplicados omitidos, {result.sidecars_kept} JSON",
        )

    return result


def import_uploaded_files(
    uploaded_files: Iterable[Any],
    config: RecapConfig,
    bucket: str = "sueltas",
    deduplicate: bool = True,
) -> ImportResult:
    """
    Save uploaded Flask FileStorage items into `config.input_dir / bucket`.
    Automatically extracts uploaded `.zip` archives and deduplicates media by SHA-256.
    """
    safe_bucket = sanitize_bucket_name(bucket)
    config.ensure_workspace()
    dest_dir = config.input_dir / safe_bucket
    dest_dir.mkdir(parents=True, exist_ok=True)

    combined = ImportResult(source="upload", bucket=safe_bucket)
    hash_index = LazyHashIndex(config.input_dir) if deduplicate else None
    tmp_dir = config.temp_dir / "web_upload"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        for idx, storage in enumerate(uploaded_files, start=1):
            raw_name = getattr(storage, "filename", "") or ""
            fname = Path(raw_name.replace("\\", "/")).name
            if not fname or fname.startswith("."):
                continue

            ext = Path(fname).suffix.lower()
            if ext == ".zip":
                tmp_zip = tmp_dir / f"upload_{idx}_{fname}"
                storage.save(str(tmp_zip))
                try:
                    sub_res = import_zip_archive(
                        tmp_zip, config, bucket=safe_bucket, deduplicate=deduplicate
                    )
                    combined.extracted += sub_res.extracted
                    combined.duplicates_skipped += sub_res.duplicates_skipped
                    combined.sidecars_kept += sub_res.sidecars_kept
                    combined.unsupported_skipped += sub_res.unsupported_skipped
                    combined.errors.extend(sub_res.errors)
                finally:
                    tmp_zip.unlink(missing_ok=True)
                continue

            if ext not in ALL_SUPPORTED_FORMATS and ext != ".json":
                combined.unsupported_skipped += 1
                continue

            tmp_file = tmp_dir / f"file_{idx}_{fname}"
            storage.save(str(tmp_file))

            if ext == ".json":
                shutil.move(str(tmp_file), str(dest_dir / fname))
                combined.sidecars_kept += 1
                continue

            size = tmp_file.stat().st_size
            digest = compute_file_hash(tmp_file)
            if hash_index is not None and hash_index.contains_or_add(size, digest):
                tmp_file.unlink(missing_ok=True)
                combined.duplicates_skipped += 1
            else:
                final_dest = _unique_destination(dest_dir / fname)
                shutil.move(str(tmp_file), str(final_dest))
                combined.extracted += 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return combined


def get_default_zip_search_dirs(config: RecapConfig) -> List[Path]:
    """Return existing user download/workspace directories where Google Photos ZIPs typically live."""
    home = Path.home()
    candidates = [
        config.project_root / "inbound",
        home / "Descargas",
        home / "Downloads",
        config.workspace_dir,
        config.project_root,
    ]
    seen: Set[Path] = set()
    existing: List[Path] = []
    for d in candidates:
        try:
            resolved = d.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            existing.append(resolved)
    return existing


def list_local_zip_files(config: RecapConfig, extra_dirs: Optional[List[Path]] = None) -> List[Dict[str, Any]]:
    """List `.zip` archives found in default download folders (sorted newest first)."""
    dirs = get_default_zip_search_dirs(config)
    if extra_dirs:
        for d in extra_dirs:
            p = Path(d).resolve()
            if p.is_dir() and p not in dirs:
                dirs.append(p)

    found: List[Dict[str, Any]] = []
    seen_files: Set[Path] = set()
    for folder in dirs:
        try:
            for item in folder.iterdir():
                if not item.is_file() or item.suffix.lower() != ".zip":
                    continue
                resolved = item.resolve()
                if resolved in seen_files:
                    continue
                seen_files.add(resolved)
                st = resolved.stat()
                found.append(
                    {
                        "name": resolved.name,
                        "path": str(resolved),
                        "folder": str(folder),
                        "size_bytes": st.st_size,
                        "size_mb": round(st.st_size / (1024 * 1024), 1),
                        "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime": st.st_mtime,
                    }
                )
        except OSError:
            continue

    found.sort(key=lambda x: x["mtime"], reverse=True)
    for item in found:
        item.pop("mtime", None)
    return found
