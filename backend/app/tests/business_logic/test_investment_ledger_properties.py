"""Property-based tests encoding every ledger, opening, history, and sync bug class.

Uses deterministic seeded generators (zero extra test dependencies) to fuzz
hundreds of randomized inputs per invariant so regressions across FX rates,
precisions, full sales, splits, calendars, and empty/unpriced holdings are
caught immediately.
"""

from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from app.models.asset import Currency
from app.models.investment_transaction import InvestmentTransaction, TransactionType
from app.services.estimated_history import _classify_holding
from app.services.ledger_math import (
    MAX_PRICE,
    MAX_QUANTITY,
    MAX_TOTAL,
    QUANTITY_ZERO_TOLERANCE,
    LedgerEntry,
    LedgerError,
    _cost_tolerance,
    convert_amount,
    infer_missing_opening,
    opening_position,
    replay_position,
    same_position,
    server_fx_fields,
    solve_opening,
)
from app.services.ledger_openings import _apply_opening_fields, _validated_opening_price
from app.services.price_history import _is_settled, _previous_weekday
from app.services.snapshot_history import positions_at

T0 = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
QTY_DB_QUANT = Decimal("0.000000000001")  # Numeric(28, 12)
AMT_DB_QUANT = Decimal("0.00000001")  # Numeric(38, 8)
RATE_DB_QUANT = Decimal("0.000000000001")  # Numeric(20, 12)


def _rand_rate(rng: random.Random) -> Decimal:
    # Realistic non-terminating USD/MXN rates (including 17.13, 17.15, 20.13, etc.)
    return Decimal(str(rng.randint(1400, 2600))) / Decimal("100")


def _rand_currency(rng: random.Random) -> Currency:
    return rng.choice((Currency.USD, Currency.MXN))


def _quantize_db_tx(tx: InvestmentTransaction) -> InvestmentTransaction:
    """Simulate exact PostgreSQL column quantization on flush/read."""
    tx.quantity = tx.quantity.quantize(QTY_DB_QUANT)
    tx.price_per_unit = tx.price_per_unit.quantize(AMT_DB_QUANT)
    tx.total_amount = tx.total_amount.quantize(AMT_DB_QUANT)
    tx.fees = tx.fees.quantize(AMT_DB_QUANT)
    if tx.exchange_rate_to_usd is not None:
        tx.exchange_rate_to_usd = tx.exchange_rate_to_usd.quantize(RATE_DB_QUANT)
    if tx.exchange_rate_to_mxn is not None:
        tx.exchange_rate_to_mxn = tx.exchange_rate_to_mxn.quantize(RATE_DB_QUANT)
    return tx


def _make_tx(
    *,
    day: int,
    kind: TransactionType,
    quantity: Decimal,
    price: Decimal,
    fees: Decimal = Decimal("0"),
    currency: Currency = Currency.USD,
    rate: Decimal = Decimal("18"),
    tx_id: int | None = None,
    is_opening: bool = False,
) -> InvestmentTransaction:
    gross = quantity * price
    total = gross - fees if kind == TransactionType.SELL else gross
    tx = InvestmentTransaction(
        id=tx_id,
        transaction_type=kind,
        quantity=quantity,
        price_per_unit=price,
        fees=fees,
        total_amount=total,
        executed_at=T0 + timedelta(days=day),
        is_opening=is_opening,
        **server_fx_fields(currency, rate),
    )
    return _quantize_db_tx(tx)


