from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.services.portfolio_performance import (
    SplitEvent,
    Valuation,
    compute_performance,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def v(day_offset, value, positions, invested="0"):
    return Valuation(
        day=(T0 + timedelta(days=day_offset)).date(),
        captured_at=T0 + timedelta(days=day_offset),
        value=Decimal(str(value)),
        invested=Decimal(str(invested)),
        positions={
            holding_id: (Decimal(str(q)), Decimal(str(val)))
            for holding_id, (q, val) in positions.items()
        },
    )


def split(hours_after_t0, ratio, holding_id=1):
    return SplitEvent(
        holding_id=holding_id,
        recorded_at=T0 + timedelta(hours=hours_after_t0),
        ratio=Decimal(str(ratio)),
    )


@pytest.mark.parametrize(
    "valuations,splits,absolute,contributions,pct",
    [
        pytest.param([v(0, 1000, {1: (10, 1000)})], [], 0, 0, 0, id="single-point"),
        pytest.param(
            [v(0, 1000, {1: (10, 1000)}), v(1, 1100, {1: (10, 1100)})],
            [],
            100,
            0,
            10,
            id="price-rise",
        ),
        pytest.param(
            [v(0, 1000, {1: (10, 1000)}), v(1, 2000, {1: (20, 2000)})],
            [],
            0,
            1000,
            0,
            id="buy-at-flat-price",
        ),
        pytest.param(
            [
                v(0, 1000, {1: (10, 1000)}),
                v(1, 1500, {1: (10, 1500)}),
                v(2, 0, {}),
            ],
            [],
            500,
            -1500,
            50,
            id="sell-winner-fully",
        ),
        pytest.param(
            [v(0, 1000, {1: (10, 1000)}), v(1, 600, {1: (5, 600)})],
            [],
            200,
            -600,
            20,
            id="partial-sell-after-rise",
        ),
        pytest.param(
            [v(0, 1000, {1: (10, 1000)}), v(1, 1000, {1: (40, 1000)})],
            [split(12, 4)],
            0,
            0,
            0,
            id="split-between",
        ),
        pytest.param(
            [v(0, 1000, {1: (10, 1000)}), v(1, 1000, {1: (40, 1000)})],
            [split(25, 4)],
            -750,
            750,
            -75,
            id="split-outside-pair-ignored",
        ),
        pytest.param(
            [
                v(0, 1000, {1: (10, 1000)}),
                v(1, 1100, {1: (10, 1100)}),
                v(2, 2200, {1: (20, 2200)}),
                v(3, 2420, {1: (20, 2420)}),
            ],
            [],
            320,
            1100,
            21,
            id="chained-twr",
        ),
        pytest.param(
            [v(0, 0, {}), v(1, 1000, {1: (10, 1000)})],
            [],
            0,
            1000,
            0,
            id="first-buy-from-empty",
        ),
        pytest.param(
            [
                v(0, 1500, {1: (10, 1000), 2: (5, 500)}),
                v(1, 500, {2: (5, 500)}),
            ],
            [],
            0,
            -1000,
            0,
            id="holding-deleted",
        ),
    ],
)
def test_compute_performance(valuations, splits, absolute, contributions, pct):
    result = compute_performance(valuations, splits)
    assert result.absolute_return == Decimal(absolute)
    assert result.net_contributions == Decimal(contributions)
    assert result.percentage_return == Decimal(pct)


def test_fx_only_move_counts_as_market_gain():
    result = compute_performance(
        [v(0, 1800, {1: (1, 1800)}), v(1, 2000, {1: (1, 2000)})], []
    )
    assert result.absolute_return == Decimal("200")
    assert result.net_contributions == Decimal("0")
    assert round(result.percentage_return, 4) == Decimal("11.1111")


def test_money_weighted_return_without_flows_is_simple_return():
    result = compute_performance(
        [v(0, 1000, {1: (10, 1000)}), v(10, 1100, {1: (10, 1100)})], []
    )
    assert result.money_weighted_return == Decimal("10")


def test_money_weighted_return_follows_money_when_twr_disagrees():
    # $100 halves, then $1,000 is added and the whole $1,050 gains 10%.
    result = compute_performance(
        [
            v(0, 100, {1: (1, 100)}),
            v(10, 50, {1: (1, 50)}),
            v(11, 1050, {1: (21, 1050)}),
            v(21, 1155, {1: (21, 1155)}),
        ],
        [],
    )
    assert result.absolute_return == Decimal("55")
    assert round(result.percentage_return, 4) == Decimal("-45.0000")
    # Capital at work: 100 + 1000 weighted by the 10.5 of 21 days it was in.
    assert round(result.money_weighted_return, 4) == Decimal("9.1667")


def test_money_weighted_return_is_zero_without_capital():
    result = compute_performance([v(0, 0, {}), v(1, 0, {})], [])
    assert result.money_weighted_return == 0


def test_max_drawdown_ignores_withdrawals_and_tracks_market_drop():
    # Day 0: 1000, Day 1: 1200 (+20%), Day 2: withdraw half at flat price -> 600 (0% return),
    # Day 3: market drops 25% -> 450, Day 4: market recovers to 540 (+20%).
    result = compute_performance(
        [
            v(0, 1000, {1: (10, 1000)}),
            v(1, 1200, {1: (10, 1200)}),
            v(2, 600, {1: (5, 600)}),
            v(3, 450, {1: (5, 450)}),
            v(4, 540, {1: (5, 540)}),
        ],
        [],
    )
    assert round(result.max_drawdown_pct, 2) == Decimal("-25.00")
    assert result.max_drawdown_peak_date == (T0 + timedelta(days=1)).date()
    assert result.max_drawdown_trough_date == (T0 + timedelta(days=3)).date()
    assert result.period_high == Decimal("1200")
    assert result.period_high_date == (T0 + timedelta(days=1)).date()
    assert result.period_low == Decimal("450")
    assert result.period_low_date == (T0 + timedelta(days=3)).date()
    assert result.positive_days == 2
    assert result.negative_days == 1
    assert result.flat_days == 1
    assert result.best_day is not None
    assert result.best_day.day == (T0 + timedelta(days=1)).date()
    assert result.worst_day is not None
    assert result.worst_day.day == (T0 + timedelta(days=3)).date()


def test_holding_attribution_sums_to_absolute_return():
    result = compute_performance(
        [
            v(0, 1500, {1: (10, 1000), 2: (5, 500)}),
            v(1, 1650, {1: (10, 1200), 2: (5, 450)}),
            v(2, 1600, {1: (10, 1250), 2: (5, 350)}),
        ],
        [],
    )
    assert result.holding_gains[1] == Decimal("250")
    assert result.holding_gains[2] == Decimal("-150")
    assert sum(result.holding_gains.values()) == result.absolute_return
    assert round(result.holding_returns_pct[1], 2) == Decimal("25.00")
    assert round(result.holding_returns_pct[2], 2) == Decimal("-30.00")


def test_annualized_return_and_volatility_thresholds():
    # Short window (< 90 days, < 5 steps): both should be None
    short = compute_performance(
        [v(0, 1000, {1: (10, 1000)}), v(10, 1100, {1: (10, 1100)})], []
    )
    assert short.annualized_return is None
    assert short.volatility_pct is None

    # Long window (>= 90 days, >= 5 steps): both computed
    vals = [
        v(0, 1000, {1: (10, 1000)}),
        v(30, 1050, {1: (10, 1050)}),
        v(60, 1020, {1: (10, 1020)}),
        v(90, 1100, {1: (10, 1100)}),
        v(120, 1080, {1: (10, 1080)}),
        v(180, 1210, {1: (10, 1210)}),
    ]
    long_res = compute_performance(vals, [])
    assert long_res.annualized_return is not None
    assert long_res.annualized_return > Decimal("40")
    assert long_res.volatility_pct is not None
    assert long_res.volatility_pct > Decimal("0")


def test_max_drawdown_peak_date_starts_once_capital_exists():
    # Day 0 has $0 value, Day 1 buys $1000, Day 2 drops 10% to $900.
    result = compute_performance(
        [
            v(0, 0, {}),
            v(1, 1000, {1: (10, 1000)}),
            v(2, 900, {1: (10, 900)}),
        ],
        [],
    )
    assert round(result.max_drawdown_pct, 2) == Decimal("-10.00")
    assert result.max_drawdown_peak_date == (T0 + timedelta(days=1)).date()
    assert result.max_drawdown_trough_date == (T0 + timedelta(days=2)).date()


def test_volatility_skips_dense_intraday_snapshots():
    # 6 snapshots spaced 1 hour apart (avg_step_days < 0.5) should not explode volatility.
    base = T0
    vals = [
        Valuation(
            day=base.date(),
            captured_at=base + timedelta(hours=i),
            value=Decimal(str(val)),
            invested=Decimal("1000"),
            positions={1: (Decimal("10"), Decimal(str(val)))},
        )
        for i, val in enumerate([1000, 1010, 995, 1005, 990, 1000])
    ]
    result = compute_performance(vals, [])
    assert result.volatility_pct is None
