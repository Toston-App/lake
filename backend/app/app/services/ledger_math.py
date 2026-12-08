"""Pure, database-free ledger math shared across investment services.

Holds the frozen ledger value objects, position replay, reverse opening-position
inference, currency conversion, and total-amount rules so ``investment_ledger``,
``ledger_openings``, ``ledger_cash``, ``snapshot_history``, ``estimated_history``,
and CRUD modules can share them without circular imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, TypedDict

from app.models.asset import Currency
from app.models.investment_transaction import InvestmentTransaction, TransactionType
from app.services.errors import ServiceError

if TYPE_CHECKING:
    from app.models.holding import Holding
    from app.schemas.investment_transaction import InvestmentTransactionCreate

# Positions are compared at this precision: replay and stored values can
# differ in the last digits of proportional sells.
POSITION_TOLERANCE = Decimal("0.000001")
# Relative cost tolerance accommodates PostgreSQL Numeric(20, 12) inverse FX
# rounding (~1e-11 relative error on MXN->USD rates) across any portfolio size.
_COST_REL_TOLERANCE = Decimal("1e-10")
# Tighter epsilon for zero-quantity and quantity-change checks: strictly below
# the 6-decimal API step (1e-6) and above Numeric(28, 12) rounding drift.
QUANTITY_ZERO_TOLERANCE = Decimal("1e-9")
_RATE_QUANT = Decimal("0.000000000001")  # matches Numeric(20, 12)
MAX_QUANTITY = Decimal("1e15")
MAX_PRICE = Decimal("1e15")
MAX_TOTAL = Decimal("1e30")
OPENING_NOTE = "Opening position"


def _cost_tolerance(*amounts: Decimal) -> Decimal:
    scale = max((abs(a) for a in amounts), default=Decimal("0"))
    return max(POSITION_TOLERANCE, scale * _COST_REL_TOLERANCE)


class ServerFxFields(TypedDict):
    currency: Currency
    exchange_rate_to_usd: Decimal
    exchange_rate_to_mxn: Decimal


class LedgerError(ServiceError):
    """A ledger rule refused the transaction or holding edit."""

    def __init__(
        self, status_code: int, message: str, reason: str, stage: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason
        # The telemetry stage to blame, when it isn't the current one.
        self.stage = stage


def convert_amount(
    amount: Decimal,
    *,
    from_currency: Currency,
    to_currency: Currency,
    usd_mxn_rate: Decimal,
) -> Decimal:
    if from_currency == to_currency:
        return amount
    if from_currency == Currency.USD:
        return amount * usd_mxn_rate
    return amount / usd_mxn_rate


def compute_total_amount(
    transaction_type: TransactionType,
    quantity: Decimal,
    price_per_unit: Decimal,
    fees: Decimal,
) -> Decimal:
    """BUY/transfer total is gross; SELL total is net realized proceeds after fees."""
    gross = quantity * price_per_unit
    return gross - fees if transaction_type == TransactionType.SELL else gross


def validate_holding_state(quantity: Decimal, total_invested: Decimal) -> None:
    if (
        not quantity.is_finite()
        or not total_invested.is_finite()
        or quantity < 0
        or quantity > MAX_QUANTITY
        or total_invested < 0
        or total_invested > MAX_TOTAL
    ):
        raise LedgerError(
            422,
            "Transaction would create an unsafe holding value",
            "unsafe_holding_value",
        )


def server_fx_fields(currency: Currency, rate: Decimal) -> ServerFxFields:
    """The transaction's currency and exchange rates, quantized to DB Numeric(20, 12)."""
    return {
        "currency": currency,
        "exchange_rate_to_usd": Decimal("1")
        if currency == Currency.USD
        else (Decimal("1") / rate).quantize(_RATE_QUANT),
        "exchange_rate_to_mxn": Decimal("1")
        if currency == Currency.MXN
        else rate.quantize(_RATE_QUANT),
    }


def apply_fx_fields(
    transaction: InvestmentTransaction, currency: Currency, rate: Decimal
) -> None:
    """Write server-owned currency and FX rate fields onto an ORM transaction."""
    fx = server_fx_fields(currency, rate)
    transaction.currency = fx["currency"]
    transaction.exchange_rate_to_usd = fx["exchange_rate_to_usd"]
    transaction.exchange_rate_to_mxn = fx["exchange_rate_to_mxn"]


