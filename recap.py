#!/usr/bin/env python3
"""
YearRecap v2 — Unified CLI for generating commemorative year-in-review videos.

Examples:
    python recap.py doctor
    python recap.py init --year 2026
    python recap.py scan --year 2026
    python recap.py validate --year 2026
    python recap.py build --year 2026
    python recap.py build --year 2026 --months 7 11
    python recap.py download-audio --year 2026
    python recap.py audio --year 2026 --mix duck
    python recap.py run --year 2026
"""
from __future__ import annotations

import argparse
import datetime
import logging
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Dict, Any

from yearrecap import __version__
from yearrecap.audio import (
    add_audio_to_recap,
    create_urls_template,
    download_audio_from_urls,
    has_any_audio_files,
)
from yearrecap.checkpoint import CheckpointManager
from yearrecap.config import RecapConfig, find_system_font, setup_logging
from yearrecap.hardware import detect_encoder
from yearrecap.importer import import_zip_archive
from yearrecap.media import HEIF_SUPPORTED, sync_assignments
from yearrecap.reports import write_reports
from yearrecap.video import VideoGenerator
from yearrecap.web.app import run_validator


def _default_year() -> int:
    return datetime.date.today().year


def _load_cfg(args: argparse.Namespace) -> RecapConfig:
    overrides: Dict[str, Any] = {}
    if getattr(args, "encoder", None):
        overrides["video_encoder"] = args.encoder
    if getattr(args, "bg", None):
        overrides["background_mode"] = args.bg
    if getattr(args, "workers", None) is not None:
        overrides["max_workers"] = args.workers
    if getattr(args, "no_intro", False):
        overrides["intro_enabled"] = False
    if getattr(args, "no_outro", False):
        overrides["outro_enabled"] = False
    if getattr(args, "no_video_audio", False):
        overrides["preserve_video_audio"] = False
    if getattr(args, "mix", None):
        overrides["audio_mix_mode"] = args.mix
    if getattr(args, "log_level", None):
        overrides["log_level"] = args.log_level

    ws = Path(args.workspace) if getattr(args, "workspace", None) else None
    return RecapConfig.load(year=args.year, workspace_dir=ws, overrides=overrides)


