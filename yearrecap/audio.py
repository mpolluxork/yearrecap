"""
Audio downloading (yt-dlp) and soundtrack mixing for YearRecap v2.

Features:
- Strict month-prefix audio matching (01.mp3, 01_song.mp3, etc.).
- Automatic intro/outro duration alignment with first/last active months.
- Accurate crossfade compensation even when not all 12 months are present.
- Loops songs smoothly if a month is longer than the track.
- 3 mixing modes:
    * "duck"       : Smooth sidechain compression lowers music automatically whenever
                     original video clips have voices/ambient sound.
    * "blend"      : Constant-volume blend of music + original clip audio.
    * "music_only" : Replaces video audio with music only.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .config import MONTH_NAMES, RecapConfig
from .jobs import JobCancelledError


SUPPORTED_AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac"}


def has_any_audio_files(audio_dir: Path) -> bool:
    """Return True if audio_dir contains at least one supported audio file."""
    if not audio_dir.exists():
        return False
    return any(
        p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTS
        for p in audio_dir.iterdir()
    )


def create_urls_template(urls_file: Path) -> Path:
    """Create a commented urls.txt template if it does not exist."""
    urls_file.parent.mkdir(parents=True, exist_ok=True)
    if not urls_file.exists():
        content = (
            "# URLs de YouTube (una por línea, en orden de Enero a Diciembre: 01..12)\n"
            "# Ejemplo:\n"
            "# https://www.youtube.com/watch?v=dQw4w9WgXcQ\n"
        )
        urls_file.write_text(content, encoding="utf-8")
    return urls_file


def parse_urls_file(urls_file: Path) -> Dict[int, str]:
    """
    Parse urls.txt into {month_num (1..12): url}.
    Supports both explicit month prefixes (`06: https://...`) and legacy sequential lines.
    """
    if not urls_file.exists():
        return {}
    mapping: Dict[int, str] = {}
    seq_idx = 1
    for raw in urls_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(\d{1,2})\s*[:=]\s*(https?://\S+)$", line)
        if m:
            month_num = int(m.group(1))
            if 1 <= month_num <= 12:
                mapping[month_num] = m.group(2).strip()
            continue
        if seq_idx <= 12:
            mapping[seq_idx] = line
            seq_idx += 1
    return mapping


def save_urls_map(urls_file: Path, urls_by_month: Dict[int, str]) -> Path:
    """Persist per-month YouTube URLs cleanly using explicit `MM: URL` format."""
    urls_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# URLs de YouTube por mes (01..12)",
        "# Formato: MM: https://www.youtube.com/watch?v=...",
    ]
    for m in range(1, 13):
        url = (urls_by_month.get(m) or "").strip()
        if url:
            lines.append(f"{m:02d}: {url}")
    urls_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return urls_file


def download_audio_from_urls(
    config: RecapConfig,
    force: bool = False,
    progress_cb: Optional[Callable[[int, str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[int, int]:
    """Download 01.mp3 .. 12.mp3 from workspace urls.txt using yt-dlp."""
    if shutil.which("yt-dlp") is None:
        raise RuntimeError(
            "yt-dlp no está instalado o no está en el PATH. Instálalo con: pip install yt-dlp"
        )

    if not config.urls_file.exists():
        create_urls_template(config.urls_file)
        raise FileNotFoundError(
            f"No existía {config.urls_file}. Se creó una plantilla; agrega tus URLs y vuelve a correr."
        )

    url_map = parse_urls_file(config.urls_file)
    if not url_map:
        raise ValueError(f"No hay URLs válidas en {config.urls_file}.")

    config.audio_dir.mkdir(parents=True, exist_ok=True)
    success = 0
    failed = 0
    items = sorted(url_map.items())

    for pos, (month_num, url) in enumerate(items, start=1):
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Descarga cancelada por el usuario.")

        target_mp3 = config.audio_dir / f"{month_num:02d}.mp3"
        pct = int(((pos - 1) / len(items)) * 100)
        if target_mp3.exists() and not force:
            logging.info(f"[{pos}/{len(items)}] ✓ Ya existe {target_mp3.name}, omitiendo (usa --force para re-descargar)")
            if progress_cb:
                progress_cb(pct, f"Descargando música ({pos}/{len(items)})", f"{target_mp3.name} ya existe")
            success += 1
            continue

        logging.info(f"[{pos}/{len(items)}] Descargando {target_mp3.name} desde {url[:65]}...")
        if progress_cb:
            progress_cb(pct, f"Descargando {target_mp3.name} ({pos}/{len(items)})", url[:60])
        cmd = [
            "yt-dlp",
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "-o", str(config.audio_dir / f"{month_num:02d}.%(ext)s"),
            "--no-playlist",
            "--no-update",
            url,
        ]
        res = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
        if res.stderr:
            sys.stderr.write(res.stderr)
        # yt-dlp can exit 0 without producing a file; trust only the file on disk.
        if res.returncode == 0 and target_mp3.is_file():
            success += 1
        else:
            errors = [ln for ln in (res.stderr or "").splitlines() if ln.startswith("ERROR")]
            reason = errors[-1] if errors else f"yt-dlp terminó con código {res.returncode} sin generar {target_mp3.name}"
            logging.error(f"  ❌ Falló la descarga del mes {month_num:02d}: {reason}")
            if progress_cb:
                progress_cb(pct, f"Falló {target_mp3.name}", reason[:120])
            failed += 1

    if progress_cb:
        progress_cb(100, "Descarga finalizada", f"{success} exitosos, {failed} fallidos")
    if failed and not success:
        raise RuntimeError(
            f"No se pudo descargar ninguna canción ({failed} fallidas). "
            "Revisa los logs; si dice 'HTTP Error 403', actualiza yt-dlp: pip install -U yt-dlp"
        )
    return success, failed


def find_month_audio_file(month: int, audio_dir: Path) -> Optional[Path]:
    """
    Match audio file for a month (1-12) strictly by leading month number:
    e.g. '01.mp3', '01_song.mp3', '01 - Track.m4a', '1_enero.mp3'.
    Avoids false matches like 'track_101.mp3' for month 1.
    """
    if not audio_dir.exists():
        return None

    padded = f"{month:02d}"
    candidates = sorted(
        p for p in audio_dir.iterdir()
        if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTS
    )

    # Priority 1: exact stem match ("01.mp3")
    for p in candidates:
        if p.stem == padded:
            return p

    # Priority 2: leading padded prefix followed by separator ("01_...", "01-...", "01 ...")
    pattern_padded = re.compile(rf"^{padded}(?:[\s._-]|$)")
    for p in candidates:
        if pattern_padded.match(p.stem):
            return p

    # Priority 3: non-padded month number followed by separator ("1_...", "1 - ...")
    pattern_plain = re.compile(rf"^{month}(?:[\s._-]|$)")
    for p in candidates:
        if pattern_plain.match(p.stem):
            return p

    return None


def probe_media_duration(filepath: Path, ffprobe_bin: str = "ffprobe") -> float:
    """Return media duration in seconds via ffprobe."""
    cmd = [
        ffprobe_bin,
        "-v", "quiet",
        "-show_entries", "format=duration",
        "-of", "json",
        str(filepath),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=15)
    data = json.loads(res.stdout)
    return float(data["format"]["duration"])


def video_has_audio_stream(filepath: Path, ffprobe_bin: str = "ffprobe") -> bool:
    """Return True if the video file contains at least one audio stream."""
    cmd = [
        ffprobe_bin,
        "-v", "quiet",
        "-select_streams", "a",
        "-show_entries", "stream=codec_type",
        "-of", "json",
        str(filepath),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if res.returncode != 0 or not res.stdout:
        return False
    data = json.loads(res.stdout)
    return bool(data.get("streams"))


def compute_segment_durations(
    month_durations: Dict[int, float],
    intro_duration: float = 0.0,
    outro_duration: float = 0.0,
    crossfade: float = 1.5,
) -> List[Tuple[int, float, float]]:
    """
    Compute (month, target_duration, extract_duration) for each present month.
    - Adds intro_duration to the first present month.
    - Adds outro_duration to the last present month.
    - Adds crossfade compensation to every segment EXCEPT the last present month.
    """
    months = sorted(month_durations.keys())
    if not months:
        return []

    result: List[Tuple[int, float, float]] = []
    for idx, month in enumerate(months):
        target = month_durations[month]
        if idx == 0:
            target += intro_duration
        if idx == len(months) - 1:
            target += outro_duration
        compensation = 0.0 if idx == len(months) - 1 else crossfade
        result.append((month, target, target + compensation))
    return result


def build_crossfade_command(
    segment_files: List[Path],
    output_file: Path,
    crossfade: float,
    global_fade: float,
    total_duration_hint: Optional[float] = None,
    sample_rate: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
) -> List[str]:
    """Build single FFmpeg command that crossfades segments AND applies global fade in/out."""
    if not segment_files:
        raise ValueError("No hay segmentos de audio para concatenar.")

    inputs: List[str] = []
    for seg in segment_files:
        inputs.extend(["-i", str(seg)])

    filter_parts: List[str] = []
    if len(segment_files) == 1:
        last_label = "[0:a]"
    else:
        cur = "[0:a]"
        for i in range(1, len(segment_files)):
            nxt = f"[{i}:a]"
            out = f"[a{i}]"
            filter_parts.append(f"{cur}{nxt}acrossfade=d={crossfade:.3f}:c1=tri:c2=tri{out}")
            cur = out
        last_label = cur

    # Apply global fade-in (and fade-out if total duration is known and long enough)
    fade_filters = []
    if global_fade > 0:
        fade_filters.append(f"afade=t=in:st=0:d={global_fade:.3f}")
        if total_duration_hint and total_duration_hint > global_fade * 2:
            fade_out_st = max(0.0, total_duration_hint - global_fade)
            fade_filters.append(f"afade=t=out:st={fade_out_st:.3f}:d={global_fade:.3f}")

    if fade_filters:
        filter_parts.append(f"{last_label}{','.join(fade_filters)}[final]")
        final_map = "[final]"
    else:
        final_map = last_label

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        *inputs,
    ]
    if filter_parts:
        cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", final_map])
    else:
        cmd.extend(["-map", "0:a"])

    cmd.extend(
        [
            "-c:a", "aac",
            "-ar", str(sample_rate),
            "-ac", "2",
            "-b:a", "256k",
            str(output_file),
        ]
    )
    return cmd


def build_merge_audio_video_command(
    video_path: Path,
    music_path: Path,
    output_path: Path,
    config: RecapConfig,
    has_original_audio: bool = True,
    ffmpeg_bin: str = "ffmpeg",
) -> List[str]:
    """
    Build FFmpeg command to merge the final video (-c:v copy) with the soundtrack.
    Supports 'duck' (sidechain compression), 'blend', and 'music_only'.
    """
    mode = (config.audio_mix_mode or "duck").lower()
    if not config.preserve_video_audio or not has_original_audio:
        mode = "music_only"

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(video_path),
        "-i", str(music_path),
    ]

    if mode == "music_only":
        cmd.extend(
            [
                "-c:v", "copy",
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-af", f"volume={config.music_volume:.3f}",
            ]
        )
    elif mode == "blend":
        fc = (
            f"[0:a]aresample={config.audio_sample_rate},aformat=channel_layouts=stereo,"
            f"volume={config.video_audio_volume:.3f}[orig];"
            f"[1:a]aresample={config.audio_sample_rate},aformat=channel_layouts=stereo,"
            f"volume={config.music_volume:.3f}[music];"
            f"[music][orig]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95[aout]"
        )
        cmd.extend(["-filter_complex", fc, "-c:v", "copy", "-map", "0:v:0", "-map", "[aout]"])
    else:  # "duck" (default)
        fc = (
            f"[0:a]aresample={config.audio_sample_rate},aformat=channel_layouts=stereo,"
            f"volume={config.video_audio_volume:.3f},asplit=2[orig_sc][orig_mix];"
            f"[1:a]aresample={config.audio_sample_rate},aformat=channel_layouts=stereo,"
            f"volume={config.music_volume:.3f}[music];"
            f"[music][orig_sc]sidechaincompress=threshold={config.duck_threshold:.4f}:"
            f"ratio={config.duck_ratio:.2f}:attack=80:release=400[music_ducked];"
            f"[music_ducked][orig_mix]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95[aout]"
        )
        cmd.extend(["-filter_complex", fc, "-c:v", "copy", "-map", "0:v:0", "-map", "[aout]"])

    cmd.extend(
        [
            "-c:a", "aac",
            "-ar", str(config.audio_sample_rate),
            "-ac", str(config.audio_channels),
            "-b:a", config.audio_bitrate,
            "-shortest",
            "-movflags", "+faststart",
            str(output_path),
        ]
    )
    return cmd


def extract_audio_segment(
    input_audio: Path,
    output_audio: Path,
    extract_duration: float,
    seed: int,
    sample_rate: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> None:
    """Extract a deterministic (or looped if shorter) audio segment in uniform AAC format."""
    audio_dur = probe_media_duration(input_audio, ffprobe_bin)
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]

    if audio_dur > extract_duration:
        rng = random.Random(seed)
        max_start = audio_dur - extract_duration
        start_time = rng.uniform(0.0, max_start)
        cmd.extend(["-ss", f"{start_time:.3f}", "-i", str(input_audio)])
        logging.info(f"   ✓ {input_audio.name}: {extract_duration:.1f}s (desde {start_time:.1f}s)")
    else:
        # Loop gracefully if the track is shorter than the month's video
        cmd.extend(["-stream_loop", "-1", "-i", str(input_audio)])
        logging.info(f"   ✓ {input_audio.name}: {extract_duration:.1f}s (loop activado)")

    cmd.extend(
        [
            "-t", f"{extract_duration:.3f}",
            "-ar", str(sample_rate),
            "-ac", "2",
            "-c:a", "aac",
            "-b:a", "256k",
            str(output_audio),
        ]
    )
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Error extrayendo audio {input_audio.name}: {res.stderr.strip()[:400]}")


def generate_silent_audio_segment(
    output_audio: Path,
    duration: float,
    sample_rate: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
) -> None:
    """Generate a silent AAC segment so months without a song never desync subsequent months."""
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-f", "lavfi",
        "-t", f"{duration:.3f}",
        "-i", f"anullsrc=channel_layout=stereo:sample_rate={sample_rate}",
        "-c:a", "aac",
        "-ar", str(sample_rate),
        "-ac", "2",
        "-b:a", "256k",
        str(output_audio),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Error generando segmento silencioso: {res.stderr.strip()[:400]}")


def add_audio_to_recap(
    config: RecapConfig,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    progress_cb: Optional[Callable[[int, str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """Build synchronized monthly soundtrack with crossfade and mix it with the final recap video."""
    video_in = config.final_video_file
    if not video_in.exists():
        raise FileNotFoundError(
            f"No se encontró el video base: {video_in}. Ejecuta primero `recap.py build`."
        )

    temp_audio_dir = config.temp_dir / "audio_mix"
    temp_audio_dir.mkdir(parents=True, exist_ok=True)

    if progress_cb:
        progress_cb(5, "Midiendo videos mensuales", "Calculando duración exacta por mes...")

    # 1. Measure each existing monthly video
    month_durations: Dict[int, float] = {}
    for m in range(1, 13):
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Cancelado")
        mv = config.month_video_file(m)
        if mv.exists():
            dur = probe_media_duration(mv, ffprobe_bin)
            month_durations[m] = dur
            logging.info(f"  {MONTH_NAMES[m - 1]}: {dur:.1f}s")

    if not month_durations:
        raise RuntimeError(f"No se encontraron videos mensuales en {config.output_dir}.")

    intro_d = config.intro_duration if config.intro_enabled else 0.0
    outro_d = config.outro_duration if config.outro_enabled else 0.0

    plan = compute_segment_durations(
        month_durations,
        intro_duration=intro_d,
        outro_duration=outro_d,
        crossfade=config.audio_crossfade,
    )

    # 2. Extract segments for every present month (inserting silence if a month lacks a song
    #    so subsequent months stay strictly aligned with their month separators)
    matched_audio: Dict[int, Optional[Path]] = {
        month: find_month_audio_file(month, config.audio_dir)
        for month, _, _ in plan
    }
    if not any(matched_audio.values()):
        raise FileNotFoundError(
            f"No se encontraron archivos de audio (01.mp3..12.mp3) en {config.audio_dir}."
        )

    segments: List[Path] = []
    expected_total = 0.0
    for idx, (month, target_dur, extract_dur) in enumerate(plan, start=1):
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Cancelado")
        audio_file = matched_audio[month]
        seg_out = temp_audio_dir / f"seg_{month:02d}.m4a"
        if progress_cb:
            pct = 10 + int((idx / len(plan)) * 45)
            progress_cb(pct, f"Preparando audio · {MONTH_NAMES[month - 1]}", f"{extract_dur:.1f}s")
        if audio_file is None:
            logging.warning(
                f"⚠️ Sin archivo de audio para {MONTH_NAMES[month - 1]} ({month:02d}.mp3) en {config.audio_dir} — "
                f"insertando {extract_dur:.1f}s de silencio para mantener la sincronía."
            )
            generate_silent_audio_segment(
                seg_out,
                extract_dur,
                sample_rate=config.audio_sample_rate,
                ffmpeg_bin=ffmpeg_bin,
            )
        else:
            extract_audio_segment(
                audio_file,
                seg_out,
                extract_dur,
                seed=config.random_seed + month * 100,
                sample_rate=config.audio_sample_rate,
                ffmpeg_bin=ffmpeg_bin,
                ffprobe_bin=ffprobe_bin,
            )
        segments.append(seg_out)
        expected_total += target_dur

    # 3. Crossfade + global fade in/out
    if cancel_event and cancel_event.is_set():
        raise JobCancelledError("Cancelado")
    if progress_cb:
        progress_cb(65, "Uniendo canciones con crossfade", f"{len(segments)} segmentos")
    soundtrack = temp_audio_dir / "soundtrack.m4a"
    cf_cmd = build_crossfade_command(
        segments,
        soundtrack,
        crossfade=config.audio_crossfade,
        global_fade=config.audio_global_fade,
        total_duration_hint=expected_total,
        sample_rate=config.audio_sample_rate,
        ffmpeg_bin=ffmpeg_bin,
    )
    res = subprocess.run(cf_cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Error al unir audios con crossfade: {res.stderr.strip()[:500]}")

    # 4. Merge soundtrack with video (duck / blend / music_only)
    if cancel_event and cancel_event.is_set():
        raise JobCancelledError("Cancelado")
    if progress_cb:
        progress_cb(82, "Mezclando música con video", f"Modo: {config.audio_mix_mode}")
    has_orig = video_has_audio_stream(video_in, ffprobe_bin)
    video_out = config.final_video_with_audio_file
    tmp_out = video_out.with_suffix(".tmp.mp4")

    merge_cmd = build_merge_audio_video_command(
        video_in,
        soundtrack,
        tmp_out,
        config=config,
        has_original_audio=has_orig,
        ffmpeg_bin=ffmpeg_bin,
    )
    logging.info(f"🎛️ Mezclando audio (modo={config.audio_mix_mode}, video_audio={has_orig})...")
    res = subprocess.run(merge_cmd, capture_output=True, text=True)
    if res.returncode != 0:
        if tmp_out.exists():
            tmp_out.unlink()
        raise RuntimeError(f"Error mezclando audio y video: {res.stderr.strip()[:500]}")

    os.replace(tmp_out, video_out)
    shutil.rmtree(temp_audio_dir, ignore_errors=True)
    logging.info(f"✨ Video con audio listo: {video_out}")
    if progress_cb:
        progress_cb(100, "Video con música listo", video_out.name)
    return video_out