def _generate_valid_ledger(
    rng: random.Random,
    *,
    asset_currency: Currency,
    min_steps: int = 1,
    max_steps: int = 8,
    include_full_sale: bool = False,
) -> list[InvestmentTransaction]:
    """Generate a random, strictly valid dated transaction history."""
    txs: list[InvestmentTransaction] = []
    held = Decimal("0")
    day = 1
    tx_id = 1
    steps = rng.randint(min_steps, max_steps)

    for step in range(steps):
        rate = _rand_rate(rng)
        if held <= QUANTITY_ZERO_TOLERANCE:
            qty = Decimal(rng.randint(1, 5000)) / Decimal("100")
            price = Decimal(rng.randint(100, 50000)) / Decimal("100")
            fees = Decimal(rng.randint(0, 500)) / Decimal("100")
            txs.append(
                _make_tx(
                    day=day,
                    kind=TransactionType.BUY,
                    quantity=qty,
                    price=price,
                    fees=fees,
                    currency=asset_currency,
                    rate=rate,
                    tx_id=tx_id,
                )
            )
            held += qty
        elif include_full_sale and step == steps // 2:
            # Force a full sale at a distinct price (either profit or loss).
            price = Decimal(rng.randint(50, 80000)) / Decimal("100")
            txs.append(
                _make_tx(
                    day=day,
                    kind=TransactionType.SELL,
                    quantity=held,
                    price=price,
                    currency=asset_currency,
                    rate=rate,
                    tx_id=tx_id,
                )
            )
            held = Decimal("0")
        else:
            action = rng.choice(("buy", "partial_sell", "split", "dividend"))
            if action == "buy":
                qty = Decimal(rng.randint(1, 2000)) / Decimal("100")
                price = Decimal(rng.randint(100, 50000)) / Decimal("100")
                txs.append(
                    _make_tx(
                        day=day,
                        kind=TransactionType.BUY,
                        quantity=qty,
                        price=price,
                        currency=asset_currency,
                        rate=rate,
                        tx_id=tx_id,
                    )
                )
                held += qty
            elif action == "partial_sell" and held > Decimal("0.05"):
                frac = Decimal(rng.randint(10, 80)) / Decimal("100")
                qty = (held * frac).quantize(Decimal("0.000001"))
                if qty <= 0 or qty >= held:
                    continue
                price = Decimal(rng.randint(100, 50000)) / Decimal("100")
                txs.append(
                    _make_tx(
                        day=day,
                        kind=TransactionType.SELL,
                        quantity=qty,
                        price=price,
                        currency=asset_currency,
                        rate=rate,
                        tx_id=tx_id,
                    )
                )
                held -= qty
            elif action == "split":
                ratio = Decimal(rng.choice((2, 3, 4, 5, 10)))
                txs.append(
                    _make_tx(
                        day=day,
                        kind=TransactionType.SPLIT,
                        quantity=ratio,
                        price=Decimal("0"),
                        currency=asset_currency,
                        rate=rate,
                        tx_id=tx_id,
                    )
                )
                held *= ratio
            else:
                txs.append(
                    _make_tx(
                        day=day,
                        kind=TransactionType.DIVIDEND,
                        quantity=Decimal("1"),
                        price=Decimal(rng.randint(10, 500)) / Decimal("100"),
                        currency=asset_currency,
                        rate=rate,
                        tx_id=tx_id,
                    )
                )
        day += rng.randint(1, 10)
        tx_id += 1

    # Ensure positive ending position when caller wants an active holding.
    if held <= QUANTITY_ZERO_TOLERANCE:
        qty = Decimal(rng.randint(100, 2000)) / Decimal("100")
        price = Decimal(rng.randint(100, 50000)) / Decimal("100")
        txs.append(
            _make_tx(
                day=day,
                kind=TransactionType.BUY,
                quantity=qty,
                price=price,
                currency=asset_currency,
                rate=_rand_rate(rng),
                tx_id=tx_id,
            )
        )
    return txs


# ---------------------------------------------------------------------------
# Property 1: Cross-currency opening precision & DB Numeric(20, 12) roundtrip
# ---------------------------------------------------------------------------


