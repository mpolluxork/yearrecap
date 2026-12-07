"""
Coverage reports (ASCII calendar, CSV, and structured stats) — leap-year aware.
"""
from __future__ import annotations

import calendar
import csv
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Set

from .config import MONTH_NAMES, RecapConfig, format_duration


def days_in_year(year: int) -> int:
    return 366 if calendar.isleap(year) else 365


def compute_stats(
    assignments: Dict[str, List[Dict[str, Any]]],
    config: RecapConfig,
) -> Dict[str, Any]:
    """Compute coverage, counts, dubious dates, and estimated video duration."""
    total_days = days_in_year(config.year)
    active_days = 0
    total_active = 0
    total_excluded = 0
    dubious_count = 0
    by_type = {"image": 0, "video": 0, "gif": 0}
    months_stats: List[Dict[str, Any]] = []

    est_seconds = 0.0
    if config.intro_enabled:
        est_seconds += config.intro_duration
    if config.outro_enabled:
        est_seconds += config.outro_duration

    month_days_map: Dict[int, Set[str]] = {m: set() for m in range(1, 13)}
    month_media_map: Dict[int, int] = {m: 0 for m in range(1, 13)}

    for date_key, items in assignments.items():
        if not date_key.startswith(f"{config.year}-"):
            continue
        try:
            month_num = int(date_key.split("-")[1])
        except (IndexError, ValueError):
            continue

        day_active = 0
        for item in items:
            if item.get("excluded"):
                total_excluded += 1
                continue
            day_active += 1
            total_active += 1
            mtype = item.get("type", "image")
            by_type[mtype] = by_type.get(mtype, 0) + 1
            if item.get("source") == "file_mtime" and not item.get("manual_date"):
                dubious_count += 1

            if mtype == "video":
                est_seconds += config.video_duration
            elif mtype == "gif":
                est_seconds += config.gif_max_duration
            else:
                est_seconds += config.photo_duration

        if day_active > 0:
            active_days += 1
            if 1 <= month_num <= 12:
                month_days_map[month_num].add(date_key)
                month_media_map[month_num] += day_active

    for m in range(1, 13):
        days_in_m = calendar.monthrange(config.year, m)[1]
        covered = len(month_days_map[m])
        if covered > 0:
            est_seconds += config.month_separator_duration
        months_stats.append(
            {
                "month": m,
                "name": MONTH_NAMES[m - 1],
                "days_covered": covered,
                "days_total": days_in_m,
                "media_count": month_media_map[m],
            }
        )

    return {
        "year": config.year,
        "total_days_in_year": total_days,
        "days_covered": active_days,
        "coverage_pct": round((active_days / total_days) * 100, 1),
        "active_clips": total_active,
        "excluded_clips": total_excluded,
        "dubious_dates": dubious_count,
        "by_type": by_type,
        "estimated_duration_seconds": round(est_seconds, 1),
        "estimated_duration_formatted": format_duration(est_seconds),
        "months": months_stats,
    }


def generate_visual_report(
    assignments: Dict[str, List[Dict[str, Any]]],
    config: RecapConfig,
) -> str:
    """Generate a Spanish ASCII calendar report showing daily active clip counts."""
    stats = compute_stats(assignments, config)
    lines: List[str] = [
        "=" * 60,
        f"REPORTE DE COBERTURA — RECAP {config.year}",
        "=" * 60,
        "",
        f"Días con recuerdos : {stats['days_covered']} / {stats['total_days_in_year']} ({stats['coverage_pct']}%)",
        f"Clips activos      : {stats['active_clips']} (excluidos: {stats['excluded_clips']})",
        f"Fechas dudosas     : {stats['dubious_dates']} (fuente: file_mtime)",
        f"Duración estimada  : ~{stats['estimated_duration_formatted']}",
        "",
    ]

    for month in range(1, 13):
        lines.append(f"\n{MONTH_NAMES[month - 1]} {config.year}")
        lines.append("-" * 30)
        lines.append("Lu Ma Mi Ju Vi Sa Do")

        for week in calendar.monthcalendar(config.year, month):
            row: List[str] = []
            for day in week:
                if day == 0:
                    row.append("  ")
                else:
                    date_key = f"{config.year}-{month:02d}-{day:02d}"
                    active = [x for x in assignments.get(date_key, []) if not x.get("excluded")]
                    count = len(active)
                    if count == 0:
                        row.append(" .")
                    elif count > 9:
                        row.append("9+")
                    else:
                        row.append(f"{count:>2}")
            lines.append(" ".join(row))

        m_stat = stats["months"][month - 1]
        lines.append(f"  {m_stat['days_covered']}/{m_stat['days_total']} días, {m_stat['media_count']} clips")

    lines.extend([
        "",
        "=" * 60,
        "Leyenda: . = sin recuerdos, número = cantidad de clips activos",
        "=" * 60,
    ])
    return "\n".join(lines)


def generate_csv_rows(
    assignments: Dict[str, List[Dict[str, Any]]],
    config: RecapConfig,
) -> List[List[str]]:
    """Generate full-year CSV rows (leap-year safe)."""
    rows: List[List[str]] = [
        ["Date", "Day_of_Week", "Media_Count", "Filename", "Type", "Date_Source", "Excluded", "Clip_Start"]
    ]
    start = date(config.year, 1, 1)
    total = days_in_year(config.year)

    for offset in range(total):
        cur = start + timedelta(days=offset)
        date_key = cur.strftime("%Y-%m-%d")
        day_name = cur.strftime("%A")
        items = assignments.get(date_key, [])
        if items:
            active_count = sum(1 for x in items if not x.get("excluded"))
            for item in items:
                rows.append(
                    [
                        date_key,
                        day_name,
                        str(active_count),
                        item.get("filename", ""),
                        item.get("type", ""),
                        item.get("source", ""),
                        "yes" if item.get("excluded") else "no",
                        "" if item.get("clip_start") is None else str(item["clip_start"]),
                    ]
                )
        else:
            rows.append([date_key, day_name, "0", "", "", "", "", ""])

    return rows


def write_reports(
    assignments: Dict[str, List[Dict[str, Any]]],
    config: RecapConfig,
) -> str:
    """Write both visual calendar TXT and detailed CSV reports to workspace."""
    config.workspace_dir.mkdir(parents=True, exist_ok=True)
    visual = generate_visual_report(assignments, config)
    with open(config.report_visual_file, "w", encoding="utf-8") as f:
        f.write(visual)

    rows = generate_csv_rows(assignments, config)
    with open(config.report_csv_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerows(rows)

    return visual
