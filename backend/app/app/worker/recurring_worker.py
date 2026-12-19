"""Background worker that creates the transactions of recurring templates when due."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime

from app.db.session import async_session
from app.services.recurring_generation import (
    claim_due,
    generate_due,
    release_leases,
    report_unknown_timezones,
)
from app.utilities.worker_telemetry import track_worker_job, worker_axiom_lifecycle

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("recurring_worker")

IDLE_SLEEP_SECONDS = int(os.getenv("RECURRING_WORKER_INTERVAL_SECONDS", "300"))
ERROR_SLEEP_SECONDS = 30
BATCH_SIZE = 50


async def tick() -> bool:
    """Generate one batch of due templates; returns True when a batch was claimed."""
    async with track_worker_job("recurring_worker", "generate_due_batch") as job_event:
        async with async_session() as db:
            await report_unknown_timezones(db)
            leases = await claim_due(db, limit=BATCH_SIZE)
        if not leases:
            job_event.skip_emit = True
            return False

        created = 0
        failed = 0
        pending = dict(leases)
        try:
            for recurring_id, lease in leases.items():
                del pending[recurring_id]
                try:
                    async with async_session() as db:
                        created += await generate_due(db, recurring_id, lease=lease)
                except Exception:
                    failed += 1
                    # Keep this template's lease so it is retried once it expires,
                    # but carry on with the rest of the batch.
                    logger.exception(
                        "Failed generating recurring transaction %s", recurring_id
                    )
        finally:
            # Interrupted mid-batch (e.g. cancelled): hand back what was not reached.
            await _release(pending)
        job_event.set_counts(
            processed=len(leases),
            succeeded=created,
            failed=failed,
        )
        logger.info(
            "Processed %s recurring templates, created %s transactions",
            len(leases),
            created,
        )
        return True


async def _release(leases: dict[int, datetime]) -> None:
    if not leases:
        return
    try:
        async with async_session() as db:
            await release_leases(db, leases)
    except Exception:
        logger.exception(
            "Failed releasing leases of recurring transactions %s", list(leases)
        )


async def run_forever() -> None:
    logger.info("Recurring worker started")
    async with worker_axiom_lifecycle():
        while True:
            try:
                did_work = await tick()
                if not did_work:
                    await asyncio.sleep(IDLE_SLEEP_SECONDS)
            except Exception:
                logger.exception("Recurring worker loop error")
                await asyncio.sleep(ERROR_SLEEP_SECONDS)


def main() -> None:
    try:
        asyncio.run(run_forever())
    except KeyboardInterrupt:
        logger.info("Recurring worker stopped")
        os._exit(0)


if __name__ == "__main__":
    main()
