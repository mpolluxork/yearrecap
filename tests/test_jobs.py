"""Tests for JobManager: background execution, per-year conflict guard, SSE stream, and cancellation."""
import json
import time
import unittest

from yearrecap.jobs import JobCancelledError, JobConflictError, JobManager


class TestJobManager(unittest.TestCase):
    def test_submit_progress_and_sse_stream(self):
        mgr = JobManager()

        def worker(ctx):
            ctx.progress(30, "Paso A", "Trabajando")
            time.sleep(0.05)
            ctx.progress(80, "Paso B", "Casi listo")
            return {"count": 42}

        job = mgr.submit(2026, "scan", worker)
        events = []
        for chunk in mgr.stream_sse(job["id"], keepalive_seconds=1.0):
            if chunk.startswith("data: "):
                events.append(json.loads(chunk[6:]))

        self.assertGreaterEqual(len(events), 1)
        final = events[-1]
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["percent"], 100)
        self.assertEqual(final["result"], {"count": 42})

    def test_conflict_guard_and_cancellation(self):
        mgr = JobManager()

        def slow_worker(ctx):
            for i in range(50):
                ctx.check_cancelled()
                ctx.progress(i * 2, "Procesando", f"item {i}")
                time.sleep(0.02)
            return {}

        job = mgr.submit(2026, "build", slow_worker)
        # Second job for same year must raise JobConflictError
        with self.assertRaises(JobConflictError):
            mgr.submit(2026, "scan", lambda ctx: {})

        # Another year can run concurrently
        other = mgr.submit(2025, "scan", lambda ctx: {"ok": True})
        for _ in mgr.stream_sse(other["id"]):
            pass

        # Cancel the slow 2026 job cleanly
        self.assertTrue(mgr.cancel(job["id"]))
        final = None
        for chunk in mgr.stream_sse(job["id"]):
            if chunk.startswith("data: "):
                final = json.loads(chunk[6:])
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