def test_property_db_quantized_opening_always_replays_in_sync():
    """For ANY (asset_currency, cost_currency, quantity, avg_cost, fx_rate) from
    micro-fractional 0.000001 up to $10M+ positions, a persisted opening row
    quantized to PostgreSQL Numeric(28,12)/(38,8)/(20,12) must always satisfy
    infer_missing_opening == (True, None)."""
    rng = random.Random(20261207_01)
    for case in range(400):
        asset_ccy = _rand_currency(rng)
        cost_ccy = _rand_currency(rng)
        rate = _rand_rate(rng)

        # Cover micro-fractional, typical, and whale ($100k-$10M) magnitudes.
        bucket = case % 4
        if bucket == 0:
            qty = Decimal(rng.randint(1, 50)) * Decimal("0.000001")
            avg_cost = Decimal(rng.randint(100, 10000000)) / Decimal("100")
        elif bucket == 1:
            qty = Decimal(rng.randint(1, 5000)) / Decimal("100")
            avg_cost = Decimal(rng.randint(100, 500000)) / Decimal("100")
        elif bucket == 2:
            # Whale MXN-asset / USD-cost & USD-asset / MXN-cost positions ($100k-$10M)
            qty = Decimal(rng.randint(500, 50000))
            avg_cost = Decimal(rng.randint(10000, 50000)) / Decimal("100")
        else:
            # Tiny post-split opening quantity (1e-7..1e-5)
            qty = Decimal(rng.randint(1, 99)) * Decimal("1e-7")
            avg_cost = Decimal(rng.randint(100, 100000)) / Decimal("100")

        total_invested = (qty * avg_cost).quantize(AMT_DB_QUANT)
        total_amount = convert_amount(
            total_invested,
            from_currency=cost_ccy,
            to_currency=asset_ccy,
            usd_mxn_rate=rate,
        )
        row = InvestmentTransaction(
            id=1,
            transaction_type=TransactionType.TRANSFER_IN,
            executed_at=T0,
            is_opening=True,
        )
        _apply_opening_fields(
            row,
            quantity=qty,
            total_amount=total_amount,
            asset_currency=asset_ccy,
            rate=rate,
        )
        _quantize_db_tx(row)

        backed, missing = infer_missing_opening(
            [row],
            stored=(qty.quantize(QTY_DB_QUANT), total_invested),
            cost_currency=cost_ccy,
            fallback_rate=rate,
        )
        assert backed is True and missing is None, (
            f"case={case} asset={asset_ccy} cost={cost_ccy} rate={rate} "
            f"qty={qty} invested={total_invested} row_total={row.total_amount}"
        )


# ---------------------------------------------------------------------------
# Property 2: solve_opening soundness, full-sale rejection & exact-match pass
# ---------------------------------------------------------------------------


def test_property_solve_opening_is_always_sound_when_it_succeeds():
    """Whenever solve_opening succeeds on any random ledger + target, replaying
    [opening] + others MUST reproduce target within same_position."""
    rng = random.Random(20261207_02)
    holding = SimpleNamespace(created_at=T0)
    for case in range(250):
        asset_ccy = _rand_currency(rng)
        cost_ccy = _rand_currency(rng)
        rate = _rand_rate(rng)
        others = _generate_valid_ledger(
            rng,
            asset_currency=asset_ccy,
            include_full_sale=(case % 3 == 0),
        )
        base_qty, base_cost = replay_position(
            others, cost_currency=cost_ccy, fallback_rate=rate
        )
        extra_qty = Decimal(rng.randint(0, 5000)) / Decimal("100")
        extra_cost = Decimal(rng.randint(0, 500000)) / Decimal("100")
        target = (base_qty + extra_qty, base_cost + extra_cost)

        try:
            opening = solve_opening(
                holding,
                others,
                target_position=target,
                cost_currency=cost_ccy,
                rate=rate,
            )
        except LedgerError as exc:
            assert exc.status_code == 409
            continue

        entries = list(others)
        if opening[0] > QUANTITY_ZERO_TOLERANCE:
            entries.append(
                LedgerEntry.opening(
                    opening[0],
                    opening[1],
                    currency=cost_ccy,
                    executed_at=T0 - timedelta(days=1),
                )
            )
        replayed = replay_position(entries, cost_currency=cost_ccy, fallback_rate=rate)
        assert same_position(replayed, target), (
            f"case={case} opening={opening} target={target} replayed={replayed}"
        )


