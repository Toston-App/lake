"""The investment ledger: record a transaction against a holding.

Shared by ``POST /investments/transactions`` (and its ``/with-asset``
variant) and the chat/MCP ``record_investment_transaction`` tool. Errors are
``LedgerError`` (a ``ServiceError``), which the API reports with the same
status codes and messages as before. ``stage`` lets the endpoint time each
step for its telemetry; other callers leave it out.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.models.asset import ASSET_TYPE_TO_CLASS, Currency
from app.models.investment_transaction import TransactionType
from app.schemas.asset import AssetCreate
from app.schemas.holding import HoldingCreate
from app.schemas.investment_transaction import (
    InvestmentTransactionCreate,
    InvestmentTransactionEdit,
    TransactionWithAssetCreate,
)
from app.services import snapshot_history
from app.services.asset_resolver import AssetResolverService
from app.services.errors import ServiceError
from app.services.investment_rate_limiter import enforce_investment_rate_limit
from app.services.investments import usd_mxn_rate
from app.utilities.redis import invalidate_user_cache

Stage = Callable[[str], contextlib.AbstractContextManager[Any]]
# Told which asset a request is about once it is known (for telemetry).
OnAsset = Callable[[models.Asset], None]


class LedgerError(ServiceError):
    """A ledger rule refused the transaction."""

    def __init__(
        self, status_code: int, message: str, reason: str, stage: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason
        # The telemetry stage to blame, when it isn't the current one.
        self.stage = stage


def _no_stage(_name: str) -> contextlib.AbstractContextManager[Any]:
    return contextlib.nullcontext()


def _no_asset(_asset: models.Asset) -> None:
    return None


def request_fingerprint(payload: object) -> str:
    if hasattr(payload, "dict"):
        data = payload.dict(
            exclude={"currency", "exchange_rate_to_usd", "exchange_rate_to_mxn"}
        )
        if data.get("affects_cash_balance") is False:
            data.pop("affects_cash_balance")
    else:
        data = payload
    encoded = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def convert_amount(
    amount: Decimal,
    *,
    from_currency: models.Currency,
    to_currency: models.Currency,
    usd_mxn_rate: Decimal,
) -> Decimal:
    if from_currency == to_currency:
        return amount
    if from_currency == models.Currency.USD:
        return amount * usd_mxn_rate
    return amount / usd_mxn_rate


def cash_balance_currency(current_user: models.User) -> Currency:
    # TODO: replace country with separate locale and currency fields. Until then,
    # accept both the legacy currency values and the newer locale values.
    currency_by_country = {
        "USD": Currency.USD,
        "en-US": Currency.USD,
        "MXN": Currency.MXN,
        "es-MX": Currency.MXN,
    }
    currency = currency_by_country.get(current_user.country or "")
    if currency is None:
        raise LedgerError(
            422, "Cash balance currency must be USD or MXN", "cash_currency"
        )
    return currency


async def _apply_cash_delta(
    db: AsyncSession,
    *,
    owner_id: int,
    account_id: int,
    delta: Decimal,
) -> None:
    """Apply a cash balance delta to the account and user (locks Account → User)."""
    account = await crud.account.get_for_update_by_id(
        db, owner_id=owner_id, id=account_id
    )
    user = await crud.user.get_for_update(db, user_id=owner_id)
    if account is None or user is None:
        raise LedgerError(404, "Account or user not found", "account_not_found")

    account_balance = Decimal(str(account.current_balance or 0)) + delta
    user_balance = Decimal(str(user.balance_total or 0)) + delta
    if not account_balance.is_finite() or not user_balance.is_finite():
        raise LedgerError(422, "Cash balance would be invalid", "invalid_balance")

    account.current_balance = float(account_balance)
    user.balance_total = float(user_balance)
    db.add(account)
    db.add(user)
    await db.flush()


async def update_cash_balance_from_transaction(
    db: AsyncSession,
    *,
    owner_id: int,
    account_id: int,
    transaction: models.InvestmentTransaction,
    balance_currency: Currency,
    usd_mxn_rate: Decimal,
    reverse: bool = False,
) -> None:
    """Move the account and user cash balance by the transaction's cash effect.

    ``reverse`` undoes a transaction's effect (for edits and deletes).
    """
    delta = _cash_delta(
        transaction, balance_currency=balance_currency, usd_mxn_rate=usd_mxn_rate
    )
    if reverse:
        delta = -delta
    await _apply_cash_delta(db, owner_id=owner_id, account_id=account_id, delta=delta)


async def recover_idempotent_transaction(
    db: AsyncSession,
    *,
    owner_id: int,
    idempotency_key: str,
    fingerprint: str,
) -> models.InvestmentTransaction:
    """Resolve a concurrent unique-key race after rolling back the losing write."""
    await db.rollback()
    existing = await crud.investment_transaction.get_by_idempotency_key(
        db, owner_id=owner_id, idempotency_key=idempotency_key
    )
    if existing is None:
        raise LedgerError(409, "Concurrent ledger write conflict", "ledger_conflict")
    if existing.request_fingerprint != fingerprint:
        raise LedgerError(
            409,
            "Idempotency-Key was already used with a different request",
            "idempotency_mismatch",
        )
    return existing


def validate_holding_state(quantity: Decimal, total_invested: Decimal) -> None:
    if (
        not quantity.is_finite()
        or not total_invested.is_finite()
        or quantity < 0
        or quantity > 1e15
        or total_invested < 0
        or total_invested > 1e30
    ):
        raise LedgerError(
            422,
            "Transaction would create an unsafe holding value",
            "unsafe_holding_value",
        )


async def validate_transaction_against_holding(
    holding: models.Holding,
    transaction: InvestmentTransactionCreate,
) -> None:
    """Validate position-changing rules before any ledger row is written."""
    if transaction.transaction_type in (
        TransactionType.SELL,
        TransactionType.TRANSFER_OUT,
    ):
        if transaction.quantity > holding.quantity:
            raise LedgerError(
                400,
                f"Cannot remove {transaction.quantity} units. Only {holding.quantity} available.",
                "position_rule_violation",
            )

    if (
        transaction.transaction_type == TransactionType.SPLIT
        and transaction.quantity <= 0
    ):
        raise LedgerError(
            400, "Split ratio must be positive", "position_rule_violation"
        )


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


def ledger_entries(
    transactions: list[models.InvestmentTransaction],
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
LedgerRow = models.InvestmentTransaction | LedgerEntry


def is_opening_transaction(transaction: LedgerRow) -> bool:
    """Whether `transaction` is a server-owned synthetic opening position."""
    return bool(getattr(transaction, "is_opening", False))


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


async def update_holding_from_transaction(
    db: AsyncSession,
    holding: models.Holding,
    transaction: models.InvestmentTransaction,
    usd_mxn_rate: Decimal,
    commit: bool = True,
) -> None:
    """Update holding metrics after a transaction."""
    if transaction.transaction_type == TransactionType.DIVIDEND:
        return
    new_quantity, new_total_invested = apply_to_position(
        holding.quantity,
        holding.total_invested,
        transaction,
        cost_currency=holding.cost_currency,
        usd_mxn_rate=usd_mxn_rate,
    )
    await crud.holding.recalculate_cost_basis(
        db,
        holding=holding,
        new_quantity=new_quantity,
        new_total_invested=new_total_invested,
        usd_mxn_rate=usd_mxn_rate,
        commit=commit,
    )


def replay_position(
    transactions: Sequence[LedgerRow],
    *,
    cost_currency: Currency,
    fallback_rate: Decimal,
) -> tuple[Decimal, Decimal]:
    """(quantity, total invested) from replaying `transactions` in date order.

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


