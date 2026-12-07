"""Estimated portfolio history from daily closing prices.

Stored history starts on the first day the snapshot worker saw a portfolio,
so a portfolio entered today has one point. For the days before its first
stored valuation, the performance chart shows an estimate: the positions the
ledger implies on each day, valued at that day's close.

An opening position records no real purchase date, so a holding opened before
that first valuation is taken as held for as far back as prices go; dated
buys and sells apply on their dates. The estimate starts on the first day every
ever-held holding's asset has a price (or, for dated-only portfolios, the first
day any holding was both held and priced). Holdings with no price history
(crypto, CETES, manual assets) are left out, value and cost alike, as the
snapshot worker does for unpriced holdings, and counted in `excluded_holdings`.
Estimates draw the chart only: returns come from stored snapshots.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models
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
class EstimatedHistory:
    points: list[EstimatedPoint]
    excluded_holdings: int = 0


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
    """Ledger order for the estimate: synthetic openings recorded by `cutoff` come first."""

    def when(entry: ledger.LedgerRow) -> datetime:
        if ledger.is_opening_transaction(entry) and entry.executed_at <= cutoff:
            return _HELD_SINCE_EVER
        return entry.executed_at

    return when


def _is_ever_held(
    holding: models.Holding,
    transactions: Sequence[models.InvestmentTransaction],
    cutoff: datetime,
) -> bool:
    if not transactions:
        return (holding.created_at or cutoff) <= cutoff
    return any(
        ledger.is_opening_transaction(t) and t.executed_at <= cutoff
        for t in transactions
    )


def _was_held_before_cutoff(
    holding: models.Holding,
    transactions: Sequence[models.InvestmentTransaction],
    cutoff: datetime,
) -> bool:
    if not transactions:
        return (holding.created_at or cutoff) <= cutoff
    return any(t.executed_at <= cutoff for t in transactions)


async def _batch_transactions(
    db: AsyncSession, holdings: Sequence[models.Holding]
) -> dict[int, list[models.InvestmentTransaction]]:
    holding_ids = [h.id for h in holdings]
    if not holding_ids:
        return {}
    rows = (
        (
            await db.execute(
                select(models.InvestmentTransaction).where(
                    models.InvestmentTransaction.holding_id.in_(holding_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    by_holding: dict[int, list[models.InvestmentTransaction]] = {}
    for tx in rows:
        by_holding.setdefault(tx.holding_id, []).append(tx)
    return by_holding


async def _asset_currencies(
    db: AsyncSession, holdings: Sequence[models.Holding]
) -> dict[int, Currency]:
    currencies: dict[int, Currency] = {}
    missing_asset_ids: set[int] = set()
    for holding in holdings:
        if "asset" not in sa_inspect(holding).unloaded and holding.asset is not None:
            currencies[holding.asset_id] = holding.asset.currency
        else:
            missing_asset_ids.add(holding.asset_id)
    if missing_asset_ids:
        rows = await db.execute(
            select(models.Asset.id, models.Asset.currency).where(
                models.Asset.id.in_(missing_asset_ids)
            )
        )
        currencies.update(rows.all())
    return currencies


async def estimated_history(
    db: AsyncSession,
    *,
    holdings: Sequence[models.Holding],
    currency: Currency,
    start: date | None,
    before: date,
    cutoff: datetime,
) -> EstimatedHistory:
    """Estimated valuations from `start` (or as far back as prices go) up to
    the day before `before`, the first stored or live valuation; `cutoff` is
    when that valuation was captured. Also reports how many active holdings
    held before `cutoff` were excluded due to missing price history or an
    unreplayable ledger."""
    asset_ids = sorted({h.asset_id for h in holdings})
    if not asset_ids:
        return EstimatedHistory(points=[], excluded_holdings=0)
    first_closes = await price_history.first_close_days(db, asset_ids)
    if not first_closes:
        return EstimatedHistory(points=[], excluded_holdings=0)

    tx_by_holding = await _batch_transactions(db, holdings)
    asset_currencies = await _asset_currencies(db, holdings)
    tz = ZoneInfo(settings.PORTFOLIO_SNAPSHOT_TIMEZONE)

    candidates: list[
        tuple[models.Holding, list[models.InvestmentTransaction], bool]
    ] = []
    excluded_holdings = 0
    for holding in holdings:
        transactions = tx_by_holding.get(holding.id, [])
        if holding.asset_id not in first_closes:
            if holding.quantity > 0 and _was_held_before_cutoff(
                holding, transactions, cutoff
            ):
                excluded_holdings += 1
            continue
        if not transactions and (holding.created_at or cutoff) > cutoff:
            continue
        ever_held = _is_ever_held(holding, transactions, cutoff)
        if not ever_held and not any(t.executed_at <= cutoff for t in transactions):
            continue
        candidates.append((holding, transactions, ever_held))
    if not candidates:
        return EstimatedHistory(points=[], excluded_holdings=0)

    ever_held_starts = [
        first_closes[h.asset_id] for h, _, ever_held in candidates if ever_held
    ]
    if ever_held_starts:
        # Start when every ever-held holding has a price; dated buys added later
        # don't clip earlier history even if their asset IPO'd recently.
        first = max(ever_held_starts)
    else:
        dated_starts = [
            max(
                first_closes[h.asset_id],
                min(
                    t.executed_at.astimezone(tz).date()
                    for t in txs
                    if t.executed_at <= cutoff
                ),
            )
            for h, txs, _ in candidates
        ]
        first = min(dated_starts)

    needs_fx = any(
        asset_currencies.get(h.asset_id) != currency
        or h.cost_currency != currency
        or any(
            t.currency != h.cost_currency and ledger.transaction_rate(t) is None
            for t in txs
        )
        for h, txs, _ in candidates
    )
    rates: list[tuple[date, Decimal]] = []
    if needs_fx:
        rates = await price_history.usd_mxn_rates(db, since=start)
        if not rates:
            return EstimatedHistory(points=[], excluded_holdings=0)
        first = max(first, rates[0][0])

    if start is not None:
        first = max(first, start)
    last = before - timedelta(days=1)
    if first > last:
        return EstimatedHistory(points=[], excluded_holdings=0)

    days = estimate_days(first, last)
    moments = [datetime.combine(day, time.max, tz) for day in days]
    candidate_asset_ids = sorted({h.asset_id for h, _, _ in candidates})
    closes = await price_history.closes_by_asset(db, candidate_asset_ids, since=days[0])
    fallback_rate = rates[-1][1] if needs_fx else ONE
    held_ever = _opened_before(cutoff)

    priced: list[_Priced] = []
    for holding, transactions, _ in candidates:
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
                if holding.quantity > 0:
                    excluded_holdings += 1
                continue
            final_factor = final.split_factor
        asset_currency = asset_currencies.get(holding.asset_id, holding.cost_currency)
        priced.append(
            _Priced(
                holding=holding,
                asset_currency=asset_currency,
                positions=positions,
                final_split_factor=final_factor,
                closes=closes.get(holding.asset_id, []),
            )
        )

    points: list[EstimatedPoint] = []
    for index, day in enumerate(days):
        if needs_fx:
            rate = _close_on(rates, day)
            if rate is None:
                continue
        else:
            rate = ONE
        value = invested = ZERO
        has_position = False
        for item in priced:
            position = item.positions[index]
            close = _close_on(item.closes, day)
            if position.quantity <= 0 or close is None:
                continue
            has_position = True
            # Closes are split-adjusted, so value the units as they count today.
            units = position.quantity * item.final_split_factor / position.split_factor
            value += _convert(units * close, item.asset_currency, currency, rate)
            invested += _convert(
                position.cost, item.holding.cost_currency, currency, rate
            )
        if not points and not has_position:
            continue
        points.append(EstimatedPoint(day=day, value=value, invested=invested))
    return EstimatedHistory(
        points=points,
        excluded_holdings=excluded_holdings if points else 0,
    )


async def estimated_points(
    db: AsyncSession,
    *,
    holdings: Sequence[models.Holding],
    currency: Currency,
    start: date | None,
    before: date,
    cutoff: datetime,
) -> list[EstimatedPoint]:
    """Convenience wrapper returning only the estimated points."""
    return (
        await estimated_history(
            db,
            holdings=holdings,
            currency=currency,
            start=start,
            before=before,
            cutoff=cutoff,
        )
    ).points
