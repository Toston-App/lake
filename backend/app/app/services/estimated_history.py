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
snapshot worker does for unpriced holdings, and counted in ``excluded_holdings``.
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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.core.config import settings
from app.models.asset import Currency
from app.services import price_history
from app.services.ledger_math import (
    LedgerError,
    LedgerRow,
    convert_amount,
    is_opening_transaction,
    transaction_rate,
)
from app.services.snapshot_history import Moment, Position, positions_at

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
class _Candidate:
    holding: models.Holding
    transactions: list[models.InvestmentTransaction]
    ever_held: bool
    start_day: date


@dataclass(frozen=True)
class _Priced:
    holding: models.Holding
    asset_currency: Currency
    positions: list[Position]
    final_split_factor: Decimal
    closes: list[tuple[date, Decimal]]


def estimate_days(first: date, last: date) -> list[date]:
    """Every day of the last DAILY_SPAN up to ``last``, one per week before."""
    days = []
    day = last
    while day >= first:
        days.append(day)
        day -= timedelta(days=1) if last - day < DAILY_SPAN else timedelta(days=7)
    return days[::-1]


def _close_on(series: Sequence[tuple[date, Decimal]], day: date) -> Decimal | None:
    """The last value on or before ``day``, unless it is too old to stand for it."""
    index = bisect_right(series, (day, Decimal("Infinity"))) - 1
    if index < 0 or day - series[index][0] > price_history.FILL_LOOKBACK:
        return None
    return series[index][1]


def _opened_before(cutoff: datetime) -> Moment:
    """Ledger order for the estimate: synthetic openings recorded by ``cutoff`` come first."""

    def when(entry: LedgerRow) -> datetime:
        if is_opening_transaction(entry) and entry.executed_at <= cutoff:
            return _HELD_SINCE_EVER
        return entry.executed_at

    return when


async def _load_transactions(
    db: AsyncSession, holdings: Sequence[models.Holding]
) -> dict[int, list[models.InvestmentTransaction]]:
    by_owner: dict[int, list[int]] = {}
    for holding in holdings:
        by_owner.setdefault(holding.owner_id, []).append(holding.id)
    result: dict[int, list[models.InvestmentTransaction]] = {}
    for owner_id, holding_ids in by_owner.items():
        result.update(
            await crud.investment_transaction.get_all_by_holdings(
                db, holding_ids=holding_ids, owner_id=owner_id
            )
        )
    return result


async def _asset_currencies(
    db: AsyncSession, asset_ids: Sequence[int]
) -> dict[int, Currency]:
    rows = await db.execute(
        select(models.Asset.id, models.Asset.currency).where(
            models.Asset.id.in_(asset_ids)
        )
    )
    return dict(rows.all())


def _classify_holding(
    holding: models.Holding,
    transactions: list[models.InvestmentTransaction],
    *,
    first_close: date | None,
    before: date,
    cutoff: datetime,
    tz: ZoneInfo,
) -> tuple[_Candidate | None, bool]:
    """Classify one holding in a single pass over its transactions.

    Returns ``(candidate, excluded)`` where ``excluded`` is True when an active
    holding held before the estimated window ends (``before``) has no daily
    price history.
    """
    if not transactions:
        if holding.quantity <= 0:
            return None, False
        held_before_cutoff = (holding.created_at or cutoff) <= cutoff
        ever_held = held_before_cutoff
        earliest_tx_day: date | None = None
    else:
        ever_held = False
        earliest_tx_day = None
        for tx in transactions:
            if tx.executed_at <= cutoff:
                if is_opening_transaction(tx):
                    ever_held = True
                tx_day = tx.executed_at.astimezone(tz).date()
                if earliest_tx_day is None or tx_day < earliest_tx_day:
                    earliest_tx_day = tx_day
        held_before_cutoff = earliest_tx_day is not None

    if first_close is None:
        in_window = ever_held or (
            earliest_tx_day is not None and earliest_tx_day < before
        )
        return None, holding.quantity > 0 and in_window
    if not held_before_cutoff:
        return None, False

    start_day = (
        first_close
        if ever_held or earliest_tx_day is None
        else max(first_close, earliest_tx_day)
    )
    return (
        _Candidate(
            holding=holding,
            transactions=transactions,
            ever_held=ever_held,
            start_day=start_day,
        ),
        False,
    )


def _select_candidates(
    holdings: Sequence[models.Holding],
    tx_by_holding: dict[int, list[models.InvestmentTransaction]],
    first_closes: dict[int, date],
    *,
    before: date,
    cutoff: datetime,
    tz: ZoneInfo,
) -> tuple[list[_Candidate], int]:
    candidates: list[_Candidate] = []
    excluded_holdings = 0
    for holding in holdings:
        candidate, excluded = _classify_holding(
            holding,
            tx_by_holding.get(holding.id, []),
            first_close=first_closes.get(holding.asset_id),
            before=before,
            cutoff=cutoff,
            tz=tz,
        )
        if candidate is not None:
            candidates.append(candidate)
        elif excluded:
            excluded_holdings += 1
    return candidates, excluded_holdings


