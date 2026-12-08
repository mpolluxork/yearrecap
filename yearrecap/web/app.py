"""
YearRecap Studio — Full 5-step Wizard & Validator Flask backend.

Backward-compatible with all v2 validator endpoints (`/api/data`, `/api/save`, `/api/rescan`, `/media`)
while adding multi-year management, Google Photos ZIP import, drag-and-drop upload, live config
editing + Pillow card previews, SSE background jobs (`import`, `scan`, `build`, `download`, `mix`),
and video/audio playback.
"""
from __future__ import annotations

import hmac
import io
import json
import logging
import os
import platform
import shutil
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
from PIL import Image, ImageOps

from ..audio import (
    SUPPORTED_AUDIO_EXTS,
    add_audio_to_recap,
    create_urls_template,
    download_audio_from_urls,
    find_month_audio_file,
    parse_urls_file,
    save_urls_map,
)
from ..checkpoint import CheckpointManager
from ..config import MONTH_NAMES, RecapConfig, find_system_font
from ..hardware import detect_encoder
from ..importer import (
    import_uploaded_files,
    import_zip_archive,
    list_local_zip_files,
)
from ..jobs import JobConflictError, JobContext, JobManager
from ..media import (
    HEIF_SUPPORTED,
    load_assignments,
    resolve_media_path,
    save_assignments,
    sync_assignments,
)
from ..reports import compute_stats, write_reports
from ..video import VideoGenerator, render_title_card_image

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_SUPPORT = True
except ImportError:
    HEIF_SUPPORT = False


EDITABLE_CONFIG_TYPES: Dict[str, type] = {
    "width": int,
    "height": int,
    "fps": int,
    "crf": int,
    "preset": str,
    "video_encoder": str,
    "max_workers": int,
    "photo_duration": float,
    "video_duration": float,
    "gif_max_duration": float,
    "month_separator_duration": float,
    "fade_duration": float,
    "background_mode": str,
    "blur_radius": int,
    "blur_brightness": float,
    "ken_burns_enabled": bool,
    "ken_burns_zoom_min": float,
    "ken_burns_zoom_max": float,
    "ken_burns_easing": str,
    "intro_enabled": bool,
    "intro_duration": float,
    "intro_title": str,
    "intro_subtitle": str,
    "outro_enabled": bool,
    "outro_duration": float,
    "outro_title": str,
    "outro_subtitle": str,
    "outro_show_stats": bool,
    "month_separator_font_size": int,
    "month_separator_show_year": bool,
    "date_caption_enabled": bool,
    "date_caption_font_size": int,
    "date_caption_position": str,
    "preserve_video_audio": bool,
    "video_audio_volume": float,
    "audio_mix_mode": str,
    "music_volume": float,
    "audio_crossfade": float,
    "audio_global_fade": float,
}