def cmd_doctor(args: argparse.Namespace) -> int:
    """Verify ffmpeg, ffprobe, yt-dlp, HEIC support, fonts, and GPU encoders."""
    setup_logging("INFO")
    print("=" * 60)
    print(f"🩺 YearRecap v{__version__} — Diagnóstico del entorno")
    print("=" * 60)
    print(f"Sistema     : {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"Python      : {sys.version.split()[0]}")
    print(f"CPU cores   : {os.cpu_count()}")
    print(f"ffmpeg      : {shutil.which('ffmpeg') or '❌ NO ENCONTRADO'}")
    print(f"ffprobe     : {shutil.which('ffprobe') or '❌ NO ENCONTRADO'}")
    print(f"yt-dlp      : {shutil.which('yt-dlp') or '⚠️  No encontrado (opcional, solo para descargar música)'}")
    print(f"pillow-heif : {'✅ Disponible' if HEIF_SUPPORTED else '⚠️  No instalado (sin soporte HEIC)'}")
    print(f"Fuente bold : {find_system_font(bold=True) or '⚠️  Default de Pillow'}")
    print(f"Fuente reg  : {find_system_font(bold=False) or '⚠️  Fontconfig default'}")

    if shutil.which("ffmpeg"):
        enc = detect_encoder(preference=args.encoder or "auto")
        kind = "GPU / Hardware" if enc.is_hardware else "CPU"
        print(f"Encoder     : ✅ {enc.name} ({kind})")
    else:
        print("Encoder     : ❌ Requiere instalar ffmpeg")

    print("=" * 60)
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    cfg.ensure_workspace()
    cfg_path = cfg.save_config_file(overwrite=args.force)
    urls_path = create_urls_template(cfg.urls_file)

    print("=" * 60)
    print(f"✨ Workspace inicializado para el año {cfg.year}")
    print("=" * 60)
    print(f"📁 Carpeta base : {cfg.workspace_dir}")
    print(f"📸 Fotos/Videos : {cfg.input_dir}")
    print(f"🎵 Audios MP3   : {cfg.audio_dir}")
    print(f"🔗 URLs YouTube : {urls_path}")
    print(f"⚙️  Configuración: {cfg_path}")
    print()
    print("Siguientes pasos:")
    print(f"  1. Copia tus fotos y videos de {cfg.year} en: {cfg.input_dir}")
    print(f"  2. Ejecuta: python recap.py scan --year {cfg.year}")
    print(f"  3. Revisa fechas en el navegador: python recap.py validate --year {cfg.year}")
    print(f"  4. Genera el video: python recap.py build --year {cfg.year}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    cfg.ensure_workspace()

    assignments, summary = sync_assignments(cfg, force_rescan=args.force)
    visual = write_reports(assignments, cfg)

    if summary.affected_months:
        cp = CheckpointManager(cfg.checkpoint_file)
        cp.invalidate_months(summary.affected_months)

    print(visual)
    print()
    print(
        f"Resumen escaneo: {summary.total_on_disk} en disco | "
        f"{summary.preserved_existing} preservados | "
        f"+{summary.added_new} nuevos | -{summary.removed_deleted} eliminados | "
        f"{summary.skipped_wrong_year} de otro año"
    )
    if summary.affected_months:
        print(f"🔄 Meses marcados para regenerar: {sorted(summary.affected_months)}")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    run_validator(
        cfg,
        host=args.host,
        port=args.port,
        debug=args.debug,
        pin=args.pin,
        initial_step=1,
        open_browser=not args.no_browser,
    )
    return 0


def cmd_import_zip(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    res = import_zip_archive(
        args.zip_path,
        cfg,
        bucket=args.bucket,
        deduplicate=not args.no_dedup,
    )
    print(
        f"✅ Importado {res.source} -> {cfg.input_dir / res.bucket}: "
        f"+{res.extracted} nuevos | {res.duplicates_skipped} duplicados omitidos | "
        f"{res.sidecars_kept} JSON de Google Fotos"
    )
    if not args.no_scan:
        assignments, summary = sync_assignments(cfg)
        write_reports(assignments, cfg)
        if summary.affected_months:
            cp = CheckpointManager(cfg.checkpoint_file)
            cp.invalidate_months(summary.affected_months)
        print(f"📂 Escaneo actualizado: +{summary.added_new} añadidos al año {cfg.year}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    run_validator(cfg, host=args.host, port=args.port, debug=args.debug, pin=args.pin, initial_step=2)
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    cfg.ensure_workspace()

    if not args.no_scan:
        logging.info("📂 Sincronizando archivos en input/ (preservando ediciones manuales)...")
        assignments, summary = sync_assignments(cfg)
        write_reports(assignments, cfg)
        if summary.affected_months:
            cp = CheckpointManager(cfg.checkpoint_file)
            cp.invalidate_months(summary.affected_months)
            logging.info(f"🔄 Meses actualizados por escaneo: {sorted(summary.affected_months)}")

    if args.months:
        invalid = [m for m in args.months if m < 1 or m > 12]
        if invalid:
            raise ValueError(f"Meses inválidos (deben ser 1-12): {invalid}")

    generator = VideoGenerator(cfg)
    final_video = generator.build_year(
        months_to_force=args.months,
        clean_temp=not args.keep_temp,
    )
    print(f"\n🎉 ¡Video de {cfg.year} listo en: {final_video}")
    return 0


def cmd_download_audio(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    cfg.ensure_workspace()
    ok, failed = download_audio_from_urls(cfg, force=args.force)
    print(f"\n✅ Descargados: {ok} | ❌ Fallidos: {failed}")
    return 0 if failed == 0 else 1


def cmd_audio(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    setup_logging(cfg.log_level)
    final_with_audio = add_audio_to_recap(cfg)
    print(f"\n🎵 ¡Video con música listo en: {final_with_audio}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """All-in-one: scan -> build -> audio (if audio tracks exist)."""
    cmd_build(args)
    cfg = _load_cfg(args)
    if has_any_audio_files(cfg.audio_dir):
        add_audio_to_recap(cfg)
    else:
        print(f"\n💡 Tip: cuando pongas tus audios (01.mp3..12.mp3) en {cfg.audio_dir}, corre:")
        print(f"   python recap.py audio --year {cfg.year}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recap.py",
        description=f"YearRecap v{__version__} — Generador automático de video conmemorativo anual",
    )
    parser.add_argument("--version", action="version", version=f"YearRecap v{__version__}")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--year", "-y", type=int, default=_default_year(), help="Año del recap (ej. 2026)")
    common.add_argument("--workspace", help="Carpeta de workspace personalizada (por defecto recaps/<year>)")
    common.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Nivel de logs")

    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Verificar ffmpeg, GPU, yt-dlp, fuentes y dependencias")
    p_doc.add_argument("--encoder", choices=["auto", "cpu", "nvenc", "vaapi", "qsv", "amf"], default="auto")
    p_doc.set_defaults(func=cmd_doctor)

    # init
    p_init = sub.add_parser("init", parents=[common], help="Crear workspace y config.json para un año")
    p_init.add_argument("--force", action="store_true", help="Sobrescribir config.json si ya existe")
    p_init.set_defaults(func=cmd_init)

    # scan
    p_scan = sub.add_parser("scan", parents=[common], help="Escanear input/ de forma incremental (preserva ediciones)")
    p_scan.add_argument("--force", action="store_true", help="Re-escanear todo desde cero (descarta ediciones manuales)")
    p_scan.set_defaults(func=cmd_scan)

    # ui (Full 5-step Studio Wizard)
    p_ui = sub.add_parser("ui", parents=[common], help="Abrir YearRecap Studio (Wizard web paso a paso)")
    p_ui.add_argument("--host", default="127.0.0.1", help="Host de Flask (usa 0.0.0.0 para red local)")
    p_ui.add_argument("--port", type=int, default=5000, help="Puerto de Flask")
    p_ui.add_argument("--pin", help="Clave opcional (HTTP Basic Auth) para proteger el acceso en red local")
    p_ui.add_argument("--no-browser", action="store_true", help="No abrir automáticamente el navegador")
    p_ui.add_argument("--debug", action="store_true", help="Activar modo debug de Flask")
    p_ui.set_defaults(func=cmd_ui)

    # import-zip
    p_zip = sub.add_parser("import-zip", parents=[common], help="Importar un ZIP de Google Fotos / Takeout con deduplicación")
    p_zip.add_argument("zip_path", help="Ruta al archivo .zip")
    p_zip.add_argument("--bucket", default="google_fotos", help="Subcarpeta destino en input/ (default: google_fotos)")
    p_zip.add_argument("--no-dedup", action="store_true", help="No omitir duplicados SHA-256")
    p_zip.add_argument("--no-scan", action="store_true", help="No ejecutar escaneo automáticamente después")
    p_zip.set_defaults(func=cmd_import_zip)

    # validate
    p_val = sub.add_parser("validate", parents=[common], help="Abrir el Validador Web directamente en el Paso 2")
    p_val.add_argument("--host", default="127.0.0.1", help="Host de Flask (usa 0.0.0.0 para red local)")
    p_val.add_argument("--port", type=int, default=5000, help="Puerto de Flask")
    p_val.add_argument("--pin", help="Clave opcional (HTTP Basic Auth) para proteger el acceso en red local")
    p_val.add_argument("--debug", action="store_true", help="Activar modo debug de Flask")
    p_val.set_defaults(func=cmd_validate)

    # build
    build_opts = argparse.ArgumentParser(add_help=False)
    build_opts.add_argument("--months", "-m", type=int, nargs="+", help="Forzar regeneración solo de estos meses (1-12)")
    build_opts.add_argument("--encoder", choices=["auto", "cpu", "nvenc", "vaapi", "qsv", "amf"], help="Encoder de video")
    build_opts.add_argument("--bg", choices=["blur", "black"], help="Fondo para fotos/videos verticales")
    build_opts.add_argument("--workers", "-w", type=int, help="Cantidad de workers en paralelo")
    build_opts.add_argument("--no-intro", action="store_true", help="Omitir portada de intro")
    build_opts.add_argument("--no-outro", action="store_true", help="Omitir pantalla de cierre")
    build_opts.add_argument("--no-video-audio", action="store_true", help="Silenciar audio original de los videos")
    build_opts.add_argument("--no-scan", action="store_true", help="No escanear input/ antes de generar")
    build_opts.add_argument("--keep-temp", action="store_true", help="Conservar carpeta temp/ al terminar")

    p_build = sub.add_parser("build", parents=[common, build_opts], help="Generar los videos mensuales y el recap anual")
    p_build.set_defaults(func=cmd_build)

    # download-audio
    p_dl = sub.add_parser("download-audio", parents=[common], help="Descargar audios 01..12 desde urls.txt con yt-dlp")
    p_dl.add_argument("--force", action="store_true", help="Re-descargar archivos existentes")
    p_dl.set_defaults(func=cmd_download_audio)

    # audio
    audio_opts = argparse.ArgumentParser(add_help=False)
    audio_opts.add_argument("--mix", choices=["duck", "blend", "music_only"], help="Modo de mezcla con audio original")
    p_aud = sub.add_parser("audio", parents=[common, audio_opts], help="Agregar música mensual con crossfade y ducking")
    p_aud.set_defaults(func=cmd_audio)

    # run (all-in-one)
    p_run = sub.add_parser("run", parents=[common, build_opts, audio_opts], help="Flujo completo: scan + build + audio")
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n⚠️ Proceso interrumpido por el usuario. El progreso en checkpoint fue guardado.")
        return 130
    except Exception as exc:
        logging.error(f"❌ {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
