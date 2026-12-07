"""Daily closing prices of held assets and the USD/MXN rate.

The first sync of an asset stores its whole history; later syncs refetch the
last week, so a close updated after settlement is replaced by the final one,
and a stock split that rescales earlier closes triggers a full resync. Only
assets Yahoo prices (BMV, NYSE, NASDAQ) have history.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud
from app.db.session import async_session
from app.models.asset import Asset, Market
from app.models.price_history import AssetDailyClose, UsdMxnDailyRate
from app.services.yahoo_finance import YahooFinanceService

logger = logging.getLogger(__name__)

HISTORY_MARKETS = frozenset({Market.BMV, Market.NYSE, Market.NASDAQ})
USD_MXN_TICKER = "MXN=X"
REFETCH_WINDOW = timedelta(days=7)
# Relative change on an already-settled prior close that signals a stock split.
_SPLIT_CHANGE_THRESHOLD = Decimal("0.01")
# Rows per INSERT: asyncpg allows at most 32767 parameters per query, and a
# full history can run past 16,000 days (KO since 1962).
WRITE_BATCH = 5000
# How far back a close still prices a day with no trading (weekends, holidays).
FILL_LOOKBACK = timedelta(days=7)
# Closes older than this before the last one are kept one per week.
DAILY_SPAN = timedelta(days=365)


def _previous_weekday(today: date) -> date:
    """The most recent weekday (Mon-Fri) strictly before `today`."""
    weekday = today.weekday()
    if weekday == 0:  # Monday -> Friday
        return today - timedelta(days=3)
    if weekday == 6:  # Sunday -> Friday
        return today - timedelta(days=2)
    return today - timedelta(days=1)


def _fetch_start(last_day: date | None, today: date) -> date | None:
    """None means fetch everything; today means nothing to fetch."""
    if last_day is None:
        return None
    if last_day >= _previous_weekday(today):
        return today
    return last_day - REFETCH_WINDOW


def _batches(rows: list[tuple[date, Decimal]]) -> list[list[tuple[date, Decimal]]]:
    return [rows[i : i + WRITE_BATCH] for i in range(0, len(rows), WRITE_BATCH)]


async def _detect_retroactive_rescaling(
    db: AsyncSession,
    asset_id: int,
    last_day: date,
    refetched: list[tuple[date, Decimal]],
) -> bool:
    """True when Yahoo retroactively rescaled an already-settled prior close
    (e.g. after a stock split), meaning older closes before the refetch window
    must be resynced too."""
    prior = {day: close for day, close in refetched if day < last_day}
    if not prior:
        return False
    rows = await db.execute(
        select(AssetDailyClose.day, AssetDailyClose.close).where(
            AssetDailyClose.asset_id == asset_id,
            AssetDailyClose.day.in_(prior.keys()),
        )
    )
    for day, stored in rows.all():
        updated = prior[day]
        if stored > 0 and abs(updated - stored) / stored > _SPLIT_CHANGE_THRESHOLD:
            return True
    return False


async def sync_asset(db: AsyncSession, asset: Asset, *, today: date) -> int:
    """Store the asset's missing settled closes. Returns how many rows were written."""
    if asset.market not in HISTORY_MARKETS:
        return 0
    last_day = (
        await db.execute(
            select(func.max(AssetDailyClose.day)).where(
                AssetDailyClose.asset_id == asset.id
            )
        )
    ).scalar_one()
    start = _fetch_start(last_day, today)
    if start == today:
        return 0

    ticker = YahooFinanceService.get_yahoo_ticker(asset.symbol, asset.market)
    closes = [
        (day, close)
        for day, close in await YahooFinanceService.get_daily_closes(
            ticker, start=start
        )
        if day < today
    ]
    if (
        start is not None
        and last_day is not None
        and await _detect_retroactive_rescaling(db, asset.id, last_day, closes)
    ):
        logger.info(
            "Detected split/rescaling in %s closes; resyncing full history",
            asset.symbol,
        )
        closes = [
            (day, close)
            for day, close in await YahooFinanceService.get_daily_closes(
                ticker, start=None
            )
            if day < today
        ]

    for batch in _batches(closes):
        stmt = insert(AssetDailyClose).values(
            [
                {
                    "asset_id": asset.id,
                    "day": day,
                    "close": close,
                    "currency": asset.currency,
                }
                for day, close in batch
            ]
        )
        await db.execute(
            stmt.on_conflict_do_update(
                constraint="uq_asset_daily_close_asset_day",
                set_={
                    "close": stmt.excluded.close,
                    "currency": stmt.excluded.currency,
                },
            )
        )
    return len(closes)