@dataclass(frozen=True)
class LedgerEntry:
    """A transaction's ledger fields, frozen so a ledger can be compared before
    and after a change (the ORM rows are edited in place)."""

    id: int | None
    transaction_type: TransactionType
    quantity: Decimal
    price_per_unit: Decimal
    total_amount: Decimal
    fees: Decimal
    currency: Currency
    exchange_rate_to_usd: Decimal | None
    exchange_rate_to_mxn: Decimal | None
    executed_at: datetime
    created_at: datetime | None
    is_opening: bool = False

    @classmethod
    def from_create(cls, transaction_in: InvestmentTransactionCreate) -> LedgerEntry:
        return cls(
            id=None,
            transaction_type=transaction_in.transaction_type,
            quantity=transaction_in.quantity,
            price_per_unit=transaction_in.price_per_unit,
            total_amount=compute_total_amount(
                transaction_in.transaction_type,
                transaction_in.quantity,
                transaction_in.price_per_unit,
                transaction_in.fees,
            ),
            fees=transaction_in.fees,
            currency=transaction_in.currency,
            exchange_rate_to_usd=transaction_in.exchange_rate_to_usd,
            exchange_rate_to_mxn=transaction_in.exchange_rate_to_mxn,
            executed_at=transaction_in.executed_at,
            created_at=None,
            is_opening=False,
        )

    @classmethod
    def opening(
        cls,
        quantity: Decimal,
        cost: Decimal,
        *,
        currency: Currency,
        executed_at: datetime,
        created_at: datetime | None = None,
    ) -> LedgerEntry:
        return cls(
            id=None,
            transaction_type=TransactionType.TRANSFER_IN,
            quantity=quantity,
            price_per_unit=cost / quantity,
            total_amount=cost,
            fees=Decimal("0"),
            currency=currency,
            exchange_rate_to_usd=None,
            exchange_rate_to_mxn=None,
            executed_at=executed_at,
            created_at=created_at,
            is_opening=True,
        )


def ledger_entries(
    transactions: Sequence[InvestmentTransaction],
) -> list[LedgerEntry]:
    return [
        LedgerEntry(
            id=t.id,
            transaction_type=t.transaction_type,
            quantity=t.quantity,
            price_per_unit=t.price_per_unit,
            total_amount=t.total_amount,
            fees=t.fees,
            currency=t.currency,
            exchange_rate_to_usd=t.exchange_rate_to_usd,
            exchange_rate_to_mxn=t.exchange_rate_to_mxn,
            executed_at=t.executed_at,
            created_at=t.created_at,
            is_opening=bool(t.is_opening),
        )
        for t in transactions
    ]


# Replay works on ORM rows and frozen entries alike.
LedgerRow = InvestmentTransaction | LedgerEntry


@dataclass(frozen=True)
class HoldingBefore:
    """Immutable pre-mutation snapshot of a holding's ledger and cost basis."""

    entries: tuple[LedgerEntry, ...]
    avg_cost_basis: Decimal
    cost_currency: Currency

    @classmethod
    def capture(
        cls,
        holding: Holding,
        transactions: Sequence[InvestmentTransaction],
    ) -> HoldingBefore:
        return cls(
            entries=tuple(ledger_entries(transactions)),
            avg_cost_basis=holding.avg_cost_basis,
            cost_currency=holding.cost_currency,
        )


def is_opening_transaction(transaction: LedgerRow) -> bool:
    """Whether ``transaction`` is a server-owned synthetic opening position."""
    return bool(transaction.is_opening)


def transaction_rate(transaction: LedgerRow) -> Decimal | None:
    """The USD to MXN rate stored on a transaction when it was recorded."""
    if (
        transaction.currency == Currency.USD
        and transaction.exchange_rate_to_mxn is not None
    ):
        return transaction.exchange_rate_to_mxn
    if (
        transaction.currency == Currency.MXN
        and transaction.exchange_rate_to_usd is not None
        and transaction.exchange_rate_to_usd > 0
    ):
        return Decimal("1") / transaction.exchange_rate_to_usd
    return None


def ledger_order(transaction: LedgerRow) -> tuple[datetime, int]:
    # Unsaved rows (no id yet) sort after saved ones on the same instant.
    return (transaction.executed_at, transaction.id or 2**63)


