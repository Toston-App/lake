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

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from app.schemas.portfolio import PerformancePeriod

ZERO = Decimal("0")
ONE = Decimal("1")
FLAT_DAY_THRESHOLD = Decimal("0.005")
MIN_DAYS_FOR_ANNUALIZED = 90.0
MIN_STEPS_FOR_VOLATILITY = 5
MIN_AVG_STEP_DAYS_FOR_VOLATILITY = 0.5
DAYS_PER_YEAR = 365.25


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
class DayPerformance:
    """Single-step contribution-neutral market move."""

    day: date
    gain: Decimal
    return_pct: Decimal


@dataclass(frozen=True)
class PerformanceResult:
    absolute_return: Decimal
    net_contributions: Decimal
    percentage_return: Decimal  # time-weighted, percent, e.g. 12.5
    money_weighted_return: Decimal  # Modified Dietz, percent
    annualized_return: Decimal | None = None
    volatility_pct: Decimal | None = None
    max_drawdown_pct: Decimal | None = None
    max_drawdown_peak_date: date | None = None
    max_drawdown_trough_date: date | None = None
    period_high: Decimal | None = None
    period_high_date: date | None = None
    period_low: Decimal | None = None
    period_low_date: date | None = None
    best_day: DayPerformance | None = None
    worst_day: DayPerformance | None = None
    positive_days: int = 0
    negative_days: int = 0
    flat_days: int = 0
    holding_gains: dict[int, Decimal] = field(default_factory=dict)
    holding_returns_pct: dict[int, Decimal] = field(default_factory=dict)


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


def market_gain_by_holding(
    prev: Valuation, cur: Valuation, splits: Sequence[SplitEvent]
) -> dict[int, tuple[Decimal, Decimal]]:
    """Per-holding (gain, step_return_fraction) earned between `prev` and `cur`."""
    breakdown: dict[int, tuple[Decimal, Decimal]] = {}
    for holding_id, (q0, v0) in prev.positions.items():
        if holding_id not in cur.positions:
            continue
        q1, v1 = cur.positions[holding_id]
        if q0 <= 0 or q1 <= 0:
            continue
        # Pre-split units expressed in post-split units.
        q0_adj = q0 * _split_factor(holding_id, prev, cur, splits)
        delta = q0_adj * (v1 / q1) - v0
        step_ret = delta / v0 if v0 > 0 else ZERO
        breakdown[holding_id] = (delta, step_ret)
    return breakdown


def market_gain(
    prev: Valuation, cur: Valuation, splits: Sequence[SplitEvent]
) -> Decimal:
    """Gain earned between `prev` and `cur` by the units held at `prev`."""
    return sum(
        (delta for delta, _ in market_gain_by_holding(prev, cur, splits).values()),
        ZERO,
    )


def _annualized_volatility(
    step_returns: Sequence[float], span_days: float
) -> Decimal | None:
    count = len(step_returns)
    if count < MIN_STEPS_FOR_VOLATILITY or span_days <= 0:
        return None
    avg_step_days = span_days / count
    if avg_step_days < MIN_AVG_STEP_DAYS_FOR_VOLATILITY:
        return None
    mean = sum(step_returns) / count
    variance = sum((r - mean) ** 2 for r in step_returns) / (count - 1)
    ann_vol = math.sqrt(variance) * math.sqrt(DAYS_PER_YEAR / avg_step_days) * 100.0
    if not math.isfinite(ann_vol):
        return None
    return Decimal(str(ann_vol))