def test_property_full_sale_blocks_arbitrary_post_sale_cost_mismatch_but_allows_exact():
    """After ANY profitable or loss-making full sale (BUY -> SELL all -> BUY),
    solve_opening must:
    (a) succeed with (0, 0) when target matches the dated ledger (even after currency flip),
    (b) refuse with 409 for ANY positive or negative post-sale cost perturbation."""
    rng = random.Random(20261207_03)
    holding = SimpleNamespace(created_at=T0)
    for case in range(200):
        asset_ccy = _rand_currency(rng)
        target_ccy = _rand_currency(rng)
        rate = _rand_rate(rng)

        q1 = Decimal(rng.randint(1, 500))
        p1 = Decimal(rng.randint(50, 500))
        # Ensure sell price differs from buy price (both profits and losses).
        p_sell = p1 + Decimal(rng.choice((-40, -10, 15, 75, 200)))
        if p_sell <= 0:
            p_sell = p1 + Decimal("25")
        q2 = Decimal(rng.randint(1, 500))
        p2 = Decimal(rng.randint(50, 500))

        others = [
            _make_tx(
                day=1,
                kind=TransactionType.BUY,
                quantity=q1,
                price=p1,
                currency=asset_ccy,
                rate=_rand_rate(rng),
                tx_id=1,
            ),
            _make_tx(
                day=2,
                kind=TransactionType.SELL,
                quantity=q1,
                price=p_sell,
                currency=asset_ccy,
                rate=_rand_rate(rng),
                tx_id=2,
            ),
            _make_tx(
                day=3,
                kind=TransactionType.BUY,
                quantity=q2,
                price=p2,
                currency=asset_ccy,
                rate=_rand_rate(rng),
                tx_id=3,
            ),
        ]
        exact_target = replay_position(
            others, cost_currency=target_ccy, fallback_rate=rate
        )
        # (a) Exact match must return (0, 0), never false 409.
        solved = solve_opening(
            holding,
            others,
            target_position=exact_target,
            cost_currency=target_ccy,
            rate=rate,
        )
        assert solved == (Decimal("0"), Decimal("0")), f"case={case} solved={solved}"

        # (b) Any non-trivial positive or negative cost mismatch must be refused with 409.
        sign = Decimal("1") if case % 2 == 0 else Decimal("-1")
        delta = sign * Decimal(rng.randint(1, 50000)) / Decimal("100")
        bad_cost = max(Decimal("0"), exact_target[1] + delta)
        if abs(bad_cost - exact_target[1]) <= _cost_tolerance(
            bad_cost, exact_target[1]
        ):
            bad_cost = exact_target[1] + Decimal("1")
        assert (
            opening_position(
                others,
                current=(exact_target[0], bad_cost),
                cost_currency=target_ccy,
                fallback_rate=rate,
            )
            is None
        )
        with pytest.raises(LedgerError) as exc:
            solve_opening(
                holding,
                others,
                target_position=(exact_target[0], bad_cost),
                cost_currency=target_ccy,
                rate=rate,
            )
        assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# Property 3: cost_currency-only re-denomination preserves historical buy FX
# ---------------------------------------------------------------------------


def test_property_currency_redenomination_preserves_dated_fx_and_zeroes_fees():
    """Re-denominating an opening (even with non-zero fees) across arbitrary FX
    moves never double-counts fees, never fails, and leaves dated buys replaying
    at their stored historical FX rates."""
    rng = random.Random(20261207_04)
    for case in range(200):
        asset_ccy = _rand_currency(rng)
        from_ccy = _rand_currency(rng)
        to_ccy = Currency.MXN if from_ccy == Currency.USD else Currency.USD
        open_rate = _rand_rate(rng)
        buy_rate = _rand_rate(rng)
        edit_rate = _rand_rate(rng)

        open_qty = Decimal(rng.randint(1, 500))
        open_price = Decimal(rng.randint(10, 500))
        open_fees = Decimal(rng.randint(0, 1000)) / Decimal("100")
        opening = _make_tx(
            day=0,
            kind=TransactionType.TRANSFER_IN,
            quantity=open_qty,
            price=open_price,
            fees=open_fees,
            currency=asset_ccy,
            rate=open_rate,
            tx_id=1,
            is_opening=True,
        )
        buy_qty = Decimal(rng.randint(1, 500))
        buy_price = Decimal(rng.randint(10, 500))
        buy = _make_tx(
            day=5,
            kind=TransactionType.BUY,
            quantity=buy_qty,
            price=buy_price,
            currency=asset_ccy,
            rate=buy_rate,
            tx_id=2,
        )

        # Expected opening cost in `from_ccy`, then converted at `edit_rate`.
        _, old_open_cost = replay_position(
            [opening], cost_currency=from_ccy, fallback_rate=open_rate
        )
        expected_open_new = convert_amount(
            old_open_cost,
            from_currency=from_ccy,
            to_currency=to_ccy,
            usd_mxn_rate=edit_rate,
        )
        _, expected_buy_new = replay_position(
            [buy], cost_currency=to_ccy, fallback_rate=edit_rate
        )

        # Apply the exact same transformation as redenominate_openings.
        total_in_asset = convert_amount(
            old_open_cost,
            from_currency=from_ccy,
            to_currency=asset_ccy,
            usd_mxn_rate=edit_rate,
        )
        _apply_opening_fields(
            opening,
            quantity=opening.quantity,
            total_amount=total_in_asset,
            asset_currency=asset_ccy,
            rate=edit_rate,
            now=T0 + timedelta(days=10),
        )
        _quantize_db_tx(opening)
        assert opening.fees == Decimal("0")

        new_qty, new_cost = replay_position(
            [opening, buy], cost_currency=to_ccy, fallback_rate=edit_rate
        )
        assert same_position(
            (new_qty, new_cost),
            (open_qty + buy_qty, expected_open_new + expected_buy_new),
        ), f"case={case} got={(new_qty, new_cost)}"