def apply_to_position(
    quantity: Decimal,
    total_invested: Decimal,
    transaction: LedgerRow,
    *,
    cost_currency: Currency,
    usd_mxn_rate: Decimal,
) -> tuple[Decimal, Decimal]:
    """A position's (quantity, total invested) after one transaction."""
    kind = transaction.transaction_type

    def acquisition_cost() -> Decimal:
        # Acquisition fees increase cost basis, expressed in cost_currency.
        return convert_amount(
            transaction.total_amount + transaction.fees,
            from_currency=transaction.currency,
            to_currency=cost_currency,
            usd_mxn_rate=usd_mxn_rate,
        )

    if kind == TransactionType.BUY:
        new_quantity = quantity + transaction.quantity
        new_total_invested = total_invested + acquisition_cost()
    elif kind in (TransactionType.SELL, TransactionType.TRANSFER_OUT):
        if transaction.quantity > quantity:
            on = transaction.executed_at.date().isoformat()
            raise LedgerError(
                400,
                f"Cannot remove {transaction.quantity} units on {on}. "
                f"Only {quantity} held then.",
                "position_rule_violation",
            )
        # Proportionally reduce the invested amount.
        new_quantity = quantity - transaction.quantity
        new_total_invested = total_invested - (
            total_invested * (transaction.quantity / quantity)
        )
    elif kind == TransactionType.SPLIT:
        # transaction.quantity is the ratio (4 for a 4:1 split); total invested
        # stays, average cost drops.
        if transaction.quantity <= 0:
            raise LedgerError(
                400, "Split ratio must be positive", "position_rule_violation"
            )
        new_quantity = quantity * transaction.quantity
        new_total_invested = total_invested
    elif kind == TransactionType.TRANSFER_IN:
        new_quantity = quantity + transaction.quantity
        new_total_invested = total_invested + acquisition_cost()
    else:
        # Dividends don't affect quantity or cost basis.
        return quantity, total_invested

    validate_holding_state(new_quantity, new_total_invested)
    return new_quantity, new_total_invested


def replay_position(
    transactions: Sequence[LedgerRow],
    *,
    cost_currency: Currency,
    fallback_rate: Decimal,
) -> tuple[Decimal, Decimal]:
    """(quantity, total invested) from replaying ``transactions`` in date order.

    Each transaction converts at the rate stored on it. Raises LedgerError when
    a step would remove more units than were held at that date.
    """
    quantity, total_invested = Decimal("0"), Decimal("0")
    for transaction in sorted(transactions, key=ledger_order):
        quantity, total_invested = apply_to_position(
            quantity,
            total_invested,
            transaction,
            cost_currency=cost_currency,
            usd_mxn_rate=transaction_rate(transaction) or fallback_rate,
        )
    return quantity, total_invested


def _try_replay(
    entries: Sequence[LedgerRow],
    *,
    cost_currency: Currency,
    fallback_rate: Decimal,
) -> tuple[Decimal, Decimal] | None:
    try:
        return replay_position(
            entries, cost_currency=cost_currency, fallback_rate=fallback_rate
        )
    except LedgerError:
        return None


def same_position(a: tuple[Decimal, Decimal], b: tuple[Decimal, Decimal]) -> bool:
    return abs(a[0] - b[0]) <= QUANTITY_ZERO_TOLERANCE and abs(
        a[1] - b[1]
    ) <= _cost_tolerance(a[1], b[1])


