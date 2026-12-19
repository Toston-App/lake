"""Database persistence helpers for synthetic opening position rows."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.models.asset import Currency
from app.models.investment_transaction import InvestmentTransaction, TransactionType
from app.services.ledger_math import (
    MAX_PRICE,
    MAX_QUANTITY,
    MAX_TOTAL,
    OPENING_NOTE,
    QUANTITY_ZERO_TOLERANCE,
    HoldingBefore,
    LedgerError,
    apply_fx_fields,
    convert_amount,
    infer_missing_opening,
    opening_date,
    transaction_rate,
)

Stage = Callable[[str], contextlib.AbstractContextManager[Any]]


def _no_stage(_name: str) -> contextlib.AbstractContextManager[Any]:
    return contextlib.nullcontext()


async def _asset_currency(db: AsyncSession, holding: models.Holding) -> Currency:
    asset = holding.__dict__.get("asset")
    if asset is not None:
        return asset.currency
    loaded = await crud.asset.get(db, id=holding.asset_id)
    return loaded.currency


def _validated_opening_price(quantity: Decimal, total_amount: Decimal) -> Decimal:
    """Validate opening bounds before dividing so invalid inputs always raise LedgerError(422)."""
    if (
        not quantity.is_finite()
        or not total_amount.is_finite()
        or quantity <= 0
        or quantity > MAX_QUANTITY
        or total_amount < 0
        or total_amount > MAX_TOTAL
    ):
        raise LedgerError(
            422,
            "Opening position values are out of range",
            "unsafe_holding_value",
            stage="validation",
        )
    price_per_unit = total_amount / quantity
    if (
        not price_per_unit.is_finite()
        or price_per_unit < 0
        or price_per_unit > MAX_PRICE
    ):
        raise LedgerError(
            422,
            "Opening position values are out of range",
            "unsafe_holding_value",
            stage="validation",
        )
    return price_per_unit


def _apply_opening_fields(
    row: InvestmentTransaction,
    *,
    quantity: Decimal,
    total_amount: Decimal,
    asset_currency: Currency,
    rate: Decimal,
    now: datetime | None = None,
) -> None:
    """Write full-precision opening fields onto an ORM row, zeroing fees."""
    row.quantity = quantity
    row.price_per_unit = _validated_opening_price(quantity, total_amount)
    row.total_amount = total_amount
    row.fees = Decimal("0")
    apply_fx_fields(row, asset_currency, rate)
    if now is not None:
        row.updated_at = now


async def record_opening(
    db: AsyncSession,
    holding: models.Holding,
    opening: tuple[Decimal, Decimal],
    *,
    executed_at: datetime,
    rate: Decimal,
    asset_currency: Currency | None = None,
) -> InvestmentTransaction:
    """Persist a synthetic opening TRANSFER_IN directly at full DB precision.

    Bypasses the 6-decimal client schema ``InvestmentTransactionCreate`` so
    cross-currency conversions and fractional post-split quantities never
    accumulate rounding drift against ``holding.total_invested``.
    """
    currency = (
        asset_currency
        if asset_currency is not None
        else await _asset_currency(db, holding)
    )
    quantity, cost = opening
    total_amount = convert_amount(
        cost,
        from_currency=holding.cost_currency,
        to_currency=currency,
        usd_mxn_rate=rate,
    )
    row = InvestmentTransaction(
        holding_id=holding.id,
        account_id=holding.account_id,
        owner_id=holding.owner_id,
        transaction_type=TransactionType.TRANSFER_IN,
        affects_cash_balance=False,
        is_opening=True,
        executed_at=executed_at,
        notes=OPENING_NOTE,
        idempotency_key=f"opening:{holding.id}:{uuid.uuid4().hex}",
        request_fingerprint=OPENING_NOTE,
    )
    _apply_opening_fields(
        row,
        quantity=quantity,
        total_amount=total_amount,
        asset_currency=currency,
        rate=rate,
    )
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return row


async def ensure_ledger_backed(
    db: AsyncSession,
    holding: models.Holding,
    transactions: list[InvestmentTransaction],
    *,
    rate: Decimal,
) -> list[InvestmentTransaction]:
    """Make the holding's position follow from its transactions.

    Holdings created before positions were ledger-backed, or edited by hand,
    hold units no transaction explains. Record those as an opening transfer in,
    dated before the first transaction, so a replay reproduces the holding.
    Returns the transactions including any opening that was added.
    """
    backed, opening = infer_missing_opening(
        transactions,
        stored=(holding.quantity, holding.total_invested),
        cost_currency=holding.cost_currency,
        fallback_rate=rate,
    )
    if backed:
        return transactions
    if opening is None:
        raise LedgerError(
            409,
            "This holding's position doesn't match its transactions, so it "
            "can't be changed safely.",
            "holding_out_of_sync",
        )
    opening_tx = await record_opening(
        db,
        holding,
        opening,
        executed_at=opening_date(holding, transactions),
        rate=rate,
    )
    return [*transactions, opening_tx]


async def load_backed_ledger(
    db: AsyncSession,
    holding: models.Holding,
    *,
    rate: Decimal,
    stage: Stage = _no_stage,
) -> tuple[list[InvestmentTransaction], HoldingBefore]:
    """Reload a locked holding's transactions with ``populate_existing=True``,
    ensure the ledger is backed, and capture its pre-mutation ``HoldingBefore``."""
    with stage("ledger_replay"):
        transactions = await ensure_ledger_backed(
            db,
            holding,
            await crud.investment_transaction.get_all_by_holding(
                db,
                holding_id=holding.id,
                owner_id=holding.owner_id,
                populate_existing=True,
            ),
            rate=rate,
        )
    return transactions, HoldingBefore.capture(holding, transactions)


async def redenominate_openings(
    db: AsyncSession,
    holding: models.Holding,
    openings: list[InvestmentTransaction],
    *,
    from_currency: Currency,
    rate: Decimal,
) -> None:
    """Re-denominate opening rows from ``from_currency`` to ``holding.cost_currency``
    at today's ``rate`` while leaving dated transactions at their historical rates."""
    if not openings:
        return
    asset_currency = await _asset_currency(db, holding)
    now = datetime.now(timezone.utc)
    for opening in openings:
        old_cost = convert_amount(
            opening.total_amount + opening.fees,
            from_currency=opening.currency,
            to_currency=from_currency,
            usd_mxn_rate=transaction_rate(opening) or rate,
        )
        # Converting from_currency -> holding.cost_currency -> asset_currency at
        # the same `rate` simplifies directly to from_currency -> asset_currency.
        total_amount = convert_amount(
            old_cost,
            from_currency=from_currency,
            to_currency=asset_currency,
            usd_mxn_rate=rate,
        )
        _apply_opening_fields(
            opening,
            quantity=opening.quantity,
            total_amount=total_amount,
            asset_currency=asset_currency,
            rate=rate,
            now=now,
        )
        db.add(opening)
    await db.flush()
    for opening in openings:
        await db.refresh(opening)