def ledger_order(transaction: LedgerRow) -> tuple[datetime, int]:
    # Unsaved rows (no id yet) sort after saved ones on the same instant.
    return (transaction.executed_at, transaction.id or 2**63)


# Positions are compared at this precision: replay and stored values can
# differ in the last digits of proportional sells.
POSITION_TOLERANCE = Decimal("0.000001")


def same_position(a: tuple[Decimal, Decimal], b: tuple[Decimal, Decimal]) -> bool:
    return all(abs(x - y) <= POSITION_TOLERANCE for x, y in zip(a, b, strict=True))


def opening_position(
    transactions: Sequence[LedgerRow],
    *,
    current: tuple[Decimal, Decimal],
    cost_currency: Currency,
    fallback_rate: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """The position held before `transactions` that leads to `current`.

    Walks the transactions backwards from the stored position. None when no
    valid opening explains it (for example the stored quantity is lower than
    the transactions alone produce).
    """
    quantity, total_invested = current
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
            # A full sale leaves no trace of the cost it removed; any cost
            # works for the opening then, since the sale removes all of it.
            total_invested = (
                total_invested * before / quantity
                if quantity > 0
                else before * transaction.price_per_unit
            )
            quantity = before
        elif kind == TransactionType.SPLIT:
            quantity /= transaction.quantity
        if quantity < -POSITION_TOLERANCE:
            return None
    if total_invested < -POSITION_TOLERANCE:
        return None
    return max(quantity, Decimal("0")), max(total_invested, Decimal("0"))


OPENING_NOTE = "Opening position"


def opening_date(
    holding: models.Holding, transactions: Sequence[LedgerRow]
) -> datetime:
    """When an opening position is dated: before the first transaction, and
    no later than the holding was created."""
    first = min((t.executed_at for t in transactions), default=None)
    created = holding.created_at or datetime.now(timezone.utc)
    return min(first - timedelta(seconds=1), created) if first else created


async def ensure_ledger_backed(
    db: AsyncSession,
    holding: models.Holding,
    transactions: list[models.InvestmentTransaction],
    *,
    rate: Decimal,
) -> list[models.InvestmentTransaction]:
    """Make the holding's position follow from its transactions.

    Holdings created before positions were ledger-backed, or edited by hand,
    hold units no transaction explains. Record those as an opening transfer in,
    dated before the first transaction, so a replay reproduces the holding.
    Returns the transactions including any opening that was added.
    """
    stored = (holding.quantity, holding.total_invested)
    try:
        replayed = replay_position(
            transactions, cost_currency=holding.cost_currency, fallback_rate=rate
        )
    except LedgerError:
        replayed = None
    if replayed is not None and same_position(replayed, stored):
        return transactions

    opening = opening_position(
        transactions,
        current=stored,
        cost_currency=holding.cost_currency,
        fallback_rate=rate,
    )
    if opening is None or opening[0] <= 0:
        raise LedgerError(
            409,
            "This holding's position doesn't match its transactions, so it "
            "can't be changed safely.",
            "holding_out_of_sync",
        )
    opening_tx = await _record_opening(
        db,
        holding,
        opening,
        executed_at=opening_date(holding, transactions),
        rate=rate,
    )
    return [*transactions, opening_tx]


async def _opening_price(
    db: AsyncSession,
    holding: models.Holding,
    opening: tuple[Decimal, Decimal],
    *,
    rate: Decimal,
) -> tuple[Currency, Decimal]:
    """The opening's currency and unit price: its cost per unit, in the asset's
    currency."""
    quantity, cost = opening
    asset = await crud.asset.get(db, id=holding.asset_id)
    return asset.currency, convert_amount(
        cost / quantity,
        from_currency=holding.cost_currency,
        to_currency=asset.currency,
        usd_mxn_rate=rate,
    )


async def _record_opening(
    db: AsyncSession,
    holding: models.Holding,
    opening: tuple[Decimal, Decimal],
    *,
    executed_at: datetime,
    rate: Decimal,
) -> models.InvestmentTransaction:
    asset_currency, price = await _opening_price(db, holding, opening, rate=rate)
    return await crud.investment_transaction.create_with_owner(
        db,
        obj_in=InvestmentTransactionCreate(
            holding_id=holding.id,
            account_id=holding.account_id,
            transaction_type=TransactionType.TRANSFER_IN,
            quantity=opening[0],
            price_per_unit=price,
            executed_at=executed_at,
            notes=OPENING_NOTE,
            **_server_fx_fields(asset_currency, rate),
        ),
        owner_id=holding.owner_id,
        idempotency_key=f"opening:{holding.id}:{uuid.uuid4().hex}",
        request_fingerprint=OPENING_NOTE,
        is_opening=True,
        commit=False,
    )


async def set_position(
    db: AsyncSession,
    holding: models.Holding,
    *,
    quantity: Decimal,
    avg_cost_basis: Decimal,
    rate: Decimal,
    cost_currency: Currency | None = None,
    stage: Stage = _no_stage,
) -> None:
    """Edit a locked holding's position by rewriting its opening position.

    Its other transactions stay as recorded. The opening becomes the position,
    held before them, that makes the ledger replay to `quantity` units at
    `avg_cost_basis` each (in `cost_currency` or the holding's current
    currency); it is removed when they reach that alone. Refused when no
    opening can, because they already hold more than `quantity` or leave
    unaccounted cost without any opening units. Does not commit.
    """
    previous_cost_currency = holding.cost_currency
    previous_avg_cost = holding.avg_cost_basis
    new_cost_currency = cost_currency or holding.cost_currency

    with stage("ledger_replay"):
        transactions = await ensure_ledger_backed(
            db, holding, await holding_transactions(db, holding), rate=rate
        )
    before = ledger_entries(transactions)
    openings = [t for t in transactions if is_opening_transaction(t)]
    others = [t for t in transactions if not is_opening_transaction(t)]

    opening = opening_position(
        others,
        current=(quantity, quantity * avg_cost_basis),
        cost_currency=new_cost_currency,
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
    if opening[0] <= POSITION_TOLERANCE and opening[1] > POSITION_TOLERANCE:
        raise LedgerError(
            409,
            "This holding's transactions already account for its quantity, "
            "so its average cost can't be adjusted via the opening position. "
            "Edit a transaction instead.",
            "cost_mismatch_without_opening",
            stage="validation",
        )

    holding.cost_currency = new_cost_currency
    after = list(others)
    with stage("database_write"):
        if opening[0] <= POSITION_TOLERANCE:
            for old in openings:
                await db.delete(old)
        elif openings:
            kept, *extra = openings
            for old in extra:
                await db.delete(old)
            # The opening is computed as held before every other transaction;
            # a holding opened before its backfilled history must move there,
            # or the replay lands on a different cost.
            if others:
                first = min(t.executed_at for t in others)
                kept.executed_at = min(kept.executed_at, first - timedelta(seconds=1))
            asset_currency, kept.price_per_unit = await _opening_price(
                db, holding, opening, rate=rate
            )
            # Priced at today's rate, so replayed at it too.
            for field, value in _server_fx_fields(asset_currency, rate).items():
                setattr(kept, field, value)
            kept.quantity = opening[0]
            kept.total_amount = kept.quantity * kept.price_per_unit
            kept.updated_at = datetime.now(timezone.utc)
            db.add(kept)
            after.append(kept)
        else:
            after.append(
                await _record_opening(
                    db,
                    holding,
                    opening,
                    executed_at=opening_date(holding, others),
                    rate=rate,
                )
            )

    with stage("holding_update"):
        await rebuild_holding(db, holding, after, rate=rate)
    with stage("history_update"):
        await snapshot_history.rewrite_holding(
            db,
            holding,
            before=before,
            after=ledger_entries(after),
            fallback_rate=rate,
            previous_avg_cost_basis=previous_avg_cost,
            old_cost_currency=previous_cost_currency,
            every_day=previous_cost_currency != new_cost_currency,
        )


async def holding_transactions(
    db: AsyncSession, holding: models.Holding
) -> list[models.InvestmentTransaction]:
    result = await db.execute(
        select(models.InvestmentTransaction).where(
            models.InvestmentTransaction.holding_id == holding.id,
            models.InvestmentTransaction.owner_id == holding.owner_id,
        )
    )
    return list(result.scalars().all())


async def rebuild_holding(
    db: AsyncSession,
    holding: models.Holding,
    transactions: list[models.InvestmentTransaction],
    *,
    rate: Decimal,
) -> None:
    """Set the holding's position to the replay of `transactions`. No commit."""
    quantity, total_invested = replay_position(
        transactions, cost_currency=holding.cost_currency, fallback_rate=rate
    )
    was_empty = holding.quantity <= 0
    await crud.holding.recalculate_cost_basis(
        db,
        holding=holding,
        new_quantity=quantity,
        new_total_invested=total_invested,
        usd_mxn_rate=rate,
        commit=False,
    )
    if was_empty and quantity > 0:
        # No per-unit value to scale from: value it at the latest known price.
        price = await crud.asset_price.get_latest_by_asset(
            db, asset_id=holding.asset_id
        )
        if price is not None:
            await crud.holding.update_holding_value(
                db,
                holding=holding,
                current_price=price.price,
                price_usd=price.price_usd,
                price_mxn=price.price_mxn,
                commit=False,
            )
            await crud.account.recalculate_total_investments(
                db, account_id=holding.account_id, commit=False
            )


def _cash_delta(
    transaction: models.InvestmentTransaction,
    *,
    balance_currency: Currency,
    usd_mxn_rate: Decimal,
) -> Decimal:
    """How much the transaction moved cash, in the balance currency.

    A buy spends its cost plus fees; anything else adds its total amount.
    """
    amount = transaction.total_amount
    if transaction.transaction_type == TransactionType.BUY:
        amount += transaction.fees
    converted = convert_amount(
        amount,
        from_currency=transaction.currency,
        to_currency=balance_currency,
        usd_mxn_rate=usd_mxn_rate,
    )
    return (
        -converted if transaction.transaction_type == TransactionType.BUY else converted
    )


async def record_transaction(
    db: AsyncSession,
    user: models.User,
    transaction_in: InvestmentTransactionCreate,
    *,
    idempotency_key: str,
    stage: Stage = _no_stage,
    on_asset: OnAsset = _no_asset,
) -> models.InvestmentTransaction:
    """Record a buy, sell, dividend, split or transfer on one of the user's holdings.

    Updates the holding's quantity, cost basis and total invested and, when
    ``affects_cash_balance``, the account and user cash balance. Replaying the
    same request with the same key returns the first transaction.
    """
    fingerprint = request_fingerprint(transaction_in)
    existing = await crud.investment_transaction.get_by_idempotency_key(
        db, owner_id=user.id, idempotency_key=idempotency_key
    )
    if existing:
        if existing.request_fingerprint != fingerprint:
            raise LedgerError(
                409,
                "Idempotency-Key was already used with a different request",
                "idempotency_mismatch",
            )
        return existing

    with stage("ownership_check"):
        account = await crud.account.get_by_id(
            db, id=transaction_in.account_id, owner_id=user.id
        )
    if not account:
        raise LedgerError(404, "Account not found", "account_not_found")

    balance_currency = (
        cash_balance_currency(user) if transaction_in.affects_cash_balance else None
    )

    candidate = await crud.holding.get_by_id_and_owner(
        db, holding_id=transaction_in.holding_id, owner_id=user.id
    )
    if not candidate:
        raise LedgerError(404, "Holding not found", "holding_not_found")
    if candidate.account_id != account.id:
        raise LedgerError(403, "Not enough permissions", "account_holding_mismatch")

    # Do not hold a database row lock while waiting for an upstream FX service.
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()

    # Lock the owner-scoped holding so concurrent sells cannot overspend it.
    with stage("row_lock"):
        holding = await crud.holding.get_for_update_by_owner(
            db, holding_id=transaction_in.holding_id, owner_id=user.id
        )
    if not holding:
        raise LedgerError(404, "Holding not found", "holding_not_found")
    if holding.owner_id != user.id or holding.account_id != account.id:
        raise LedgerError(403, "Not enough permissions", "holding_access_denied")
    on_asset(holding.asset)

    # Currency and exchange rates are server-owned financial fields.
    transaction_in = transaction_in.copy(
        update=_server_fx_fields(holding.asset.currency, rate)
    )
    transaction, _recovered = await _write_and_apply(
        db,
        user,
        holding=holding,
        account_id=account.id,
        transaction_in=transaction_in,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        rate=rate,
        balance_currency=balance_currency,
        stage=stage,
    )
    return transaction


def _server_fx_fields(currency: Currency, rate: Decimal) -> dict[str, Any]:
    """The transaction's currency and exchange rates, which the server owns."""
    return {
        "currency": currency,
        "exchange_rate_to_usd": Decimal("1")
        if currency.value == "USD"
        else Decimal("1") / rate,
        "exchange_rate_to_mxn": Decimal("1") if currency.value == "MXN" else rate,
    }


async def _write_and_apply(
    db: AsyncSession,
    user: models.User,
    *,
    holding: models.Holding,
    account_id: int,
    transaction_in: InvestmentTransactionCreate,
    idempotency_key: str,
    fingerprint: str,
    rate: Decimal,
    balance_currency: Currency | None,
    stage: Stage,
) -> tuple[models.InvestmentTransaction, bool]:
    """Write the ledger row, apply it to the holding and cash, and commit.

    Returns the transaction and whether it was a concurrent duplicate that
    was recovered instead of written (then nothing else was applied).
    """
    previous_avg_cost = holding.avg_cost_basis
    with stage("ledger_replay"):
        existing_transactions = await ensure_ledger_backed(
            db, holding, await holding_transactions(db, holding), rate=rate
        )
    with stage("transaction_validation"):
        candidate = LedgerEntry(
            id=None,
            transaction_type=transaction_in.transaction_type,
            quantity=transaction_in.quantity,
            price_per_unit=transaction_in.price_per_unit,
            total_amount=_total_amount(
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
        replay_position(
            [*existing_transactions, candidate],
            cost_currency=holding.cost_currency,
            fallback_rate=rate,
        )
    try:
        with stage("ledger_write"):
            transaction = await crud.investment_transaction.create_with_owner(
                db,
                obj_in=transaction_in,
                owner_id=user.id,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                commit=False,
            )
    except IntegrityError:
        existing = await recover_idempotent_transaction(
            db,
            owner_id=user.id,
            idempotency_key=idempotency_key,
            fingerprint=fingerprint,
        )
        return existing, True

    with stage("holding_update"):
        after = [*existing_transactions, transaction]
        await rebuild_holding(db, holding, after, rate=rate)
    with stage("history_update"):
        await snapshot_history.rewrite_holding(
            db,
            holding,
            before=ledger_entries(existing_transactions),
            after=ledger_entries(after),
            fallback_rate=rate,
            previous_avg_cost_basis=previous_avg_cost,
        )
    if balance_currency is not None:
        with stage("cash_balance_update"):
            await update_cash_balance_from_transaction(
                db,
                owner_id=user.id,
                account_id=account_id,
                transaction=transaction,
                balance_currency=balance_currency,
                usd_mxn_rate=rate,
            )
    with stage("commit"):
        await db.commit()
        await db.refresh(transaction)
    if transaction.affects_cash_balance:
        await invalidate_user_cache(user.id)
    return transaction, False


@dataclass(frozen=True)
class WithAssetResult:
    transaction: models.InvestmentTransaction
    asset_created: bool
    holding_created: bool
    asset_id: int
    holding_id: int


async def _resolve_external_asset(
    db: AsyncSession,
    user: models.User,
    transaction_in: TransactionWithAssetCreate,
    stage: Stage,
) -> tuple[models.Asset, bool]:
    """The global asset for a provider id: an existing one, or a new unsaved one."""
    if transaction_in.provider is None or not transaction_in.external_id:
        raise LedgerError(
            422,
            "Provide asset_id or provider+external_id",
            "asset_identity_missing",
            stage="validation",
        )
    with stage("rate_limit"):
        await enforce_investment_rate_limit(f"user:{user.id}:resolve-asset", 1.0)
    with stage("asset_resolution"):
        if transaction_in.provider.value == "yahoo":
            resolved = await AssetResolverService.resolve_from_yahoo(
                transaction_in.external_id
            )
        else:
            resolved = await AssetResolverService.resolve_from_coingecko(
                transaction_in.external_id
            )

    if resolved.coingecko_id:
        existing = await crud.asset.get_by_coingecko_id(
            db, coingecko_id=resolved.coingecko_id
        )
        if existing is None and await crud.asset.get_by_symbol(
            db, symbol=resolved.symbol
        ):
            raise LedgerError(
                409,
                "External asset symbol conflicts with an existing global asset",
                "external_symbol_conflict",
                stage="identity_check",
            )
    else:
        existing = await crud.asset.get_by_symbol(db, symbol=resolved.symbol)

    if existing:
        if (
            existing.asset_type != resolved.asset_type
            or existing.market != resolved.market
            or existing.currency != resolved.currency
        ):
            raise LedgerError(
                409,
                "External asset conflicts with an existing global asset",
                "external_asset_conflict",
                stage="identity_check",
            )
        return existing, False

    asset_in = AssetCreate(
        symbol=resolved.symbol,
        name=resolved.name,
        asset_type=resolved.asset_type,
        asset_class=ASSET_TYPE_TO_CLASS.get(resolved.asset_type),
        currency=resolved.currency,
        market=resolved.market,
        country=resolved.country,
        coingecko_id=resolved.coingecko_id,
    )
    try:
        asset = await crud.asset.create(db, obj_in=asset_in, commit=False)
    except IntegrityError:
        await db.rollback()
        raise LedgerError(
            409,
            "Asset was concurrently created; retry the request",
            "concurrent_asset_creation",
            stage="asset_write",
        ) from None
    return asset, True


async def _holding_for(
    db: AsyncSession,
    user: models.User,
    *,
    account_id: int,
    asset: models.Asset,
    transaction_type: TransactionType,
    rate: Decimal,
    stage: Stage,
) -> tuple[models.Holding, bool]:
    """The account's holding of ``asset``, locked; or a new empty one."""
    existing = await crud.holding.get_by_account_and_asset(
        db, account_id=account_id, asset_id=asset.id, owner_id=user.id
    )
    if existing:
        with stage("row_lock"):
            holding = await crud.holding.get_for_update_by_owner(
                db, holding_id=existing.id, owner_id=user.id
            )
        if not holding:
            raise LedgerError(404, "Holding not found", "holding_not_found")
        return holding, False

    if not asset.is_active:
        raise LedgerError(409, "Asset is inactive", "asset_inactive", "validation")
    if transaction_type not in (TransactionType.BUY, TransactionType.TRANSFER_IN):
        raise LedgerError(
            400,
            "A new holding must start with a buy or transfer_in transaction",
            "invalid_initial_transaction",
            stage="validation",
        )
    holding_in = HoldingCreate(
        asset_id=asset.id,
        account_id=account_id,
        quantity=0.0,
        avg_cost_basis=0.0,
        cost_currency=asset.currency,
    )
    try:
        holding = await crud.holding.create_with_owner(
            db,
            obj_in=holding_in,
            owner_id=user.id,
            asset_currency=asset.currency,
            usd_mxn_rate=rate,
            commit=False,
        )
    except IntegrityError:
        await db.rollback()
        raise LedgerError(
            409,
            "A holding for this asset already exists in the account; retry the request",
            "concurrent_holding_creation",
            stage="holding_write",
        ) from None
    return holding, True


async def record_transaction_with_asset(
    db: AsyncSession,
    user: models.User,
    transaction_in: TransactionWithAssetCreate,
    *,
    idempotency_key: str,
    stage: Stage = _no_stage,
    on_asset: OnAsset = _no_asset,
) -> WithAssetResult:
    """Record a transaction, creating the asset and the holding when needed.

    The asset is ``asset_id`` or resolved from ``provider`` + ``external_id``
    (created globally if new). A new holding must start with a buy or a
    transfer in. Replaying the same request with the same key returns the
    first transaction.
    """
    fingerprint = request_fingerprint(transaction_in)
    existing = await crud.investment_transaction.get_by_idempotency_key(
        db, owner_id=user.id, idempotency_key=idempotency_key
    )
    if existing:
        if existing.request_fingerprint != fingerprint:
            raise LedgerError(
                409,
                "Idempotency-Key was already used with a different request",
                "idempotency_mismatch",
            )
        holding = await crud.holding.get(db, id=existing.holding_id)
        return WithAssetResult(existing, False, False, holding.asset_id, holding.id)

    # Validate ownership before resolving or creating any shared asset state.
    with stage("ownership_check"):
        account = await crud.account.get_by_id(
            db, id=transaction_in.account_id, owner_id=user.id
        )
    if not account:
        raise LedgerError(404, "Account not found", "account_not_found")
    balance_currency = (
        cash_balance_currency(user) if transaction_in.affects_cash_balance else None
    )

    if transaction_in.asset_id is not None:
        with stage("asset_lookup"):
            asset = await crud.asset.get(db, id=transaction_in.asset_id)
        if not asset:
            raise LedgerError(404, "Asset not found", "asset_not_found")
        asset_created = False
    else:
        asset, asset_created = await _resolve_external_asset(
            db, user, transaction_in, stage
        )
    on_asset(asset)

    # Resolve FX before locking an existing holding.
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    holding, holding_created = await _holding_for(
        db,
        user,
        account_id=account.id,
        asset=asset,
        transaction_type=transaction_in.transaction_type,
        rate=rate,
        stage=stage,
    )

    tx_in = InvestmentTransactionCreate(
        holding_id=holding.id,
        account_id=account.id,
        transaction_type=transaction_in.transaction_type,
        quantity=transaction_in.quantity,
        price_per_unit=transaction_in.price_per_unit,
        fees=transaction_in.fees,
        affects_cash_balance=transaction_in.affects_cash_balance,
        executed_at=transaction_in.executed_at,
        notes=transaction_in.notes,
        **_server_fx_fields(asset.currency, rate),
    )

    transaction, recovered = await _write_and_apply(
        db,
        user,
        holding=holding,
        account_id=account.id,
        transaction_in=tx_in,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        rate=rate,
        balance_currency=balance_currency,
        stage=stage,
    )
    if recovered:
        # A concurrent request with the same key won; report what it created.
        return WithAssetResult(
            transaction,
            False,
            False,
            transaction.holding.asset_id,
            transaction.holding.id,
        )
    return WithAssetResult(
        transaction, asset_created, holding_created, asset.id, holding.id
    )


async def _locked_transaction(
    db: AsyncSession, user: models.User, transaction_id: int
) -> tuple[models.InvestmentTransaction, models.Holding]:
    """The user's transaction and its holding, locked for a ledger change."""
    transaction = await crud.investment_transaction.get_by_id_and_owner(
        db, transaction_id=transaction_id, owner_id=user.id
    )
    if transaction is None:
        raise LedgerError(404, "Transaction not found", "transaction_not_found")
    holding = await crud.holding.get_for_update_by_owner(
        db, holding_id=transaction.holding_id, owner_id=user.id
    )
    if holding is None:
        raise LedgerError(404, "Holding not found", "holding_not_found")
    return transaction, holding


async def _reverse_cash(
    db: AsyncSession,
    user: models.User,
    transaction: models.InvestmentTransaction,
    *,
    reverse: bool,
) -> None:
    if not transaction.affects_cash_balance:
        return
    await update_cash_balance_from_transaction(
        db,
        owner_id=user.id,
        account_id=transaction.account_id,
        transaction=transaction,
        balance_currency=cash_balance_currency(user),
        usd_mxn_rate=transaction_rate(transaction) or await usd_mxn_rate(),
        reverse=reverse,
    )


def _total_amount(
    transaction_type: TransactionType,
    quantity: Decimal,
    price_per_unit: Decimal,
    fees: Decimal,
) -> Decimal:
    # Same rule as on create: a sell's total is its proceeds after fees.
    gross = quantity * price_per_unit
    return gross - fees if transaction_type == TransactionType.SELL else gross


async def update_transaction(
    db: AsyncSession,
    user: models.User,
    transaction_id: int,
    changes: InvestmentTransactionEdit,
    *,
    stage: Stage = _no_stage,
) -> models.InvestmentTransaction:
    """Edit a transaction and rebuild its holding from the corrected ledger.

    The type, holding, account, currency and exchange rates stay as recorded.
    Cash moved by the old version is given back and the new version applied in
    a single net adjustment after snapshot locks are acquired (preserving the
    Holding → PortfolioSnapshot → Account → User lock order).
    """
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    with stage("row_lock"):
        transaction, holding = await _locked_transaction(db, user, transaction_id)
    previous_avg_cost = holding.avg_cost_basis
    with stage("ledger_replay"):
        transactions = await ensure_ledger_backed(
            db, holding, await holding_transactions(db, holding), rate=rate
        )

    before = ledger_entries(transactions)
    tx_rate = transaction_rate(transaction) or rate
    balance_currency: Currency | None = None
    old_delta = Decimal("0")
    if transaction.affects_cash_balance:
        balance_currency = cash_balance_currency(user)
        old_delta = _cash_delta(
            transaction, balance_currency=balance_currency, usd_mxn_rate=tx_rate
        )

    data = changes.dict(exclude_unset=True)
    for field in ("quantity", "price_per_unit", "fees", "executed_at", "notes"):
        if field in data and (data[field] is not None or field == "notes"):
            setattr(transaction, field, data[field])
    if data.get("affects_cash_balance") is not None:
        transaction.affects_cash_balance = data["affects_cash_balance"]
    if transaction.affects_cash_balance:
        if transaction.transaction_type not in (
            TransactionType.BUY,
            TransactionType.SELL,
        ):
            raise LedgerError(
                422,
                "Cash balance can only be updated for buy or sell transactions",
                "cash_balance_type",
            )
        balance_currency = balance_currency or cash_balance_currency(user)
    transaction.total_amount = _total_amount(
        transaction.transaction_type,
        transaction.quantity,
        transaction.price_per_unit,
        transaction.fees,
    )
    if transaction.total_amount < 0:
        raise LedgerError(
            422, "Disposal fees cannot exceed gross proceeds", "invalid_total_amount"
        )
    if transaction.total_amount > Decimal("1e30"):
        raise LedgerError(422, "Transaction total is too large", "invalid_total_amount")
    transaction.updated_at = datetime.now(timezone.utc)
    db.add(transaction)

    new_delta = (
        _cash_delta(
            transaction, balance_currency=balance_currency, usd_mxn_rate=tx_rate
        )
        if transaction.affects_cash_balance and balance_currency is not None
        else Decimal("0")
    )
    net_delta = new_delta - old_delta

    with stage("holding_update"):
        await rebuild_holding(db, holding, transactions, rate=rate)
    with stage("history_update"):
        await snapshot_history.rewrite_holding(
            db,
            holding,
            before=before,
            after=ledger_entries(transactions),
            fallback_rate=rate,
            previous_avg_cost_basis=previous_avg_cost,
        )
    if net_delta != 0:
        with stage("cash_balance_update"):
            await _apply_cash_delta(
                db,
                owner_id=user.id,
                account_id=transaction.account_id,
                delta=net_delta,
            )
    with stage("commit"):
        await db.commit()
        await db.refresh(transaction)
    await invalidate_user_cache(user.id)
    return transaction


async def delete_transaction(
    db: AsyncSession,
    user: models.User,
    transaction_id: int,
    *,
    stage: Stage = _no_stage,
) -> models.InvestmentTransaction:
    """Delete a transaction, rebuild its holding and give back the cash it moved.

    Refused when the rest of the history no longer adds up, for example when a
    later sale depends on the deleted buy.
    """
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    with stage("row_lock"):
        transaction, holding = await _locked_transaction(db, user, transaction_id)
    previous_avg_cost = holding.avg_cost_basis
    with stage("ledger_replay"):
        transactions = await ensure_ledger_backed(
            db, holding, await holding_transactions(db, holding), rate=rate
        )
    remaining = [t for t in transactions if t.id != transaction.id]

    with stage("holding_update"):
        await rebuild_holding(db, holding, remaining, rate=rate)
    with stage("history_update"):
        await snapshot_history.rewrite_holding(
            db,
            holding,
            before=ledger_entries(transactions),
            after=ledger_entries(remaining),
            fallback_rate=rate,
            previous_avg_cost_basis=previous_avg_cost,
        )
    with stage("cash_balance_update"):
        await _reverse_cash(db, user, transaction, reverse=True)
    with stage("database_write"):
        await db.delete(transaction)
    with stage("commit"):
        await db.commit()
    await invalidate_user_cache(user.id)
    return transaction


async def delete_holding_ledger(
    db: AsyncSession, holding: models.Holding, *, rate: Decimal
) -> int:
    """Delete a locked holding's transactions, giving back any cash they moved,
    and remove the holding from every stored snapshot.

    Returns how many were deleted. Does not delete the holding or commit.
    Callers are responsible for cache invalidation after commit.
    """
    previous_avg_cost = holding.avg_cost_basis
    transactions = await holding_transactions(db, holding)
    try:
        backed = await ensure_ledger_backed(db, holding, transactions, rate=rate)
    except LedgerError:
        # Its history is estimated from the average cost instead.
        backed = transactions
    await snapshot_history.rewrite_holding(
        db,
        holding,
        before=ledger_entries(backed),
        after=[],
        fallback_rate=rate,
        previous_avg_cost_basis=previous_avg_cost,
        every_day=True,
    )
    transactions = backed
    owner = None
    for transaction in transactions:
        if transaction.affects_cash_balance:
            owner = owner or await crud.user.get(db, id=holding.owner_id)
            await _reverse_cash(db, owner, transaction, reverse=True)
        await db.delete(transaction)
    await db.flush()
    return len(transactions)
