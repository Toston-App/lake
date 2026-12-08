"""Daily closing prices of held assets and the USD/MXN rate.

The first sync of an asset stores its whole history; later syncs refetch the
last week, so a close updated after settlement is replaced by the final one,
and a stock split that rescales earlier closes triggers a full resync. Only
assets Yahoo prices (BMV, NYSE, NASDAQ) have history.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Date, bindparam, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud
from app.db.session import async_session
from app.models.asset import Asset, Currency, Market
from app.models.price_history import AssetDailyClose, UsdMxnDailyRate
from app.services.portfolio_snapshot import portfolio_today
from app.services.yahoo_finance import YahooFinanceService

if TYPE_CHECKING:
    from fastapi import BackgroundTasks

logger = logging.getLogger(__name__)
_background_tasks: set[asyncio.Task[Any]] = set()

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


@dataclass(frozen=True)
class SyncOutcome:
    """Result of syncing a daily history series up to ``today``."""

    written: int
    settled: bool


async def _fetch_settled_closes(
    ticker: str, *, start: date | None, today: date
) -> list[tuple[date, Decimal]]:
    return [
        (day, close)
        for day, close in await YahooFinanceService.get_daily_closes(
            ticker, start=start
        )
        if day < today
    ]


def _is_settled(
    last_day: date | None, rows: Sequence[tuple[date, Decimal]], today: date
) -> bool:
    latest_day = max((day for day, _ in rows), default=None)
    if last_day is not None and (latest_day is None or last_day > latest_day):
        latest_day = last_day
    return latest_day is not None and latest_day >= _previous_weekday(today)


async def sync_asset(db: AsyncSession, asset: Asset, *, today: date) -> SyncOutcome:
    """Store the asset's missing settled closes."""
    if asset.market not in HISTORY_MARKETS:
        return SyncOutcome(written=0, settled=True)
    last_day = (
        await db.execute(
            select(func.max(AssetDailyClose.day)).where(
                AssetDailyClose.asset_id == asset.id
            )
        )
    ).scalar_one()
    start = _fetch_start(last_day, today)
    if start == today:
        return SyncOutcome(written=0, settled=True)

    ticker = YahooFinanceService.get_yahoo_ticker(asset.symbol, asset.market)
    closes = await _fetch_settled_closes(ticker, start=start, today=today)
    if last_day is not None and await _detect_retroactive_rescaling(
        db, asset.id, last_day, closes
    ):
        logger.info(
            "Detected split/rescaling in %s closes; resyncing full history",
            asset.symbol,
        )
        closes = await _fetch_settled_closes(ticker, start=None, today=today)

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
    return SyncOutcome(
        written=len(closes), settled=_is_settled(last_day, closes, today)
    )


async def sync_usd_mxn(db: AsyncSession, *, today: date) -> SyncOutcome:
    """Store the missing settled USD/MXN closes."""
    last_day = (await db.execute(select(func.max(UsdMxnDailyRate.day)))).scalar_one()
    start = _fetch_start(last_day, today)
    if start == today:
        return SyncOutcome(written=0, settled=True)

    rates = await _fetch_settled_closes(USD_MXN_TICKER, start=start, today=today)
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
    return SyncOutcome(written=len(rates), settled=_is_settled(last_day, rates, today))


_DAILY_CLOSES_ON = text(
    """
    SELECT t.idx, c.close, c.currency
    FROM unnest(CAST(:days AS date[])) WITH ORDINALITY AS t(day, idx)
    JOIN LATERAL (
        SELECT close, currency FROM asset_daily_close
        WHERE asset_id = :asset_id
          AND day <= t.day
          AND day >= t.day - CAST(:max_age_days AS integer)
        ORDER BY day DESC
        LIMIT 1
    ) c ON true
    """
).bindparams(bindparam("days", type_=ARRAY(Date)))


async def daily_closes_on(
    db: AsyncSession, asset_id: int, days: Sequence[date]
) -> dict[int, tuple[Decimal, Currency]]:
    """The asset's last split-adjusted daily close on or before each day, keyed by index."""
    if not days:
        return {}
    rows = await db.execute(
        _DAILY_CLOSES_ON,
        {
            "days": list(days),
            "asset_id": asset_id,
            "max_age_days": FILL_LOOKBACK.days,
        },
    )
    return {
        int(idx) - 1: (Decimal(close), Currency(currency))
        for idx, close, currency in rows.all()
    }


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
    try:
        async with async_session() as db:
            asset = await crud.asset.get(db, id=asset_id)
            if asset is None:
                return
            await sync_asset(db, asset, today=today)
            await sync_usd_mxn(db, today=today)
            await db.commit()
    except Exception:
        logger.exception("Price history sync failed for new asset %s", asset_id)


def _on_sync_task_done(task: asyncio.Task[Any]) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Background price history sync task failed",
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def schedule_new_asset_sync(
    asset_id: int,
    *,
    today: date | None = None,
    background_tasks: BackgroundTasks | None = None,
) -> None:
    """Schedule a background history sync for a newly held asset."""
    sync_day = today if today is not None else portfolio_today()
    if background_tasks is not None:
        background_tasks.add_task(sync_new_asset, asset_id, today=sync_day)
        return
    task = asyncio.create_task(sync_new_asset(asset_id, today=sync_day))
    _background_tasks.add(task)
    task.add_done_callback(_on_sync_task_done)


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