async def rewrite_opening_rows(
    db: AsyncSession,
    holding: models.Holding,
    openings: list[InvestmentTransaction],
    others: list[InvestmentTransaction],
    opening: tuple[Decimal, Decimal],
    *,
    rate: Decimal,
) -> list[InvestmentTransaction]:
    """Update, insert, or delete synthetic opening rows to match ``opening``."""
    after = list(others)
    if opening[0] <= QUANTITY_ZERO_TOLERANCE:
        for old in openings:
            await db.delete(old)
        return after

    asset_currency = await _asset_currency(db, holding)
    if openings:
        kept, *extra = openings
        for old in extra:
            await db.delete(old)
        # The opening is computed as held before every other transaction;
        # a holding opened before its backfilled history must move there,
        # or the replay lands on a different cost.
        if others:
            first = min(t.executed_at for t in others)
            kept.executed_at = min(kept.executed_at, first - timedelta(seconds=1))
        total_amount = convert_amount(
            opening[1],
            from_currency=holding.cost_currency,
            to_currency=asset_currency,
            usd_mxn_rate=rate,
        )
        _apply_opening_fields(
            kept,
            quantity=opening[0],
            total_amount=total_amount,
            asset_currency=asset_currency,
            rate=rate,
            now=datetime.now(timezone.utc),
        )
        db.add(kept)
        await db.flush()
        await db.refresh(kept)
        after.append(kept)
        return after

    after.append(
        await record_opening(
            db,
            holding,
            opening,
            executed_at=opening_date(holding, others),
            rate=rate,
            asset_currency=asset_currency,
        )
    )
    return after
