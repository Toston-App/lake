"""
Contribution-neutral, holdings-based time-weighted return (TWR).

For each pair of consecutive valuations, the market gain is what the units held
at the earlier valuation earned by the later one, priced at the later unit
value. That covers both price and currency moves. Everything else in the value
change is money moved in or out (buys, sells, deletes, edits, transfers). Daily
returns are chained into the period's percentage return.

Known approximations:
- Units bought during a day earn no gain until the next snapshot.
- A position sold in full loses the price move between its last snapshot and
  the sale.
- The sale price of a partial sell is assumed to equal the next snapshot's unit
  value.
- Dividends are not counted as return.
- Splits are detected only via SPLIT transactions. A split entered by editing
  quantity with PUT /holdings shows as one day with a large loss.

The money-weighted return (Modified Dietz) divides the same absolute return by
the capital at work: the start value plus each net contribution weighted by the
share of the period it was invested. It answers "what did my money earn" and,
unlike the time-weighted return, always has the sign of the absolute return.
Contributions are placed halfway between the two valuations they fall between.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from app.schemas.portfolio import PerformancePeriod

ZERO = Decimal("0")
ONE = Decimal("1")


_PERIOD_DAYS = {
    PerformancePeriod.ONE_WEEK: 7,
    PerformancePeriod.ONE_MONTH: 30,
    PerformancePeriod.THREE_MONTHS: 90,
    PerformancePeriod.SIX_MONTHS: 182,
    PerformancePeriod.ONE_YEAR: 365,
}


def period_start(period: PerformancePeriod, today: date) -> date | None:
    """First day of the window; None means no lower bound (ALL)."""
    if period == PerformancePeriod.ALL:
        return None
    if period == PerformancePeriod.YEAR_TO_DATE:
        return date(today.year, 1, 1)
    return today - timedelta(days=_PERIOD_DAYS[period])


@dataclass(frozen=True)
class Valuation:
    """Portfolio state at one moment, already expressed in the response currency."""

    day: date
    captured_at: datetime  # tz-aware
    value: Decimal
    invested: Decimal  # combined cost basis
    positions: dict[int, tuple[Decimal, Decimal]]  # holding_id -> (quantity, value)


@dataclass(frozen=True)
class SplitEvent:
    holding_id: int
    recorded_at: datetime  # tz-aware
    ratio: Decimal  # 4 for a 4:1 split


@dataclass(frozen=True)
class PerformanceResult:
    absolute_return: Decimal
    net_contributions: Decimal
    percentage_return: Decimal  # time-weighted, percent, e.g. 12.5
    money_weighted_return: Decimal  # Modified Dietz, percent


def _split_factor(
    holding_id: int, prev: Valuation, cur: Valuation, splits: Sequence[SplitEvent]
) -> Decimal:
    factor = ONE
    for split in splits:
        if (
            split.holding_id == holding_id
            and prev.captured_at < split.recorded_at <= cur.captured_at
        ):
            factor *= split.ratio
    return factor


def market_gain(
    prev: Valuation, cur: Valuation, splits: Sequence[SplitEvent]
) -> Decimal:
    """Gain earned between `prev` and `cur` by the units held at `prev`."""
    gain = ZERO
    for holding_id, (q0, v0) in prev.positions.items():
        if holding_id not in cur.positions:
            continue
        q1, v1 = cur.positions[holding_id]
        if q0 <= 0 or q1 <= 0:
            continue
        # Pre-split units expressed in post-split units.
        q0_adj = q0 * _split_factor(holding_id, prev, cur, splits)
        gain += q0_adj * (v1 / q1) - v0
    return gain


def compute_performance(
    valuations: Sequence[Valuation], splits: Sequence[SplitEvent]
) -> PerformanceResult:
    """Chain per-pair market gains; `valuations` must be sorted by captured_at."""
    if len(valuations) < 2:
        return PerformanceResult(ZERO, ZERO, ZERO, ZERO)

    start, end = valuations[0], valuations[-1]
    span = (end.captured_at - start.captured_at).total_seconds()

    growth = ONE
    total_gain = ZERO
    weighted_flows = ZERO
    for prev, cur in pairwise(valuations):
        gain = market_gain(prev, cur, splits)
        total_gain += gain
        period_return = gain / prev.value if prev.value > 0 else ZERO
        growth *= ONE + period_return

        flow = (cur.value - prev.value) - gain
        if flow and span > 0:
            midpoint = prev.captured_at + (cur.captured_at - prev.captured_at) / 2
            remaining = (end.captured_at - midpoint).total_seconds()
            weighted_flows += flow * Decimal(str(remaining / span))

    capital = start.value + weighted_flows
    return PerformanceResult(
        absolute_return=total_gain,
        net_contributions=(end.value - start.value) - total_gain,
        percentage_return=(growth - ONE) * 100,
        money_weighted_return=total_gain / capital * 100 if capital > 0 else ZERO,
    )
