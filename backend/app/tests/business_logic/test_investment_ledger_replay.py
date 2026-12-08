"""Replaying a holding's ledger and finding the opening position it implies."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.models.asset import Currency
from app.models.investment_transaction import InvestmentTransaction, TransactionType
from app.services.ledger_math import (
    LedgerError,
    opening_position,
    replay_position,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
RATE = Decimal("18")


def tx(day, kind, quantity, price="100", fees="0", tx_id=None):
    quantity, price, fees = Decimal(quantity), Decimal(price), Decimal(fees)
    gross = quantity * price
    return InvestmentTransaction(
        id=tx_id,
        transaction_type=kind,
        quantity=quantity,
        price_per_unit=price,
        fees=fees,
        total_amount=gross - fees if kind == TransactionType.SELL else gross,
        currency=Currency.USD,
        exchange_rate_to_usd=Decimal("1"),
        exchange_rate_to_mxn=RATE,
        executed_at=T0 + timedelta(days=day),
    )


BUY, SELL, SPLIT = TransactionType.BUY, TransactionType.SELL, TransactionType.SPLIT


def replay(transactions):
    return replay_position(transactions, cost_currency=Currency.USD, fallback_rate=RATE)


def opening(transactions, current):
    return opening_position(
        transactions,
        current=tuple(Decimal(v) for v in current),
        cost_currency=Currency.USD,
        fallback_rate=RATE,
    )


def test_replay_orders_by_date_not_by_entry():
    # Entered sell first, but it happened after the buy.
    ledger = [tx(2, SELL, "4", tx_id=1), tx(1, BUY, "10", fees="10", tx_id=2)]
    quantity, invested = replay(ledger)
    assert quantity == Decimal("6")
    assert invested == Decimal("606")


def test_replay_refuses_selling_more_than_held_at_that_date():
    with pytest.raises(LedgerError) as exc:
        replay([tx(1, SELL, "1"), tx(2, BUY, "5")])
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "ledger,current,expected",
    [
        pytest.param([], ("10", "1000"), ("10", "1000"), id="no-transactions"),
        pytest.param([tx(1, BUY, "2")], ("12", "1200"), ("10", "1000"), id="after-buy"),
        pytest.param(
            [tx(1, SELL, "5")], ("5", "500"), ("10", "1000"), id="after-partial-sell"
        ),
        pytest.param([tx(1, SPLIT, "2")], ("20", "1000"), ("10", "1000"), id="split"),
        pytest.param(
            [tx(1, SELL, "10"), tx(2, BUY, "3")],
            ("3", "300"),
            ("10", "1000"),
            id="full-sell-then-buy",
        ),
    ],
)
def test_opening_replays_to_the_stored_position(ledger, current, expected):
    found = opening(ledger, current)
    assert found == tuple(Decimal(v) for v in expected)

    seeded = [tx(0, TransactionType.TRANSFER_IN, found[0], found[1] / found[0])]
    quantity, invested = replay(seeded + ledger)
    assert quantity == pytest.approx(Decimal(current[0]))
    assert invested == pytest.approx(Decimal(current[1]))


def test_no_opening_when_transactions_exceed_the_stored_position():
    assert opening([tx(1, BUY, "5")], ("1", "100")) is None


def test_no_opening_when_residual_cost_cannot_cross_a_full_sale():
    # Residual +250 after BUY 5 @ 100 cannot pass backwards across SELL 10 @ 120.
    assert (
        opening(
            [tx(1, SELL, "10", price="120"), tx(2, BUY, "5", price="100")],
            ("5", "750"),
        )
        is None
    )
    # Pure BUY/SELL/BUY with mismatched post-sale cost must also return None.
    assert (
        opening(
            [
                tx(1, BUY, "10", price="100"),
                tx(2, SELL, "10", price="100"),
                tx(3, BUY, "5", price="100"),
            ],
            ("5", "4995"),
        )
        is None
    )


def test_opening_preserves_six_decimal_fractional_positions_after_partial_sell():
    # A partial sell leaving 0.000001 units (minimum 6-decimal API step) is NOT a full sale.
    found = opening(
        [tx(1, SELL, "0.999999", price="100000")],
        ("0.000001", "0.10"),
    )
    assert found is not None
    assert found[0] == Decimal("1")
    assert found[1] == Decimal("100000")