async def _resolve_window_and_fx(
    db: AsyncSession,
    candidates: Sequence[_Candidate],
    asset_currencies: dict[int, Currency],
    *,
    currency: Currency,
    start: date | None,
    before: date,
) -> tuple[list[date], list[tuple[date, Decimal]], bool] | None:
    ever_held_starts = [c.start_day for c in candidates if c.ever_held]
    # Start when every ever-held holding has a price; dated buys added later
    # don't clip earlier history even if their asset IPO'd recently.
    first = (
        max(ever_held_starts)
        if ever_held_starts
        else min(c.start_day for c in candidates)
    )

    needs_fx = any(
        asset_currencies[c.holding.asset_id] != currency
        or c.holding.cost_currency != currency
        or any(
            t.currency != c.holding.cost_currency and transaction_rate(t) is None
            for t in c.transactions
        )
        for c in candidates
    )
    rates: list[tuple[date, Decimal]] = []
    if needs_fx:
        fx_since = max(first, start) if start is not None else first
        rates = await price_history.usd_mxn_rates(db, since=fx_since)
        if not rates:
            return None
        first = max(first, rates[0][0])

    if start is not None:
        first = max(first, start)
    last = before - timedelta(days=1)
    if first > last:
        return None
    return estimate_days(first, last), rates, needs_fx


def _build_points(
    days: Sequence[date],
    priced: Sequence[_Priced],
    *,
    rates: Sequence[tuple[date, Decimal]],
    needs_fx: bool,
    currency: Currency,
) -> list[EstimatedPoint]:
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
            value += convert_amount(
                units * close,
                from_currency=item.asset_currency,
                to_currency=currency,
                usd_mxn_rate=rate,
            )
            invested += convert_amount(
                position.cost,
                from_currency=item.holding.cost_currency,
                to_currency=currency,
                usd_mxn_rate=rate,
            )
        if not points and not has_position:
            continue
        points.append(EstimatedPoint(day=day, value=value, invested=invested))
    return points


async def estimated_history(
    db: AsyncSession,
    *,
    holdings: Sequence[models.Holding],
    currency: Currency,
    start: date | None,
    before: date,
    cutoff: datetime,
) -> EstimatedHistory:
    """Estimated valuations from ``start`` (or as far back as prices go) up to
    the day before ``before``, the first stored or live valuation; ``cutoff`` is
    when that valuation was captured.

    Also reports ``excluded_holdings``: active holdings held before ``cutoff``
    that were omitted due to missing price history or an unreplayable ledger.
    Invariant: when ``points`` is empty, ``excluded_holdings`` is always ``0``
    so callers never display an exclusion banner for a nonexistent estimated
    segment.
    """
    asset_ids = sorted({h.asset_id for h in holdings})
    if not asset_ids:
        return EstimatedHistory(points=[], excluded_holdings=0)
    first_closes = await price_history.first_close_days(db, asset_ids)
    if not first_closes:
        return EstimatedHistory(points=[], excluded_holdings=0)

    tx_by_holding = await _load_transactions(db, holdings)
    asset_currencies = await _asset_currencies(db, asset_ids)
    tz = ZoneInfo(settings.PORTFOLIO_SNAPSHOT_TIMEZONE)

    candidates, excluded_holdings = _select_candidates(
        holdings, tx_by_holding, first_closes, before=before, cutoff=cutoff, tz=tz
    )
    if not candidates:
        return EstimatedHistory(points=[], excluded_holdings=0)

    window = await _resolve_window_and_fx(
        db,
        candidates,
        asset_currencies,
        currency=currency,
        start=start,
        before=before,
    )
    if window is None:
        return EstimatedHistory(points=[], excluded_holdings=0)
    days, rates, needs_fx = window

    moments = [datetime.combine(day, time.max, tz) for day in days]
    candidate_asset_ids = sorted({c.holding.asset_id for c in candidates})
    closes = await price_history.closes_by_asset(db, candidate_asset_ids, since=days[0])
    fallback_rate = rates[-1][1] if needs_fx else ONE
    held_ever = _opened_before(cutoff)

    priced: list[_Priced] = []
    for candidate in candidates:
        holding = candidate.holding
        if not candidate.transactions:
            # A holding no transaction explains: its position, all along.
            held = Position(holding.quantity, holding.total_invested, ONE)
            positions, final_factor = [held] * len(moments), ONE
        else:
            try:
                replayed = positions_at(
                    candidate.transactions,
                    moments,
                    cost_currency=holding.cost_currency,
                    fallback_rate=fallback_rate,
                    when=held_ever,
                )
            except LedgerError:
                logger.warning("Ledger of holding %s does not replay", holding.id)
                if holding.quantity > 0:
                    excluded_holdings += 1
                continue
            positions = replayed.positions
            final_factor = replayed.final_split_factor
        asset_currency = asset_currencies[holding.asset_id]
        priced.append(
            _Priced(
                holding=holding,
                asset_currency=asset_currency,
                positions=positions,
                final_split_factor=final_factor,
                closes=closes.get(holding.asset_id, []),
            )
        )

    points = _build_points(
        days, priced, rates=rates, needs_fx=needs_fx, currency=currency
    )
    return EstimatedHistory(
        points=points,
        excluded_holdings=excluded_holdings if points else 0,
    )