def opening_position(
    transactions: Sequence[LedgerRow],
    *,
    current: tuple[Decimal, Decimal],
    cost_currency: Currency,
    fallback_rate: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """The position held before ``transactions`` that leads to ``current``.

    Walks the transactions backwards from the stored position. Returns ``None``
    when no valid opening explains it (for example the stored quantity is lower
    than the transactions alone produce, or residual cost cannot cross a full
    sale because a full sale zeroes out prior cost basis).
    """
    quantity, total_invested = current
    cost_tol = _cost_tolerance(current[1])
    for transaction in sorted(transactions, key=ledger_order, reverse=True):
        rate = transaction_rate(transaction) or fallback_rate
        kind = transaction.transaction_type
        if kind in (TransactionType.BUY, TransactionType.TRANSFER_IN):
            quantity -= transaction.quantity
            total_invested -= convert_amount(
                transaction.total_amount + transaction.fees,
                from_currency=transaction.currency,
                to_currency=cost_currency,
                usd_mxn_rate=rate,
            )
        elif kind in (TransactionType.SELL, TransactionType.TRANSFER_OUT):
            before = quantity + transaction.quantity
            if quantity > QUANTITY_ZERO_TOLERANCE:
                total_invested = total_invested * before / quantity
            else:
                # A full sale wipes out all prior cost basis, so any non-zero
                # residual cost after the sale cannot be explained by an opening.
                if abs(total_invested) > cost_tol:
                    return None
                total_invested = convert_amount(
                    before * transaction.price_per_unit,
                    from_currency=transaction.currency,
                    to_currency=cost_currency,
                    usd_mxn_rate=rate,
                )
            quantity = before
        elif kind == TransactionType.SPLIT:
            if transaction.quantity <= 0:
                return None
            quantity /= transaction.quantity
        if quantity < -QUANTITY_ZERO_TOLERANCE:
            return None
    if total_invested < -cost_tol:
        return None
    return max(quantity, Decimal("0")), max(total_invested, Decimal("0"))


def opening_date(holding: Holding, transactions: Sequence[LedgerRow]) -> datetime:
    """When an opening position is dated: before the first transaction, and
    no later than the holding was created."""
    first = min((t.executed_at for t in transactions), default=None)
    created = holding.created_at or datetime.now(timezone.utc)
    return min(first - timedelta(seconds=1), created) if first else created


def infer_missing_opening(
    entries: Sequence[LedgerRow],
    *,
    stored: tuple[Decimal, Decimal],
    cost_currency: Currency,
    fallback_rate: Decimal,
) -> tuple[bool, tuple[Decimal, Decimal] | None]:
    """Check whether ``entries`` already reproduce ``stored``, or infer a missing
    opening position.

    Returns ``(True, None)`` when ``entries`` already match ``stored``,
    ``(False, opening)`` when a positive opening explains the gap, or
    ``(False, None)`` when no valid opening can reconcile the ledger.
    """
    replayed = _try_replay(
        entries, cost_currency=cost_currency, fallback_rate=fallback_rate
    )
    if replayed is not None and same_position(replayed, stored):
        return True, None

    opening = opening_position(
        entries,
        current=stored,
        cost_currency=cost_currency,
        fallback_rate=fallback_rate,
    )
    if opening is None or opening[0] <= QUANTITY_ZERO_TOLERANCE:
        return False, None
    return False, opening


def backed_ledger_entries(
    holding: Holding,
    transactions: Sequence[InvestmentTransaction],
    *,
    fallback_rate: Decimal,
) -> list[LedgerEntry] | None:
    """The holding's frozen ledger entries, plus an unsaved opening for units
    the ledger doesn't explain. Returns ``None`` when no opening can explain
    the stored position."""
    entries = ledger_entries(transactions)
    backed, opening = infer_missing_opening(
        entries,
        stored=(holding.quantity, holding.total_invested),
        cost_currency=holding.cost_currency,
        fallback_rate=fallback_rate,
    )
    if backed:
        return entries
    if opening is None:
        return None
    executed_at = opening_date(holding, entries)
    return [
        *entries,
        LedgerEntry.opening(
            opening[0],
            opening[1],
            currency=holding.cost_currency,
            executed_at=executed_at,
            created_at=executed_at,
        ),
    ]


def solve_opening(
    holding: Holding,
    others: Sequence[InvestmentTransaction],
    *,
    target_position: tuple[Decimal, Decimal],
    cost_currency: Currency,
    rate: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute and verify the synthetic opening position that makes ``others``
    replay to ``target_position``, raising ``LedgerError(409)`` if impossible."""
    replayed_others = _try_replay(
        others, cost_currency=cost_currency, fallback_rate=rate
    )
    if replayed_others is not None and same_position(replayed_others, target_position):
        return Decimal("0"), Decimal("0")

    opening = opening_position(
        others,
        current=target_position,
        cost_currency=cost_currency,
        fallback_rate=rate,
    )
    if opening is None:
        raise LedgerError(
            409,
            "This holding's transactions already add up to more than that "
            "quantity or cost. Edit or delete a transaction instead.",
            "position_below_transactions",
            stage="validation",
        )
    cost_tol = _cost_tolerance(target_position[1])
    if opening[0] <= QUANTITY_ZERO_TOLERANCE and opening[1] > cost_tol:
        raise LedgerError(
            409,
            "This holding's transactions already account for its quantity, "
            "so its average cost can't be adjusted via the opening position. "
            "Edit a transaction instead.",
            "cost_mismatch_without_opening",
            stage="validation",
        )

    candidate_entries = list(ledger_entries(others))
    if opening[0] > QUANTITY_ZERO_TOLERANCE:
        candidate_entries.append(
            LedgerEntry.opening(
                opening[0],
                opening[1],
                currency=cost_currency,
                executed_at=opening_date(holding, others),
            )
        )
    replayed = _try_replay(
        candidate_entries, cost_currency=cost_currency, fallback_rate=rate
    )
    if replayed is None or not same_position(replayed, target_position):
        raise LedgerError(
            409,
            "This holding's transactions can't produce that position. "
            "Edit or delete a transaction instead.",
            "position_not_reproducible",
            stage="validation",
        )
    return opening