async def sync_usd_mxn(db: AsyncSession, *, today: date) -> int:
    """Store the missing settled USD/MXN closes. Returns how many rows were written."""
    last_day = (await db.execute(select(func.max(UsdMxnDailyRate.day)))).scalar_one()
    start = _fetch_start(last_day, today)
    if start == today:
        return 0

    rates = [
        (day, rate)
        for day, rate in await YahooFinanceService.get_daily_closes(
            USD_MXN_TICKER, start=start
        )
        if day < today
    ]
    for batch in _batches(rates):
        stmt = insert(UsdMxnDailyRate).values(
            [{"day": day, "rate": rate} for day, rate in batch]
        )
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=[UsdMxnDailyRate.day],
                set_={"rate": stmt.excluded.rate},
            )
        )
    return len(rates)


async def closes_by_asset(
    db: AsyncSession, asset_ids: list[int], *, since: date | None
) -> dict[int, list[tuple[date, Decimal]]]:
    """Each asset's closes from `since` (and the last one before it), by day."""
    query = select(AssetDailyClose.asset_id, AssetDailyClose.day, AssetDailyClose.close)
    query = query.where(AssetDailyClose.asset_id.in_(asset_ids))
    if since is not None:
        query = query.where(AssetDailyClose.day >= since - FILL_LOOKBACK)
    rows = await db.execute(query.order_by(AssetDailyClose.day))
    result: dict[int, list[tuple[date, Decimal]]] = {}
    for asset_id, day, close in rows.all():
        result.setdefault(asset_id, []).append((day, close))
    return result


async def sync_new_asset(asset_id: int, *, today: date) -> None:
    """Store a newly held asset's history now, rather than at the snapshot
    worker's next run, so its price chart and estimated history show at once.

    Runs after the response with its own session; a failure is left for the
    worker to retry.
    """
    async with async_session() as db:
        asset = await crud.asset.get(db, id=asset_id)
        if asset is None:
            return
        try:
            await sync_asset(db, asset, today=today)
            await sync_usd_mxn(db, today=today)
            await db.commit()
        except Exception:
            logger.exception("Price history sync failed for new asset %s", asset_id)


def thin_closes(
    closes: list[tuple[date, Decimal]],
) -> list[tuple[date, Decimal]]:
    """Every close of the last DAILY_SPAN; before it, the last close of each week."""
    if not closes:
        return []
    daily_from = closes[-1][0] - DAILY_SPAN
    thinned = []
    for index, (day, close) in enumerate(closes):
        is_last_of_week = (
            index + 1 == len(closes)
            or closes[index + 1][0].isocalendar()[:2] != day.isocalendar()[:2]
        )
        if day >= daily_from or is_last_of_week:
            thinned.append((day, close))
    return thinned


async def first_close_days(db: AsyncSession, asset_ids: list[int]) -> dict[int, date]:
    rows = await db.execute(
        select(AssetDailyClose.asset_id, func.min(AssetDailyClose.day))
        .where(AssetDailyClose.asset_id.in_(asset_ids))
        .group_by(AssetDailyClose.asset_id)
    )
    return dict(rows.all())


async def usd_mxn_rates(
    db: AsyncSession, *, since: date | None
) -> list[tuple[date, Decimal]]:
    query = select(UsdMxnDailyRate.day, UsdMxnDailyRate.rate)
    if since is not None:
        query = query.where(UsdMxnDailyRate.day >= since - FILL_LOOKBACK)
    rows = await db.execute(query.order_by(UsdMxnDailyRate.day))
    return [(day, rate) for day, rate in rows.all()]
