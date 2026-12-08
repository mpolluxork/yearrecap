"""
Thread-safe background JobManager with Server-Sent Events (SSE) progress streaming
and clean cancellation for long-running YearRecap tasks (import, scan, build, audio).
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional


TERMINAL_STATUSES = {"completed", "failed", "cancelled"}


class JobCancelledError(Exception):
    """Raised internally when a job is cancelled by the user."""


class JobConflictError(Exception):
    """Raised when attempting to start a second active job for the same year."""


@dataclass
class JobState:
    id: str
    year: int
    kind: str  # "import_zip" | "scan" | "build" | "download_audio" | "audio"
    status: str = "queued"  # queued | running | completed | failed | cancelled
    percent: int = 0
    stage: str = "En cola"
    detail: str = ""
    logs: Deque[str] = field(default_factory=lambda: deque(maxlen=200))
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "year": self.year,
            "kind": self.kind,
            "status": self.status,
            "percent": self.percent,
            "stage": self.stage,
            "detail": self.detail,
            "logs": list(self.logs),
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class JobContext:
    """Passed to background worker functions to emit progress and check cancellation."""

    def __init__(self, manager: "JobManager", job_id: str, cancel_event: threading.Event) -> None:
        self._manager = manager
        self.job_id = job_id
        self.cancel_event = cancel_event

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelledError("Tarea cancelada por el usuario.")

    def progress(self, percent: int, stage: str, detail: str = "") -> None:
        self._manager._update_job(
            self.job_id,
            percent=max(0, min(100, int(percent))),
            stage=stage,
            detail=detail,
            log_line=f"[{int(percent):3d}%] {stage}" + (f" — {detail}" if detail else ""),
        )

    def log(self, message: str) -> None:
        self._manager._update_job(self.job_id, log_line=message)


class JobManager:
    """In-memory background job runner with 1-active-job-per-year guard and SSE streaming."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: Dict[str, JobState] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._versions: Dict[str, int] = {}

    def _update_job(
        self,
        job_id: str,
        *,
        status: Optional[str] = None,
        percent: Optional[int] = None,
        stage: Optional[str] = None,
        detail: Optional[str] = None,
        log_line: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._cond:
            job = self._jobs.get(job_id)
            if not job:
                return
            if status is not None:
                job.status = status
            if percent is not None:
                job.percent = percent
            if stage is not None:
                job.stage = stage
            if detail is not None:
                job.detail = detail
            if log_line:
                ts = datetime.now().strftime("%H:%M:%S")
                job.logs.append(f"{ts} {log_line}")
            if result is not None:
                job.result = result
            if error is not None:
                job.error = error
            job.updated_at = datetime.now().isoformat()
            self._versions[job_id] = self._versions.get(job_id, 0) + 1
            self._cond.notify_all()

    def get_active_job_for_year(self, year: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            for job in reversed(list(self._jobs.values())):
                if job.year == year and job.status not in TERMINAL_STATUSES:
                    return job.to_dict()
        return None

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job else None

    def list_jobs(self, year: Optional[int] = None, limit: int = 15) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())
            if year is not None:
                items = [j for j in items if j.year == year]
            return [j.to_dict() for j in reversed(items[-limit:])]

    def submit(
        self,
        year: int,
        kind: str,
        fn: Callable[[JobContext], Optional[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """Start a background job for `year`. Raises JobConflictError if one is already running."""
        with self._cond:
            for existing in self._jobs.values():
                if existing.year == year and existing.status not in TERMINAL_STATUSES:
                    raise JobConflictError(
                        f"Ya hay una tarea en curso para {year} ({existing.kind}). Espera a que termine o cancélala."
                    )

            job_id = uuid.uuid4().hex[:12]
            job = JobState(id=job_id, year=year, kind=kind, status="running", stage="Iniciando...")
            cancel_ev = threading.Event()
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_ev
            self._versions[job_id] = 1
            snapshot = job.to_dict()

        ctx = JobContext(self, job_id, cancel_ev)

        def _runner() -> None:
            try:
                res = fn(ctx)
                if cancel_ev.is_set():
                    self._update_job(
                        job_id,
                        status="cancelled",
                        stage="Cancelado",
                        detail="Proceso detenido por el usuario.",
                        result=res,
                        log_line="⚠️ Tarea cancelada.",
                    )
                else:
                    self._update_job(
                        job_id,
                        status="completed",
                        percent=100,
                        stage="Completado",
                        result=res or {},
                        log_line="✅ Tarea completada.",
                    )
            except JobCancelledError:
                self._update_job(
                    job_id,
                    status="cancelled",
                    stage="Cancelado",
                    detail="Proceso detenido por el usuario.",
                    log_line="⚠️ Tarea cancelada.",
                )
            except Exception as exc:
                logging.exception(f"Job {job_id} ({kind}) failed")
                self._update_job(
                    job_id,
                    status="failed",
                    stage="Error",
                    detail=str(exc),
                    error=str(exc),
                    log_line=f"❌ Error: {exc}",
                )

        t = threading.Thread(target=_runner, name=f"job-{kind}-{job_id}", daemon=True)
        t.start()
        return snapshot

    def cancel(self, job_id: str) -> bool:
        """Signal a running job to cancel cleanly."""
        with self._cond:
            ev = self._cancel_events.get(job_id)
            job = self._jobs.get(job_id)
            if not ev or not job or job.status in TERMINAL_STATUSES:
                return False
            ev.set()
            job.stage = "Cancelando..."
            job.updated_at = datetime.now().isoformat()
            self._versions[job_id] = self._versions.get(job_id, 0) + 1
            self._cond.notify_all()
            return True

    def stream_sse(self, job_id: str, keepalive_seconds: float = 15.0) -> Iterator[str]:
        """Yield Server-Sent Events (`data: ...\\n\\n`) until the job finishes."""
        last_version = -1
        while True:
            with self._cond:
                job = self._jobs.get(job_id)
                if job is None:
                    yield f"data: {json.dumps({'error': 'Job not found', 'status': 'failed'})}\n\n"
                    return
                cur_ver = self._versions.get(job_id, 0)
                if cur_ver == last_version and job.status not in TERMINAL_STATUSES:
                    self._cond.wait(timeout=keepalive_seconds)
                    job = self._jobs.get(job_id)
                    cur_ver = self._versions.get(job_id, 0)
                    if cur_ver == last_version and job and job.status not in TERMINAL_STATUSES:
                        yield ": keepalive\n\n"
                        continue
                payload = job.to_dict()
                last_version = cur_ver

            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if payload["status"] in TERMINAL_STATUSES:
                return
