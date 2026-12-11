"""Background worker that refreshes held asset prices and snapshots every portfolio."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import date

from app import crud
from app.core.config import settings
from app.db.session import async_session
from app.services import price_history
from app.services.currency_converter import CurrencyConverter, CurrencyRateUnavailable
from app.services.portfolio_snapshot import (
    held_active_asset_ids,
    portfolio_now,
    portfolio_today,
    snapshot_all_owners,
)
from app.services.price_fetcher import PriceFetcher
from app.utilities.worker_telemetry import track_worker_job, worker_axiom_lifecycle

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("portfolio_snapshot_worker")

# Hour in PORTFOLIO_SNAPSHOT_TIMEZONE after which a missing previous-weekday
# close is treated as a market holiday rather than a delayed Yahoo settlement.
_HISTORY_SYNC_SETTLEMENT_HOUR = 6


@dataclass
class HistorySyncTracker:
    """Tracks which assets and FX series have completed today's history sync."""

    day: date | None = None
    assets: set[int] = field(default_factory=set)
    usd_mxn: bool = False

    def reset_for(self, today: date | None) -> None:
        if self.day != today:
            self.day = today
            self.assets.clear()
            self.usd_mxn = False


_history_sync_tracker = HistorySyncTracker()


def reset_history_sync_tracker() -> None:
    """Clear in-process history sync cooldown state (for tests)."""
    _history_sync_tracker.reset_for(None)


async def refresh_held_prices() -> None:
    async with async_session() as db:
        asset_ids = await held_active_asset_ids(db)

    for asset_id in asset_ids:
        async with async_session() as db:
            asset = await crud.asset.get(db, id=asset_id)
            if asset is None:
                continue
            if not await crud.asset_price.is_stale(
                db,
                asset_id=asset_id,
                max_age_minutes=settings.PORTFOLIO_SNAPSHOT_PRICE_MAX_AGE_MINUTES,
            ):
                continue
            try:
                price = await PriceFetcher.fetch_and_store_price(db, asset)
            except Exception:
                logger.exception("Price refresh failed for asset %s", asset_id)
                continue
            if price is None:
                logger.debug("Asset %s cannot be auto-priced", asset_id)


async def sync_price_history() -> None:
    """Store missing daily closes of held assets, for estimated history."""
    now = portfolio_now()
    today = now.date()
    past_settlement = now.hour >= _HISTORY_SYNC_SETTLEMENT_HOUR
    _history_sync_tracker.reset_for(today)

    async with async_session() as db:
        asset_ids = await held_active_asset_ids(db)

    for asset_id in asset_ids:
        if asset_id in _history_sync_tracker.assets:
            continue
        async with async_session() as db:
            asset = await crud.asset.get(db, id=asset_id)
            if asset is None:
                continue
            try:
                outcome = await price_history.sync_asset(db, asset, today=today)
                await db.commit()
                if past_settlement or outcome.settled:
                    _history_sync_tracker.assets.add(asset_id)
            except Exception:
                logger.exception("Price history sync failed for asset %s", asset_id)

    if not _history_sync_tracker.usd_mxn:
        async with async_session() as db:
            try:
                outcome = await price_history.sync_usd_mxn(db, today=today)
                await db.commit()
                if past_settlement or outcome.settled:
                    _history_sync_tracker.usd_mxn = True
            except Exception:
                logger.exception("USD/MXN history sync failed")


async def tick() -> None:
    if not settings.INVESTMENTS_ENABLED:
        logger.debug("Investments disabled; skipping portfolio snapshots")
        return

    async with track_worker_job("portfolio_snapshot_worker", "snapshot_portfolios") as job_event:
        await refresh_held_prices()
        await sync_price_history()

        try:
            rate = await CurrencyConverter.get_usd_to_mxn_rate()
        except CurrencyRateUnavailable:
            # A guessed rate would corrupt history; try again next interval.
            job_event.set_outcome("skipped", reason="usd_mxn_rate_unavailable")
            logger.warning("USD/MXN rate unavailable; skipping portfolio snapshots")
            return

        async with async_session() as db:
            count = await snapshot_all_owners(
                db, snapshot_date=portfolio_today(), usd_mxn_rate=rate
            )
            await db.commit()
        job_event.set_counts(processed=count, succeeded=count)
        logger.info("Snapshotted %d portfolios", count)


async def run_forever() -> None:
    logger.info("Portfolio snapshot worker started")
    async with worker_axiom_lifecycle():
        while True:
            try:
                await tick()
            except Exception:
                logger.exception("Portfolio snapshot worker loop error")
            await asyncio.sleep(settings.PORTFOLIO_SNAPSHOT_INTERVAL_SECONDS)


def main() -> None:
    try:
        asyncio.run(run_forever())
    except KeyboardInterrupt:
        logger.info("Portfolio snapshot worker stopped")
        os._exit(0)


if __name__ == "__main__":
    main()
