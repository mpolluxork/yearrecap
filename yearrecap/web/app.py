"""
Upgraded Flask web validator for reviewing dates, ordering, exclusions, and video clip starts.
"""
from __future__ import annotations

import hmac
import io
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from flask import Flask, Response, jsonify, render_template, request, send_file
from PIL import Image, ImageOps

from ..checkpoint import CheckpointManager
from ..config import RecapConfig
from ..media import (
    load_assignments,
    resolve_media_path,
    save_assignments,
    sync_assignments,
)
from ..reports import compute_stats, write_reports

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_SUPPORT = True
except ImportError:
    HEIF_SUPPORT = False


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


def create_app(config: RecapConfig, pin: Optional[str] = None) -> Flask:
    """Create a configured Flask app bound to a specific year's RecapConfig."""
    template_dir = Path(__file__).resolve().parent / "templates"
    app = Flask(__name__, template_folder=str(template_dir))
    app.config["RECAP_CONFIG"] = config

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

    @app.route("/")
    def index():
        return render_template("index.html", year=config.year)

    @app.route("/api/data")
    def get_data():
        assignments = load_assignments(config.assignment_file)
        sorted_data = dict(sorted(assignments.items()))
        stats = compute_stats(sorted_data, config)
        return jsonify(
            {
                "year": config.year,
                "assignments": sorted_data,
                "stats": stats,
            }
        )

    @app.route("/api/rescan", methods=["POST"])
    def rescan():
        try:
            assignments, summary = sync_assignments(config)
            write_reports(assignments, config)
            if summary.affected_months:
                cp = CheckpointManager(config.checkpoint_file)
                cp.invalidate_months(summary.affected_months)
            stats = compute_stats(assignments, config)
            return jsonify(
                {
                    "status": "success",
                    "added": summary.added_new,
                    "removed": summary.removed_deleted,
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

        # Accept either {"assignments": {...}} or raw assignments dict
        new_data = payload.get("assignments", payload)
        if not isinstance(new_data, dict):
            return jsonify({"status": "error", "message": "Formato de asignaciones inválido"}), 400

        try:
            old_data = load_assignments(config.assignment_file)
            changed_months = _detect_changed_months(old_data, new_data)

            save_assignments(new_data, config.assignment_file, backup=True)
            write_reports(new_data, config)

            invalidated: List[int] = []
            if changed_months:
                cp = CheckpointManager(config.checkpoint_file)
                invalidated = cp.invalidate_months(changed_months)

            stats = compute_stats(new_data, config)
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
        raw_path = request.args.get("path", "")
        if not raw_path:
            return "No path provided", 400

        resolved = resolve_media_path(raw_path, config.input_dir)
        input_root = config.input_dir.resolve()

        # Security: strictly restrict served files to the workspace input directory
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

        return send_file(resolved)

    return app


def run_validator(
    config: RecapConfig,
    host: str = "127.0.0.1",
    port: int = 5000,
    debug: bool = False,
    pin: Optional[str] = None,
) -> None:
    """Start the local Flask validator server."""
    config.ensure_workspace()
    if host not in ("127.0.0.1", "localhost", "::1") and not pin:
        logging.warning(
            "⚠️  Exponiendo el validador en la red (%s) sin --pin. "
            "Usa `--pin TU_CLAVE` para proteger el acceso en red local.",
            host,
        )
    app = create_app(config, pin=pin)
    print(f"🎨 Validador YearRecap {config.year}")
    print(f"   Workspace: {config.workspace_dir}")
    if pin:
        print("   🔒 Protección con PIN activa (HTTP Basic Auth; usuario cualquiera, contraseña = PIN)")
    print(f"   Abre http://{host}:{port} en tu navegador")
    app.run(host=host, port=port, debug=debug)