def compute_performance(
    valuations: Sequence[Valuation], splits: Sequence[SplitEvent]
) -> PerformanceResult:
    """Chain per-pair market gains; `valuations` must be sorted by captured_at."""
    if len(valuations) < 2:
        return PerformanceResult(ZERO, ZERO, ZERO, ZERO)

    start, end = valuations[0], valuations[-1]
    span = (end.captured_at - start.captured_at).total_seconds()
    span_days = span / 86400.0

    growth = ONE
    peak_growth = ONE
    peak_date = start.day
    has_capital = start.value > 0
    max_drawdown = ZERO
    dd_peak_date: date | None = None
    dd_trough_date: date | None = None

    total_gain = ZERO
    weighted_flows = ZERO
    holding_gains: dict[int, Decimal] = {}
    holding_growth: dict[int, Decimal] = {}

    day_returns: list[DayPerformance] = []
    step_return_floats: list[float] = []
    positive_days = 0
    negative_days = 0
    flat_days = 0

    for prev, cur in pairwise(valuations):
        per_holding = market_gain_by_holding(prev, cur, splits)
        gain = ZERO
        for holding_id, (delta, h_ret) in per_holding.items():
            gain += delta
            holding_gains[holding_id] = holding_gains.get(holding_id, ZERO) + delta
            holding_growth[holding_id] = holding_growth.get(holding_id, ONE) * (
                ONE + h_ret
            )

        total_gain += gain
        period_return = gain / prev.value if prev.value > 0 else ZERO
        growth *= ONE + period_return

        if not has_capital:
            if cur.value > 0:
                has_capital = True
                peak_growth = growth
                peak_date = cur.day
        elif growth > peak_growth:
            peak_growth = growth
            peak_date = cur.day
        elif peak_growth > ZERO:
            drawdown = (growth - peak_growth) / peak_growth * 100
            if drawdown < max_drawdown:
                max_drawdown = drawdown
                dd_peak_date = peak_date
                dd_trough_date = cur.day

        if prev.value > 0:
            step_pct = period_return * 100
            day_returns.append(
                DayPerformance(day=cur.day, gain=gain, return_pct=step_pct)
            )
            step_return_floats.append(float(period_return))
            if gain >= FLAT_DAY_THRESHOLD:
                positive_days += 1
            elif gain <= -FLAT_DAY_THRESHOLD:
                negative_days += 1
            else:
                flat_days += 1

        flow = (cur.value - prev.value) - gain
        if flow and span > 0:
            midpoint = prev.captured_at + (cur.captured_at - prev.captured_at) / 2
            remaining = (end.captured_at - midpoint).total_seconds()
            weighted_flows += flow * Decimal(str(remaining / span))

    capital = start.value + weighted_flows

    high_val = max(valuations, key=lambda v: v.value)
    low_val = min(valuations, key=lambda v: v.value)

    positive_day_moves = [d for d in day_returns if d.gain >= FLAT_DAY_THRESHOLD]
    negative_day_moves = [d for d in day_returns if d.gain <= -FLAT_DAY_THRESHOLD]
    best_day = (
        max(positive_day_moves, key=lambda d: (d.return_pct, d.gain))
        if positive_day_moves
        else None
    )
    worst_day = (
        min(negative_day_moves, key=lambda d: (d.return_pct, d.gain))
        if negative_day_moves
        else None
    )

    annualized_return: Decimal | None = None
    if span_days >= MIN_DAYS_FOR_ANNUALIZED and growth > ZERO:
        try:
            annualized_val = (
                float(growth) ** (DAYS_PER_YEAR / span_days) - 1.0
            ) * 100.0
        except OverflowError:
            annualized_val = math.inf
        if math.isfinite(annualized_val):
            annualized_return = Decimal(str(annualized_val))

    holding_returns_pct = {hid: (g - ONE) * 100 for hid, g in holding_growth.items()}

    return PerformanceResult(
        absolute_return=total_gain,
        net_contributions=(end.value - start.value) - total_gain,
        percentage_return=(growth - ONE) * 100,
        money_weighted_return=total_gain / capital * 100 if capital > 0 else ZERO,
        annualized_return=annualized_return,
        volatility_pct=_annualized_volatility(step_return_floats, span_days),
        max_drawdown_pct=max_drawdown,
        max_drawdown_peak_date=dd_peak_date,
        max_drawdown_trough_date=dd_trough_date,
        period_high=high_val.value,
        period_high_date=high_val.day,
        period_low=low_val.value,
        period_low_date=low_val.day,
        best_day=best_day,
        worst_day=worst_day,
        positive_days=positive_days,
        negative_days=negative_days,
        flat_days=flat_days,
        holding_gains=holding_gains,
        holding_returns_pct=holding_returns_pct,
    )
