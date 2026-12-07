"""
Atomic per-year checkpoint manager for resume and incremental month regeneration.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


class CheckpointManager:
    """Tracks build progress and invalidates only affected months."""

    def __init__(self, checkpoint_file: Path | str) -> None:
        self.checkpoint_file = Path(checkpoint_file)
        self.data = self._load()

    def _empty(self) -> Dict[str, Any]:
        return {
            "version": 2,
            "last_update": None,
            "render_fingerprint": None,
            "months_processed": [],
            "completed": False,
        }

    def _load(self) -> Dict[str, Any]:
        if not self.checkpoint_file.exists():
            return self._empty()
        try:
            with open(self.checkpoint_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            # Support migrating v1 checkpoint structure transparently
            if "steps_completed" in raw and "months_processed" not in raw:
                return {
                    "version": 2,
                    "last_update": raw.get("last_update"),
                    "render_fingerprint": None,
                    "months_processed": list(raw["steps_completed"].get("months_processed", [])),
                    "completed": bool(raw.get("completed", False)),
                }
            merged = self._empty()
            merged.update(raw)
            return merged
        except Exception as exc:
            logging.warning(f"No se pudo cargar checkpoint ({exc}). Iniciando limpio.")
            return self._empty()

    def save(self) -> None:
        """Atomically persist checkpoint to disk."""
        self.data["last_update"] = datetime.now().isoformat()
        self.checkpoint_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.checkpoint_file.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp_path, self.checkpoint_file)

    def sync_fingerprint(self, fingerprint: str) -> bool:
        """
        If render settings changed since last build, invalidate all months.
        Returns True if invalidated.
        """
        previous = self.data.get("render_fingerprint")
        if previous and previous != fingerprint:
            logging.info("🔄 Cambiaron ajustes de render; invalidando meses en checkpoint.")
            self.data["months_processed"] = []
            self.data["completed"] = False
            self.data["render_fingerprint"] = fingerprint
            self.save()
            return True
        if not previous:
            self.data["render_fingerprint"] = fingerprint
            self.save()
        return False

    def is_month_complete(self, month: int) -> bool:
        return month in self.data["months_processed"]

    def mark_month_complete(self, month: int) -> None:
        if month not in self.data["months_processed"]:
            self.data["months_processed"].append(month)
            self.data["months_processed"].sort()
            self.save()

    def invalidate_months(self, months: Iterable[int]) -> List[int]:
        invalidated: List[int] = []
        for m in sorted(set(months)):
            if m in self.data["months_processed"]:
                self.data["months_processed"].remove(m)
                invalidated.append(m)
        if invalidated or self.data["completed"]:
            self.data["completed"] = False
            self.save()
        return invalidated

    def mark_all_complete(self) -> None:
        self.data["completed"] = True
        self.save()

    def clear(self) -> None:
        self.data = self._empty()
        if self.checkpoint_file.exists():
            self.checkpoint_file.unlink()

    def summary(self) -> str:
        months = self.data["months_processed"]
        if self.data["completed"]:
            return f"✅ Completo ({len(months)} meses)"
        if not months:
            return "🔵 Sin iniciar"
        return f"💾 En progreso: {len(months)} meses listos ({months})"