# ---------------------------------------------------------------------------
# Property 4: 6-decimal fractional quantities are never swallowed as zero/no-op
# ---------------------------------------------------------------------------


def test_property_six_decimal_fractional_quantities_never_collide_with_tolerance():
    """Every 6-decimal quantity >= 0.000001 and every ±0.000001 delta must be
    distinguishable by same_position, opening_position, and solve_opening."""
    rng = random.Random(20261207_05)
    holding = SimpleNamespace(created_at=T0)
    for case in range(200):
        qty = Decimal(rng.randint(1, 50)) * Decimal("0.000001")
        price = Decimal(rng.randint(1, 10000000)) / Decimal("100")
        new_price = price + Decimal("0.50")

        # ±0.000001 quantity delta is never treated as same_position.
        assert not same_position(
            (qty, qty * price), (qty + Decimal("0.000001"), qty * price)
        )

        # Editing cost on a 0.000001-unit holding always yields a positive opening.
        solved = solve_opening(
            holding,
            [],
            target_position=(qty, qty * new_price),
            cost_currency=Currency.USD,
            rate=Decimal("18"),
        )
        assert solved[0] == qty
        assert abs(solved[1] - qty * new_price) <= _cost_tolerance(solved[1])

        # Partial sell leaving `qty` (down to 0.000001) is never treated as a full sale.
        sold = Decimal(rng.randint(1, 500000)) * Decimal("0.000001")
        sell_tx = _make_tx(
            day=1,
            kind=TransactionType.SELL,
            quantity=sold,
            price=price * Decimal("2"),
            tx_id=1,
        )
        inferred = opening_position(
            [sell_tx],
            current=(qty, qty * price),
            cost_currency=Currency.USD,
            fallback_rate=Decimal("18"),
        )
        assert inferred is not None
        assert same_position(inferred, (qty + sold, (qty + sold) * price)), (
            f"case={case}"
        )


# ---------------------------------------------------------------------------
# Property 5: _validated_opening_price never leaks DivisionByZero / InvalidOperation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("qty", "total"),
    [
        (Decimal("0"), Decimal("100")),
        (Decimal("0"), Decimal("0")),
        (Decimal("-1"), Decimal("100")),
        (Decimal("NaN"), Decimal("100")),
        (Decimal("Infinity"), Decimal("100")),
        (Decimal("-Infinity"), Decimal("100")),
        (Decimal("1"), Decimal("-0.01")),
        (Decimal("1"), Decimal("NaN")),
        (Decimal("1"), Decimal("Infinity")),
        (MAX_QUANTITY + Decimal("1"), Decimal("10")),
        (Decimal("1"), MAX_TOTAL + Decimal("1")),
        (Decimal("1e-9"), MAX_PRICE),  # ratio exceeds MAX_PRICE
    ],
)
def test_property_validated_opening_price_rejects_all_bad_bounds_with_422(qty, total):
    with pytest.raises(LedgerError) as exc:
        _validated_opening_price(qty, total)
    assert exc.value.status_code == 422


# ---------------------------------------------------------------------------
# Property 6: estimated_history._classify_holding empty & cutoff invariants
# ---------------------------------------------------------------------------