def _detect_changed_months(
    old_data: Dict[str, List[Dict[str, Any]]],
    new_data: Dict[str, List[Dict[str, Any]]],
) -> Set[int]:
    """Compare old vs new assignments and return set of months (1-12) that changed."""
    changed: Set[int] = set()
    all_dates = set(old_data.keys()) | set(new_data.keys())
    for date_key in all_dates:
        if old_data.get(date_key) != new_data.get(date_key):
            try:
                month = int(date_key.split("-")[1])
                if 1 <= month <= 12:
                    changed.add(month)
            except (IndexError, ValueError):
                continue
    return changed


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def create_app(
    config: RecapConfig,
    pin: Optional[str] = None,
    initial_step: int = 1,
) -> Flask:
    """Create the YearRecap Studio Flask application."""
    template_dir = Path(__file__).resolve().parent / "templates"
    app = Flask(__name__, template_folder=str(template_dir))
    app.config["RECAP_CONFIG"] = config
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024  # 4 GiB upload cap for large batches

    job_manager = JobManager()
    app.config["JOB_MANAGER"] = job_manager

    # Detect whether the base config uses a non-default explicit workspace_dir
    default_ws_for_base = (config.project_root / "recaps" / str(config.year)).resolve()
    custom_workspace = config.workspace_dir.resolve() != default_ws_for_base

    doctor_cache: Dict[str, Any] = {}

    def _resolve_config(year_param: Optional[Any] = None) -> RecapConfig:
        if year_param is None or str(year_param).strip() == "":
            target_year = config.year
        else:
            try:
                target_year = int(year_param)
            except (TypeError, ValueError):
                target_year = config.year

        if custom_workspace and target_year == config.year:
            return RecapConfig.load(
                year=target_year,
                project_root=config.project_root,
                workspace_dir=config.workspace_dir,
            )
        return RecapConfig.load(year=target_year, project_root=config.project_root)

    def _list_available_years() -> List[int]:
        recaps_root = config.project_root / "recaps"
        years: Set[int] = {config.year}
        if recaps_root.is_dir():
            for p in recaps_root.iterdir():
                if p.is_dir() and p.name.isdigit() and 2000 <= int(p.name) <= 2100:
                    years.add(int(p.name))
        return sorted(years, reverse=True)

    if pin:
        @app.before_request
        def _require_pin():
            auth = request.authorization
            if auth and auth.password is not None and hmac.compare_digest(auth.password, pin):
                return None
            return Response(
                "Autenticación requerida (deja usuario vacío o cualquiera, y escribe el PIN en contraseña).",
                401,
                {"WWW-Authenticate": 'Basic realm="YearRecap"'},
            )

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------

    @app.route("/")
    def index():
        step = request.args.get("step", default=initial_step, type=int)
        year = request.args.get("year", default=config.year, type=int)
        step = max(1, min(5, step))
        return render_template("studio.html", year=year, initial_step=step)

    @app.route("/validator")
    def validator_shortcut():
        year = request.args.get("year", default=config.year, type=int)
        return render_template("studio.html", year=year, initial_step=2)

    # ------------------------------------------------------------------
    # System Doctor & Multi-Year Management
    # ------------------------------------------------------------------

    @app.route("/api/doctor")
    def api_doctor():
        if not doctor_cache:
            ffmpeg_path = shutil.which("ffmpeg")
            ffprobe_path = shutil.which("ffprobe")
            ytdlp_path = shutil.which("yt-dlp")
            enc_name = "unavailable"
            enc_hw = False
            if ffmpeg_path:
                enc = detect_encoder(preference="auto")
                enc_name = enc.name
                enc_hw = enc.is_hardware
            doctor_cache.update(
                {
                    "os": f"{platform.system()} {platform.release()}",
                    "cpu_cores": os.cpu_count() or 1,
                    "ffmpeg": bool(ffmpeg_path),
                    "ffprobe": bool(ffprobe_path),
                    "yt_dlp": bool(ytdlp_path),
                    "heif": HEIF_SUPPORTED,
                    "font_found": bool(find_system_font(bold=True)),
                    "encoder": enc_name,
                    "encoder_hardware": enc_hw,
                }
            )
        return jsonify(doctor_cache)

    @app.route("/api/years", methods=["GET"])
    def api_list_years():
        return jsonify({"years": _list_available_years(), "default_year": config.year})

    @app.route("/api/years", methods=["POST"])
    def api_create_year():
        payload = request.get_json(silent=True) or {}
        try:
            year = int(payload.get("year"))
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Año inválido"}), 400
        if year < 2000 or year > 2100:
            return jsonify({"status": "error", "message": "El año debe estar entre 2000 y 2100"}), 400

        cfg = _resolve_config(year)
        cfg.ensure_workspace()
        cfg.save_config_file(overwrite=False)
        create_urls_template(cfg.urls_file)
        return jsonify(
            {
                "status": "success",
                "year": year,
                "workspace": str(cfg.workspace_dir),
                "years": _list_available_years(),
            }
        )

    # ------------------------------------------------------------------
    # Step 1: Import (Google Photos ZIP + Uploads) & Scan
    # ------------------------------------------------------------------

    @app.route("/api/import/local-zips")
    def api_local_zips():
        cfg = _resolve_config(request.args.get("year"))
        cfg.ensure_workspace()
        return jsonify(
            {
                "input_dir": str(cfg.input_dir),
                "zips": list_local_zip_files(cfg),
            }
        )

    @app.route("/api/import/zip", methods=["POST"])
    def api_import_zip():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year"))
        zip_path_raw = (payload.get("zip_path") or "").strip()
        bucket = (payload.get("bucket") or "google_fotos").strip()
        deduplicate = _coerce_bool(payload.get("deduplicate", True))
        auto_scan = _coerce_bool(payload.get("auto_scan", True))

        if not zip_path_raw:
            return jsonify({"status": "error", "message": "Debes indicar la ruta de un archivo .zip"}), 400

        zip_path = Path(zip_path_raw).expanduser().resolve()
        if not zip_path.is_file() or zip_path.suffix.lower() != ".zip":
            return jsonify({"status": "error", "message": f"Archivo .zip no válido: {zip_path}"}), 400

        def _work(ctx: JobContext) -> Dict[str, Any]:
            res = import_zip_archive(
                zip_path,
                cfg,
                bucket=bucket,
                deduplicate=deduplicate,
                progress_cb=lambda pct, st, det: ctx.progress(int(pct * (0.8 if auto_scan else 1.0)), st, det),
                cancel_event=ctx.cancel_event,
            )
            out: Dict[str, Any] = {"import": res.to_dict()}
            if auto_scan and not res.cancelled:
                ctx.progress(85, "Escaneando fechas", "Actualizando asignaciones del año...")
                assignments, summary = sync_assignments(cfg)
                write_reports(assignments, cfg)
                if summary.affected_months:
                    cp = CheckpointManager(cfg.checkpoint_file)
                    cp.invalidate_months(summary.affected_months)
                out["scan"] = {
                    "added": summary.added_new,
                    "removed": summary.removed_deleted,
                    "skipped_wrong_year": summary.skipped_wrong_year,
                    "affected_months": sorted(summary.affected_months),
                }
                out["stats"] = compute_stats(assignments, cfg)
            return out

        try:
            job = job_manager.submit(cfg.year, "import_zip", _work)
            return jsonify({"status": "started", "job": job})
        except JobConflictError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 409

    @app.route("/api/import/upload", methods=["POST"])
    def api_import_upload():
        cfg = _resolve_config(request.form.get("year") or request.args.get("year"))
        bucket = request.form.get("bucket", "sueltas")
        deduplicate = _coerce_bool(request.form.get("deduplicate", "true"))
        auto_scan = _coerce_bool(request.form.get("auto_scan", "true"))

        files = request.files.getlist("files")
        if not files:
            return jsonify({"status": "error", "message": "No se recibieron archivos"}), 400

        res = import_uploaded_files(files, cfg, bucket=bucket, deduplicate=deduplicate)
        response: Dict[str, Any] = {"status": "success", "import": res.to_dict()}

        if auto_scan:
            assignments, summary = sync_assignments(cfg)
            write_reports(assignments, cfg)
            if summary.affected_months:
                cp = CheckpointManager(cfg.checkpoint_file)
                cp.invalidate_months(summary.affected_months)
            response["scan"] = {
                "added": summary.added_new,
                "removed": summary.removed_deleted,
                "skipped_wrong_year": summary.skipped_wrong_year,
                "affected_months": sorted(summary.affected_months),
            }
            response["stats"] = compute_stats(assignments, cfg)

        return jsonify(response)

    @app.route("/api/scan", methods=["POST"])
    def api_scan_async():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year"))
        force_rescan = _coerce_bool(payload.get("force", False))

        def _work(ctx: JobContext) -> Dict[str, Any]:
            cfg.ensure_workspace()
            ctx.progress(10, "Escaneando carpeta", str(cfg.input_dir))
            assignments, summary = sync_assignments(
                cfg, force_rescan=force_rescan, progress_cb=ctx.progress
            )
            ctx.progress(90, "Generando reportes", "Calendario y CSV")
            write_reports(assignments, cfg)
            if summary.affected_months:
                cp = CheckpointManager(cfg.checkpoint_file)
                cp.invalidate_months(summary.affected_months)
            return {
                "added": summary.added_new,
                "removed": summary.removed_deleted,
                "preserved": summary.preserved_existing,
                "skipped_wrong_year": summary.skipped_wrong_year,
                "affected_months": sorted(summary.affected_months),
                "stats": compute_stats(assignments, cfg),
            }

        try:
            job = job_manager.submit(cfg.year, "scan", _work)
            return jsonify({"status": "started", "job": job})
        except JobConflictError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 409

    # ------------------------------------------------------------------
    # Step 2: Curate & Validate (Backward-compatible routes)
    # ------------------------------------------------------------------

    @app.route("/api/data")
    def get_data():
        cfg = _resolve_config(request.args.get("year"))
        assignments = load_assignments(cfg.assignment_file)
        sorted_data = dict(sorted(assignments.items()))
        origins: Set[str] = set()
        for items in sorted_data.values():
            for item in items:
                if item.get("origin"):
                    origins.add(item["origin"])
        stats = compute_stats(sorted_data, cfg)
        return jsonify(
            {
                "year": cfg.year,
                "assignments": sorted_data,
                "stats": stats,
                "origins": sorted(origins),
            }
        )

    @app.route("/api/rescan", methods=["POST"])
    def rescan():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year") or request.args.get("year"))
        try:
            cfg.ensure_workspace()
            assignments, summary = sync_assignments(cfg)
            write_reports(assignments, cfg)
            if summary.affected_months:
                cp = CheckpointManager(cfg.checkpoint_file)
                cp.invalidate_months(summary.affected_months)
            stats = compute_stats(assignments, cfg)
            return jsonify(
                {
                    "status": "success",
                    "added": summary.added_new,
                    "removed": summary.removed_deleted,
                    "skipped_wrong_year": summary.skipped_wrong_year,
                    "affected_months": sorted(summary.affected_months),
                    "assignments": assignments,
                    "stats": stats,
                }
            )
        except Exception as exc:
            logging.exception("Error re-scanning media")
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.route("/api/save", methods=["POST"])
    def save_data():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"status": "error", "message": "Payload JSON inválido"}), 400

        cfg = _resolve_config(payload.get("year") or request.args.get("year"))
        new_data = payload.get("assignments", payload)
        if not isinstance(new_data, dict):
            return jsonify({"status": "error", "message": "Formato de asignaciones inválido"}), 400

        try:
            old_data = load_assignments(cfg.assignment_file)
            changed_months = _detect_changed_months(old_data, new_data)

            save_assignments(new_data, cfg.assignment_file, backup=True)
            write_reports(new_data, cfg)

            invalidated: List[int] = []
            if changed_months:
                cp = CheckpointManager(cfg.checkpoint_file)
                invalidated = cp.invalidate_months(changed_months)

            stats = compute_stats(new_data, cfg)
            return jsonify(
                {
                    "status": "success",
                    "message": "Cambios guardados correctamente",
                    "changed_months": sorted(changed_months),
                    "invalidated_months": invalidated,
                    "stats": stats,
                }
            )
        except Exception as exc:
            logging.exception("Error saving assignments")
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.route("/media")
    def serve_media():
        cfg = _resolve_config(request.args.get("year"))
        raw_path = request.args.get("path", "")
        if not raw_path:
            return "No path provided", 400

        resolved = resolve_media_path(raw_path, cfg.input_dir)
        input_root = cfg.input_dir.resolve()

        try:
            resolved.resolve().relative_to(input_root)
        except ValueError:
            return "Access denied: path outside input folder", 403

        if not resolved.is_file():
            return "File not found", 404

        if resolved.suffix.lower() in (".heic", ".heif"):
            if not HEIF_SUPPORT:
                return "HEIC support not available. Install pillow-heif.", 500
            try:
                with Image.open(resolved) as raw_img:
                    img = ImageOps.exif_transpose(raw_img)
                    if img.mode in ("RGBA", "LA", "P"):
                        img = img.convert("RGB")
                    elif img.mode != "RGB":
                        img = img.convert("RGB")
                    img.thumbnail((800, 800), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=85)
                    buf.seek(0)
                return send_file(buf, mimetype="image/jpeg")
            except Exception as exc:
                return f"Error converting HEIC: {exc}", 500

        return send_file(resolved, conditional=True)

    # ------------------------------------------------------------------
    # Step 3: Visual Config & Live Pillow Title Card Preview
    # ------------------------------------------------------------------

    @app.route("/api/config", methods=["GET"])
    def api_get_config():
        cfg = _resolve_config(request.args.get("year"))
        return jsonify({"year": cfg.year, "config": cfg.to_user_dict()})

    @app.route("/api/config", methods=["POST"])
    def api_save_config():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year") or request.args.get("year"))
        updates = payload.get("config", payload)
        if not isinstance(updates, dict):
            return jsonify({"status": "error", "message": "Formato de configuración inválido"}), 400

        sanitized: Dict[str, Any] = {}
        for key, expected_type in EDITABLE_CONFIG_TYPES.items():
            if key not in updates:
                continue
            val = updates[key]
            try:
                if expected_type is bool:
                    sanitized[key] = _coerce_bool(val)
                else:
                    sanitized[key] = expected_type(val)
            except (TypeError, ValueError):
                return jsonify({"status": "error", "message": f"Valor inválido para {key}: {val}"}), 400

        merged_cfg = RecapConfig.load(
            year=cfg.year,
            project_root=cfg.project_root,
            workspace_dir=cfg.workspace_dir if custom_workspace and cfg.year == config.year else None,
            overrides=sanitized,
        )
        merged_cfg.ensure_workspace()
        merged_cfg.save_config_file(overwrite=True)
        return jsonify({"status": "success", "config": merged_cfg.to_user_dict()})

    @app.route("/api/preview/card")
    def api_preview_card():
        cfg = _resolve_config(request.args.get("year"))
        kind = request.args.get("kind", "intro").lower()
        title = request.args.get("title")
        subtitle = request.args.get("subtitle")
        show_stats = _coerce_bool(request.args.get("show_stats", str(cfg.outro_show_stats)))
        show_year = _coerce_bool(request.args.get("show_year", str(cfg.month_separator_show_year)))

        footer = ""
        if kind == "month":
            month = max(1, min(12, request.args.get("month", 1, type=int)))
            t = title if title is not None else MONTH_NAMES[month - 1]
            s = subtitle if subtitle is not None else (str(cfg.year) if show_year else "")
            t_size = 44
        elif kind == "outro":
            t = title if title is not None else cfg.outro_title
            s = subtitle if subtitle is not None else cfg.outro_subtitle
            if show_stats:
                assignments = load_assignments(cfg.assignment_file)
                st = compute_stats(assignments, cfg)
                footer = f"{st['days_covered']} días  ·  {st['active_clips']} recuerdos"
            t_size = 48
        else:  # intro
            t = title if title is not None else cfg.intro_title
            s = subtitle if subtitle is not None else cfg.intro_subtitle
            t_size = 64

        img = render_title_card_image(
            (640, 360),
            title=t or str(cfg.year),
            subtitle=s or "",
            footer=footer,
            title_size=t_size,
            subtitle_size=20,
        )
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        buf.seek(0)
        return send_file(buf, mimetype="image/jpeg")

    # ------------------------------------------------------------------
    # Step 4: Build Video & Output Streaming
    # ------------------------------------------------------------------

    @app.route("/api/build/status")
    def api_build_status():
        cfg = _resolve_config(request.args.get("year"))
        assignments = load_assignments(cfg.assignment_file)
        stats = compute_stats(assignments, cfg)
        cp = CheckpointManager(cfg.checkpoint_file)

        months_info: List[Dict[str, Any]] = []
        for m in range(1, 13):
            mv = cfg.month_video_file(m)
            has_vid = mv.is_file()
            m_stat = stats["months"][m - 1]
            months_info.append(
                {
                    "month": m,
                    "name": MONTH_NAMES[m - 1],
                    "active_clips": m_stat["media_count"],
                    "days_covered": m_stat["days_covered"],
                    "has_video": has_vid,
                    "is_complete": cp.is_month_complete(m) and has_vid,
                    "video_url": f"/output/{cfg.year}/{mv.name}" if has_vid else None,
                    "size_mb": round(mv.stat().st_size / (1024 * 1024), 1) if has_vid else 0,
                }
            )

        fv = cfg.final_video_file
        fva = cfg.final_video_with_audio_file
        return jsonify(
            {
                "year": cfg.year,
                "months": months_info,
                "final_video": {
                    "exists": fv.is_file(),
                    "name": fv.name,
                    "url": f"/output/{cfg.year}/{fv.name}" if fv.is_file() else None,
                    "size_mb": round(fv.stat().st_size / (1024 * 1024), 1) if fv.is_file() else 0,
                },
                "final_video_with_audio": {
                    "exists": fva.is_file(),
                    "name": fva.name,
                    "url": f"/output/{cfg.year}/{fva.name}" if fva.is_file() else None,
                    "size_mb": round(fva.stat().st_size / (1024 * 1024), 1) if fva.is_file() else 0,
                },
                "active_job": job_manager.get_active_job_for_year(cfg.year),
            }
        )

    @app.route("/api/build", methods=["POST"])
    def api_start_build():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year"))
        months = payload.get("months")
        if months is not None:
            try:
                months = [int(m) for m in months if 1 <= int(m) <= 12]
            except (TypeError, ValueError):
                return jsonify({"status": "error", "message": "Lista de meses inválida"}), 400
        rescan_first = _coerce_bool(payload.get("rescan", False))

        def _work(ctx: JobContext) -> Dict[str, Any]:
            cfg.ensure_workspace()
            if rescan_first:
                ctx.progress(2, "Sincronizando carpeta input/", "Detectando archivos nuevos...")
                assignments, summary = sync_assignments(cfg)
                write_reports(assignments, cfg)
                if summary.affected_months:
                    cp = CheckpointManager(cfg.checkpoint_file)
                    cp.invalidate_months(summary.affected_months)
            gen = VideoGenerator(cfg)
            final_path = gen.build_year(
                months_to_force=months or None,
                progress_cb=ctx.progress,
                cancel_event=ctx.cancel_event,
            )
            return {
                "final_video": final_path.name,
                "url": f"/output/{cfg.year}/{final_path.name}",
            }

        try:
            job = job_manager.submit(cfg.year, "build", _work)
            return jsonify({"status": "started", "job": job})
        except JobConflictError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 409

    @app.route("/output/<int:year>/<path:filename>")
    def serve_output_video(year: int, filename: str):
        cfg = _resolve_config(year)
        target = (cfg.output_dir / filename).resolve()
        try:
            target.relative_to(cfg.output_dir.resolve())
        except ValueError:
            return "Access denied", 403
        if not target.is_file():
            return "File not found", 404
        return send_file(target, conditional=True)

    # ------------------------------------------------------------------
    # Step 5: Audio URLs, Local Upload, yt-dlp Download & Ducking Mix
    # ------------------------------------------------------------------

    @app.route("/api/audio/status")
    def api_audio_status():
        cfg = _resolve_config(request.args.get("year"))
        url_map = parse_urls_file(cfg.urls_file)
        tracks: List[Dict[str, Any]] = []
        for m in range(1, 13):
            f = find_month_audio_file(m, cfg.audio_dir)
            tracks.append(
                {
                    "month": m,
                    "name": MONTH_NAMES[m - 1],
                    "url": url_map.get(m, ""),
                    "has_file": f is not None,
                    "filename": f.name if f else None,
                    "audio_url": f"/audio/{cfg.year}/{f.name}" if f else None,
                }
            )
        fv = cfg.final_video_file
        fva = cfg.final_video_with_audio_file
        return jsonify(
            {
                "year": cfg.year,
                "tracks": tracks,
                "mix_config": {
                    "preserve_video_audio": cfg.preserve_video_audio,
                    "audio_mix_mode": cfg.audio_mix_mode,
                    "music_volume": cfg.music_volume,
                    "video_audio_volume": cfg.video_audio_volume,
                    "audio_crossfade": cfg.audio_crossfade,
                    "audio_global_fade": cfg.audio_global_fade,
                },
                "base_video_ready": fv.is_file(),
                "final_video_with_audio": {
                    "exists": fva.is_file(),
                    "name": fva.name,
                    "url": f"/output/{cfg.year}/{fva.name}" if fva.is_file() else None,
                    "size_mb": round(fva.stat().st_size / (1024 * 1024), 1) if fva.is_file() else 0,
                },
            }
        )

    @app.route("/api/audio/urls", methods=["POST"])
    def api_save_audio_urls():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year"))
        raw_urls = payload.get("urls", {})
        if not isinstance(raw_urls, dict):
            return jsonify({"status": "error", "message": "Formato de URLs inválido"}), 400
        cleaned: Dict[int, str] = {}
        for k, v in raw_urls.items():
            try:
                m = int(k)
            except (TypeError, ValueError):
                continue
            if 1 <= m <= 12 and isinstance(v, str) and v.strip():
                cleaned[m] = v.strip()
        save_urls_map(cfg.urls_file, cleaned)
        return jsonify({"status": "success", "saved_count": len(cleaned)})

    @app.route("/api/audio/upload", methods=["POST"])
    def api_upload_audio():
        cfg = _resolve_config(request.form.get("year") or request.args.get("year"))
        try:
            month = int(request.form.get("month", 0))
        except (TypeError, ValueError):
            month = 0
        if not (1 <= month <= 12):
            return jsonify({"status": "error", "message": "Mes inválido (1-12)"}), 400

        file = request.files.get("file")
        if not file or not file.filename:
            return jsonify({"status": "error", "message": "No se recibió archivo de audio"}), 400

        ext = Path(file.filename).suffix.lower()
        if ext not in SUPPORTED_AUDIO_EXTS:
            return jsonify({"status": "error", "message": f"Formato no soportado: {ext}"}), 400

        cfg.audio_dir.mkdir(parents=True, exist_ok=True)
        # Remove previous audio file for this month to avoid conflicting matches
        prev = find_month_audio_file(month, cfg.audio_dir)
        if prev and prev.is_file():
            prev.unlink()

        dest = cfg.audio_dir / f"{month:02d}{ext}"
        file.save(str(dest))
        return jsonify(
            {
                "status": "success",
                "month": month,
                "filename": dest.name,
                "audio_url": f"/audio/{cfg.year}/{dest.name}",
            }
        )

    @app.route("/api/audio/download", methods=["POST"])
    def api_download_audio():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year"))
        force = _coerce_bool(payload.get("force", False))

        def _work(ctx: JobContext) -> Dict[str, Any]:
            ok, failed = download_audio_from_urls(
                cfg,
                force=force,
                progress_cb=ctx.progress,
                cancel_event=ctx.cancel_event,
            )
            return {"downloaded": ok, "failed": failed}

        try:
            job = job_manager.submit(cfg.year, "download_audio", _work)
            return jsonify({"status": "started", "job": job})
        except JobConflictError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 409

    @app.route("/api/audio/mix", methods=["POST"])
    def api_mix_audio():
        payload = request.get_json(silent=True) or {}
        cfg = _resolve_config(payload.get("year"))

        # Persist any updated mix preferences sent with the request
        mix_overrides: Dict[str, Any] = {}
        for k in (
            "preserve_video_audio",
            "audio_mix_mode",
            "music_volume",
            "video_audio_volume",
            "audio_crossfade",
            "audio_global_fade",
        ):
            if k in payload:
                expected = EDITABLE_CONFIG_TYPES[k]
                mix_overrides[k] = _coerce_bool(payload[k]) if expected is bool else expected(payload[k])

        if mix_overrides:
            cfg = RecapConfig.load(
                year=cfg.year,
                project_root=cfg.project_root,
                workspace_dir=cfg.workspace_dir if custom_workspace and cfg.year == config.year else None,
                overrides=mix_overrides,
            )
            cfg.save_config_file(overwrite=True)

        def _work(ctx: JobContext) -> Dict[str, Any]:
            out = add_audio_to_recap(
                cfg,
                progress_cb=ctx.progress,
                cancel_event=ctx.cancel_event,
            )
            return {
                "filename": out.name,
                "url": f"/output/{cfg.year}/{out.name}",
            }

        try:
            job = job_manager.submit(cfg.year, "audio", _work)
            return jsonify({"status": "started", "job": job})
        except JobConflictError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 409

    @app.route("/audio/<int:year>/<path:filename>")
    def serve_audio_file(year: int, filename: str):
        cfg = _resolve_config(year)
        target = (cfg.audio_dir / filename).resolve()
        try:
            target.relative_to(cfg.audio_dir.resolve())
        except ValueError:
            return "Access denied", 403
        if not target.is_file():
            return "File not found", 404
        return send_file(target, conditional=True)

    # ------------------------------------------------------------------
    # Background Jobs & SSE Stream
    # ------------------------------------------------------------------

    @app.route("/api/jobs")
    def api_list_jobs():
        year = request.args.get("year", type=int)
        return jsonify({"jobs": job_manager.list_jobs(year=year)})

    @app.route("/api/jobs/<job_id>")
    def api_get_job(job_id: str):
        job = job_manager.get_job(job_id)
        if not job:
            return jsonify({"status": "error", "message": "Job not found"}), 404
        return jsonify(job)

    @app.route("/api/jobs/<job_id>/stream")
    def api_stream_job(job_id: str):
        if not job_manager.get_job(job_id):
            return jsonify({"status": "error", "message": "Job not found"}), 404
        return Response(
            stream_with_context(job_manager.stream_sse(job_id)),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
    def api_cancel_job(job_id: str):
        ok = job_manager.cancel(job_id)
        if not ok:
            return jsonify({"status": "error", "message": "No se pudo cancelar (ya terminó o no existe)"}), 400
        return jsonify({"status": "cancelling"})

    return app


def run_validator(
    config: RecapConfig,
    host: str = "127.0.0.1",
    port: int = 5000,
    debug: bool = False,
    pin: Optional[str] = None,
    initial_step: int = 2,
    open_browser: bool = False,
) -> None:
    """Start the YearRecap Studio / Validator Flask server."""
    config.ensure_workspace()
    if host not in ("127.0.0.1", "localhost", "::1") and not pin:
        logging.warning(
            "⚠️  Exponiendo YearRecap Studio en la red (%s) sin --pin. "
            "Usa `--pin TU_CLAVE` para proteger el acceso en red local.",
            host,
        )
    app = create_app(config, pin=pin, initial_step=initial_step)
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = f"http://{display_host}:{port}"
    print(f"🎬 YearRecap Studio — {config.year}")
    print(f"   Workspace: {config.workspace_dir}")
    if pin:
        print("   🔒 Protección con PIN activa (HTTP Basic Auth; usuario cualquiera, contraseña = PIN)")
    print(f"   Abre {url} en tu navegador")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    app.run(host=host, port=port, debug=debug, threaded=True)
