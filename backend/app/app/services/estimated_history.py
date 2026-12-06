"""Estimated portfolio history from daily closing prices.

Stored history starts on the first day the snapshot worker saw a portfolio,
so a portfolio entered today has one point. For the days before its first
stored valuation, the performance chart shows an estimate: the positions the
ledger implies on each day, valued at that day's close.

An opening position records no real purchase date, so a holding opened before
that first valuation is taken as held for as far back as prices go; dated
buys and sells apply on their dates. The estimate starts on the first day every
such holding's asset has a price. Holdings with no price history (crypto,
CETES, manual assets) are left out, value and cost alike, as the snapshot
worker does for unpriced holdings. Estimates draw the chart only: returns
come from stored snapshots.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.core.config import settings
from app.models.asset import Currency
from app.services import investment_ledger as ledger
from app.services import price_history
from app.services.snapshot_history import Position, positions_at

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
ONE = Decimal("1")
# Older estimated days are kept one per week to bound the response size.
DAILY_SPAN = price_history.DAILY_SPAN
_HELD_SINCE_EVER = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class EstimatedPoint:
    day: date
    value: Decimal  # in the requested currency
    invested: Decimal  # combined cost basis, in the requested currency


@dataclass(frozen=True)
class _Priced:
    holding: models.Holding
    asset_currency: Currency
    positions: list[Position]
    final_split_factor: Decimal
    closes: list[tuple[date, Decimal]]


def estimate_days(first: date, last: date) -> list[date]:
    """Every day of the last DAILY_SPAN up to `last`, one per week before."""
    days = []
    day = last
    while day >= first:
        days.append(day)
        day -= timedelta(days=1) if last - day < DAILY_SPAN else timedelta(days=7)
    return days[::-1]


def _close_on(series: Sequence[tuple[date, Decimal]], day: date) -> Decimal | None:
    """The last value on or before `day`, unless it is too old to stand for it."""
    index = bisect_right(series, (day, Decimal("Infinity"))) - 1
    if index < 0 or day - series[index][0] > price_history.FILL_LOOKBACK:
        return None
    return series[index][1]


def _convert(
    amount: Decimal, from_currency: Currency, to_currency: Currency, rate: Decimal
) -> Decimal:
    if from_currency == to_currency:
        return amount
    return amount * rate if to_currency == Currency.MXN else amount / rate


def _opened_before(cutoff: datetime):
    """Ledger order for the estimate: openings recorded by `cutoff` come first."""

    def when(entry: ledger.LedgerRow) -> datetime:
        if entry.notes == ledger.OPENING_NOTE and entry.executed_at <= cutoff:
            return _HELD_SINCE_EVER
        return entry.executed_at

    return when


async def estimated_points(
    db: AsyncSession,
    *,
    holdings: Sequence[models.Holding],
    currency: Currency,
    start: date | None,
    before: date,
    cutoff: datetime,
) -> list[EstimatedPoint]:
    """Estimated valuations from `start` (or as far back as prices go) up to
    the day before `before`, the first stored or live valuation; `cutoff` is
    when that valuation was captured."""
    asset_ids = sorted({h.asset_id for h in holdings})
    if not asset_ids:
        return []
    first_closes = await price_history.first_close_days(db, asset_ids)
    rates = await price_history.usd_mxn_rates(db, since=start)
    if not first_closes or not rates:
        return []

    held_ever = _opened_before(cutoff)
    candidates = []
    for holding in holdings:
        if holding.asset_id not in first_closes:
            continue
        transactions = await ledger.holding_transactions(db, holding)
        if not transactions and (holding.created_at or cutoff) > cutoff:
            continue
        candidates.append((holding, transactions))
    if not candidates:
        return []

    first = max([first_closes[h.asset_id] for h, _ in candidates] + [rates[0][0]])
    if start is not None:
        first = max(first, start)
    last = before - timedelta(days=1)
    if first > last:
        return []

    days = estimate_days(first, last)
    tz = ZoneInfo(settings.PORTFOLIO_SNAPSHOT_TIMEZONE)
    moments = [datetime.combine(day, time.max, tz) for day in days]
    closes = await price_history.closes_by_asset(db, asset_ids, since=days[0])
    fallback_rate = rates[-1][1]

    priced = []
    for holding, transactions in candidates:
        if not transactions:
            # A holding no transaction explains: its position, all along.
            held = Position(holding.quantity, holding.total_invested, ONE)
            positions, final_factor = [held] * len(moments), ONE
        else:
            try:
                *positions, final = positions_at(
                    transactions,
                    [*moments, datetime.max.replace(tzinfo=timezone.utc)],
                    cost_currency=holding.cost_currency,
                    fallback_rate=fallback_rate,
                    when=held_ever,
                )
            except ledger.LedgerError:
                logger.warning("Ledger of holding %s does not replay", holding.id)
                continue
            final_factor = final.split_factor
        asset = await crud.asset.get(db, id=holding.asset_id)
        priced.append(
            _Priced(
                holding=holding,
                asset_currency=asset.currency,
                positions=positions,
                final_split_factor=final_factor,
                closes=closes.get(holding.asset_id, []),
            )
        )

    points = []
    for index, day in enumerate(days):
        rate = _close_on(rates, day)
        if rate is None:
            continue
        value = invested = ZERO
        for item in priced:
            position = item.positions[index]
            close = _close_on(item.closes, day)
            if position.quantity <= 0 or close is None:
                continue
            # Closes are split-adjusted, so value the units as they count today.
            units = position.quantity * item.final_split_factor / position.split_factor
            value += _convert(units * close, item.asset_currency, currency, rate)
            invested += _convert(
                position.cost, item.holding.cost_currency, currency, rate
            )
        points.append(EstimatedPoint(day=day, value=value, invested=invested))
    return points
