"""Structured Axiom wide-event telemetry for background workers.

Uses a fixed, bounded schema (under ~20 fields) and routes to
``AXIOM_WORKERS_DATASET`` when configured (falling back to ``AXIOM_DATASET``).
"""

from __future__ import annotations

import logging
import os
import time
import traceback
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings
from app.utilities.axiom import get_axiom_client, initialize_axiom, log_event

logger = logging.getLogger(__name__)


@asynccontextmanager
async def worker_axiom_lifecycle() -> AsyncIterator[None]:
    """Initialize Axiom for a standalone worker process and flush on shutdown."""
    client = get_axiom_client()
    started_here = False
    if client is None and settings.AXIOM_API_TOKEN and settings.AXIOM_ENABLED:
        target_dataset = settings.AXIOM_WORKERS_DATASET or settings.AXIOM_DATASET
        client = initialize_axiom(
            dataset=target_dataset,
            api_token=settings.AXIOM_API_TOKEN,
            batch_size=50,
            flush_interval=5.0,
            enabled=True,
        )
        await client.start()
        started_here = True
    try:
        yield
    finally:
        if started_here and client is not None:
            await client.stop()


class WorkerJobEvent:
    """Mutable wide-event builder for a single background worker run."""

    def __init__(self, worker: str, job: str, job_id: str | int | None = None) -> None:
        self._start = time.perf_counter()
        self.skip_emit = False
        self.event: dict[str, Any] = {
            "event_type": "worker.job",
            "worker": worker,
            "job": job,
            "outcome": "success",
            "environment": settings.ENVIRONMENT,
            "deployment_id": settings.DEPLOYMENT_ID
            or os.getenv("RAILWAY_DEPLOYMENT_ID"),
            "region": settings.REGION or os.getenv("RAILWAY_REGION"),
        }
        if job_id is not None:
            self.event["job_id"] = str(job_id)

    def set_counts(
        self,
        *,
        processed: int | None = None,
        succeeded: int | None = None,
        failed: int | None = None,
    ) -> None:
        counts = self.event.setdefault("counts", {})
        if processed is not None:
            counts["processed"] = processed
        if succeeded is not None:
            counts["succeeded"] = succeeded
        if failed is not None:
            counts["failed"] = failed
            if failed > 0 and self.event["outcome"] == "success":
                self.event["outcome"] = "partial_failure"

    def set_outcome(self, outcome: str, reason: str | None = None) -> None:
        self.event["outcome"] = outcome
        if reason is not None:
            self.event["reason"] = reason

    def record_error(self, exc: BaseException) -> None:
        self.event["outcome"] = "error"
        self.event["error"] = {
            "type": type(exc).__name__,
            "message": str(exc)[:500],
            "stack_trace": "".join(traceback.format_exception(exc))[-4000:],
        }

    def finalize(self) -> dict[str, Any]:
        self.event["_time"] = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        self.event["duration_ms"] = round(
            (time.perf_counter() - self._start) * 1000.0, 2
        )
        return self.event


@asynccontextmanager
async def track_worker_job(
    worker: str, job: str, job_id: str | int | None = None
) -> AsyncIterator[WorkerJobEvent]:
    """Track one worker job/tick and emit a wide event on exit unless skipped."""
    tracker = WorkerJobEvent(worker=worker, job=job, job_id=job_id)
    try:
        yield tracker
    except Exception as exc:
        tracker.record_error(exc)
        tracker.skip_emit = False
        raise
    finally:
        if not tracker.skip_emit:
            try:
                dataset = settings.AXIOM_WORKERS_DATASET
                if dataset:
                    await log_event(tracker.finalize(), dataset=dataset)
                else:
                    await log_event(tracker.finalize())
            except Exception:
                logger.exception("Worker telemetry emission failed")