def test_property_classify_holding_invariants():
    """(a) Empty 0-qty / 0-tx holdings never become candidates or excluded.
    (b) Unpriced dated-only holdings bought on/after `before` are never excluded.
    (c) Unpriced active holdings held strictly before `before` are always excluded."""
    rng = random.Random(20261207_06)
    tz = ZoneInfo("America/Mexico_City")
    before = date(2026, 12, 7)
    cutoff = datetime.combine(before, time(18, 0), tz)

    for _ in range(200):
        created_offset = rng.randint(-365, 5)
        empty_holding = SimpleNamespace(
            quantity=Decimal("0"),
            created_at=cutoff + timedelta(days=created_offset),
        )
        first_close = (
            before - timedelta(days=rng.randint(1, 500)) if rng.random() < 0.7 else None
        )
        cand, excluded = _classify_holding(
            empty_holding,
            [],
            first_close=first_close,
            before=before,
            cutoff=cutoff,
            tz=tz,
        )
        assert cand is None and excluded is False

        # Unpriced dated-only holding bought on `before` before `cutoff`: NOT excluded.
        active_holding = SimpleNamespace(
            quantity=Decimal(rng.randint(1, 100)),
            created_at=cutoff - timedelta(hours=2),
        )
        today_tx = SimpleNamespace(
            executed_at=datetime.combine(
                before, time(rng.randint(0, 17), rng.randint(0, 59)), tz
            ),
            is_opening=False,
        )
        cand, excluded = _classify_holding(
            active_holding,
            [today_tx],
            first_close=None,
            before=before,
            cutoff=cutoff,
            tz=tz,
        )
        assert cand is None and excluded is False

        # Unpriced active holding bought strictly before `before`: ALWAYS excluded.
        earlier_tx = SimpleNamespace(
            executed_at=datetime.combine(
                before - timedelta(days=rng.randint(1, 30)), time(12, 0), tz
            ),
            is_opening=rng.choice((True, False)),
        )
        cand, excluded = _classify_holding(
            active_holding,
            [earlier_tx],
            first_close=None,
            before=before,
            cutoff=cutoff,
            tz=tz,
        )
        assert cand is None and excluded is True


# ---------------------------------------------------------------------------
# Property 7: price_history calendar & settlement invariants across 4 years
# ---------------------------------------------------------------------------


def test_property_previous_weekday_and_settlement_across_full_leap_cycle():
    """For every day over a 4-year cycle (1,461 days), _previous_weekday returns
    the exact most recent Mon-Fri strictly before `today`, and _is_settled is
    False whenever stored/fetched days stop before that weekday."""
    start = date(2024, 1, 1)
    for offset in range(1461):
        today = start + timedelta(days=offset)
        prev = _previous_weekday(today)
        assert prev < today
        assert prev.weekday() < 5
        # No weekday strictly between prev and today.
        probe = prev + timedelta(days=1)
        while probe < today:
            assert probe.weekday() >= 5, f"missed weekday {probe} for today={today}"
            probe += timedelta(days=1)

        # Settlement property: older data is NEVER settled; data on `prev` IS settled.
        older = prev - timedelta(days=1)
        assert _is_settled(None, [], today) is False
        assert _is_settled(older, [(older, Decimal("10"))], today) is False
        assert _is_settled(older, [(prev, Decimal("10"))], today) is True
        assert _is_settled(prev, [], today) is True


# ---------------------------------------------------------------------------
# Property 8: positions_at matches point-in-time replay & full split product
# ---------------------------------------------------------------------------


def test_property_positions_at_matches_replay_and_tracks_future_splits():
    """positions_at(entries, moments) must match replay_position at every moment
    and compute final_split_factor as the exact product of all splits in entries."""
    rng = random.Random(20261207_08)
    for case in range(150):
        asset_ccy = _rand_currency(rng)
        cost_ccy = _rand_currency(rng)
        rate = _rand_rate(rng)
        entries = _generate_valid_ledger(
            rng, asset_currency=asset_ccy, min_steps=2, max_steps=10
        )
        max_day = max((e.executed_at - T0).days for e in entries)
        # Pick ascending moments, including before first tx and before last split.
        sample_days = sorted(
            {0, max(1, max_day // 2), max(1, max_day - 1), max_day + 2}
        )
        moments = [T0 + timedelta(days=d) for d in sample_days]

        result = positions_at(
            entries, moments, cost_currency=cost_ccy, fallback_rate=rate
        )
        expected_final_split = Decimal("1")
        for entry in entries:
            if entry.transaction_type == TransactionType.SPLIT:
                expected_final_split *= entry.quantity
        assert result.final_split_factor == expected_final_split, f"case={case}"

        for moment, pos in zip(moments, result.positions, strict=True):
            prefix = [e for e in entries if e.executed_at <= moment]
            expected_qty, expected_cost = replay_position(
                prefix, cost_currency=cost_ccy, fallback_rate=rate
            )
            assert same_position(
                (pos.quantity, pos.cost), (expected_qty, expected_cost)
            )
