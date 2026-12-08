"""The investment transaction ledger: record, edit, and delete transactions.

Shared by ``POST/PUT/DELETE /investments/transactions`` (including
``/with-asset``) and the chat/MCP ``record_investment_transaction`` tool.
Errors are ``LedgerError`` (a ``ServiceError``), which the API reports with
the same status codes and messages. ``stage`` lets the endpoint time each
step for telemetry; other callers omit it.

All ledger mutations obey the strict lock order:
Holding → PortfolioSnapshot → Account → User.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.models.asset import ASSET_TYPE_TO_CLASS
from app.models.investment_transaction import TransactionType
from app.schemas.asset import AssetCreate, ExternalAssetProvider
from app.schemas.holding import HoldingCreate
from app.schemas.investment_transaction import (
    InvestmentTransactionCreate,
    InvestmentTransactionEdit,
    TransactionWithAssetCreate,
)
from app.services import snapshot_history
from app.services.asset_resolver import AssetResolverService
from app.services.investment_rate_limiter import enforce_investment_rate_limit
from app.services.investments import usd_mxn_rate
from app.services.ledger_cash import (
    apply_cash_delta,
    cash_balance_currency,
    cash_effect,
)
from app.services.ledger_math import (
    MAX_TOTAL,
    HoldingBefore,
    LedgerEntry,
    LedgerError,
    apply_to_position,
    compute_total_amount,
    ledger_entries,
    replay_position,
    server_fx_fields,
)
from app.services.ledger_openings import load_backed_ledger
from app.utilities.redis import invalidate_user_cache

Stage = Callable[[str], contextlib.AbstractContextManager[Any]]
# Told which asset a request is about once it is known (for telemetry).
OnAsset = Callable[[models.Asset], None]


def no_stage(_name: str) -> contextlib.AbstractContextManager[Any]:
    return contextlib.nullcontext()


def no_asset(_asset: models.Asset) -> None:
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


async def update_holding_from_transaction(
    db: AsyncSession,
    holding: models.Holding,
    transaction: models.InvestmentTransaction,
    usd_mxn_rate: Decimal,
    commit: bool = True,
) -> None:
    """Update holding metrics after a single transaction."""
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


async def apply_latest_price(db: AsyncSession, holding: models.Holding) -> None:
    """Value ``holding`` at its asset's latest cached price when one exists."""
    price = await crud.asset_price.get_latest_by_asset(db, asset_id=holding.asset_id)
    if price is None:
        return
    await crud.holding.update_holding_value(
        db,
        holding=holding,
        current_price=price.price,
        price_usd=price.price_usd,
        price_mxn=price.price_mxn,
        commit=False,
    )


async def rebuild_holding(
    db: AsyncSession,
    holding: models.Holding,
    transactions: list[models.InvestmentTransaction],
    *,
    rate: Decimal,
    recalculate_account: bool = True,
) -> None:
    """Set the holding's position to the replay of ``transactions``. No commit."""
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
        recalculate_account=False,
    )
    if was_empty and quantity > 0:
        # No per-unit value to scale from: value it at the latest known price.
        await apply_latest_price(db, holding)
    if recalculate_account:
        await crud.account.recalculate_total_investments(
            db, account_id=holding.account_id, commit=False
        )


async def apply_ledger_change(
    db: AsyncSession,
    holding: models.Holding,
    *,
    before: HoldingBefore,
    after: list[models.InvestmentTransaction],
    rate: Decimal,
    cash_delta: Decimal = Decimal("0"),
    every_day: bool = False,
    stage: Stage = no_stage,
) -> None:
    """Apply a ledger mutation on a locked holding in strict lock order:
    Holding → PortfolioSnapshot → Account → User.
    """
    with stage("holding_update"):
        await rebuild_holding(db, holding, after, rate=rate, recalculate_account=False)
    with stage("history_update"):
        await snapshot_history.rewrite_holding(
            db,
            holding,
            before=before,
            after=ledger_entries(after),
            fallback_rate=rate,
            every_day=every_day,
        )
    await crud.account.recalculate_total_investments(
        db, account_id=holding.account_id, commit=False
    )
    if cash_delta != 0:
        with stage("cash_balance_update"):
            await apply_cash_delta(
                db,
                owner_id=holding.owner_id,
                account_id=holding.account_id,
                delta=cash_delta,
            )


async def resolve_or_create_asset(
    db: AsyncSession,
    user: models.User,
    *,
    asset_id: int | None,
    provider: ExternalAssetProvider | None,
    external_id: str | None,
    stage: Stage = no_stage,
) -> tuple[models.Asset, bool]:
    """Resolve an existing asset by id or provider+external_id (creating globally if new)."""
    if asset_id is not None:
        with stage("asset_lookup"):
            asset = await crud.asset.get(db, id=asset_id)
        if not asset:
            raise LedgerError(404, "Asset not found", "asset_not_found")
        return asset, False

    if provider is None or not external_id:
        raise LedgerError(
            422,
            "Provide asset_id or provider+external_id",
            "asset_identity_missing",
            stage="validation",
        )
    with stage("rate_limit"):
        await enforce_investment_rate_limit(f"user:{user.id}:resolve-asset", 1.0)
    with stage("asset_resolution"):
        if provider.value == "yahoo":
            resolved = await AssetResolverService.resolve_from_yahoo(external_id)
        else:
            resolved = await AssetResolverService.resolve_from_coingecko(external_id)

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


@dataclass(frozen=True)
class _PreparedWrite:
    fingerprint: str
    account: models.Account


async def _check_idempotency_and_account(
    db: AsyncSession,
    user: models.User,
    *,
    payload: object,
    account_id: int,
    affects_cash_balance: bool,
    idempotency_key: str,
    stage: Stage,
) -> models.InvestmentTransaction | _PreparedWrite:
    """Check idempotency key and, if not a replay, validate account ownership & cash currency."""
    fingerprint = request_fingerprint(payload)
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
        account = await crud.account.get_by_id(db, id=account_id, owner_id=user.id)
    if not account:
        raise LedgerError(404, "Account not found", "account_not_found")
    if affects_cash_balance:
        cash_balance_currency(user)
    return _PreparedWrite(fingerprint=fingerprint, account=account)


async def record_transaction(
    db: AsyncSession,
    user: models.User,
    transaction_in: InvestmentTransactionCreate,
    *,
    idempotency_key: str,
    stage: Stage = no_stage,
    on_asset: OnAsset = no_asset,
) -> models.InvestmentTransaction:
    """Record a buy, sell, dividend, split or transfer on one of the user's holdings."""
    checked = await _check_idempotency_and_account(
        db,
        user,
        payload=transaction_in,
        account_id=transaction_in.account_id,
        affects_cash_balance=transaction_in.affects_cash_balance,
        idempotency_key=idempotency_key,
        stage=stage,
    )
    if isinstance(checked, models.InvestmentTransaction):
        return checked
    fingerprint, account = checked.fingerprint, checked.account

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
        update=server_fx_fields(holding.asset.currency, rate)
    )
    transaction, _recovered = await _write_and_apply(
        db,
        user,
        holding=holding,
        transaction_in=transaction_in,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        rate=rate,
        stage=stage,
    )
    return transaction


async def _write_and_apply(
    db: AsyncSession,
    user: models.User,
    *,
    holding: models.Holding,
    transaction_in: InvestmentTransactionCreate,
    idempotency_key: str,
    fingerprint: str,
    rate: Decimal,
    stage: Stage,
) -> tuple[models.InvestmentTransaction, bool]:
    """Write the ledger row, apply it to the holding and cash, and commit."""
    existing_transactions, before = await load_backed_ledger(
        db, holding, rate=rate, stage=stage
    )
    with stage("transaction_validation"):
        candidate = LedgerEntry.from_create(transaction_in)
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

    delta = cash_effect(transaction, user, fallback_rate=rate)
    await apply_ledger_change(
        db,
        holding,
        before=before,
        after=[*existing_transactions, transaction],
        rate=rate,
        cash_delta=delta,
        stage=stage,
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
        # Defer Account recalculation until after snapshot locks in apply_ledger_change.
        holding = await crud.holding.create_with_owner(
            db,
            obj_in=holding_in,
            owner_id=user.id,
            asset_currency=asset.currency,
            usd_mxn_rate=rate,
            commit=False,
            recalculate_account=False,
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
    stage: Stage = no_stage,
    on_asset: OnAsset = no_asset,
) -> WithAssetResult:
    """Record a transaction, creating the asset and the holding when needed."""
    checked = await _check_idempotency_and_account(
        db,
        user,
        payload=transaction_in,
        account_id=transaction_in.account_id,
        affects_cash_balance=transaction_in.affects_cash_balance,
        idempotency_key=idempotency_key,
        stage=stage,
    )
    if isinstance(checked, models.InvestmentTransaction):
        holding = await crud.holding.get(db, id=checked.holding_id)
        return WithAssetResult(checked, False, False, holding.asset_id, holding.id)
    fingerprint, account = checked.fingerprint, checked.account

    asset, asset_created = await resolve_or_create_asset(
        db,
        user,
        asset_id=transaction_in.asset_id,
        provider=transaction_in.provider,
        external_id=transaction_in.external_id,
        stage=stage,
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
        **server_fx_fields(asset.currency, rate),
    )

    transaction, recovered = await _write_and_apply(
        db,
        user,
        holding=holding,
        transaction_in=tx_in,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        rate=rate,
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
    """The user's transaction and its holding, locked for a ledger change.

    Re-fetches ``transaction`` with ``populate_existing=True`` after acquiring
    the holding row lock so concurrent edits or deletes are never read stale.
    """
    initial = await crud.investment_transaction.get_by_id_and_owner(
        db, transaction_id=transaction_id, owner_id=user.id
    )
    if initial is None:
        raise LedgerError(404, "Transaction not found", "transaction_not_found")
    holding = await crud.holding.get_for_update_by_owner(
        db, holding_id=initial.holding_id, owner_id=user.id
    )
    if holding is None:
        raise LedgerError(404, "Holding not found", "holding_not_found")
    transaction = await crud.investment_transaction.get_with_asset(
        db, transaction_id=transaction_id, owner_id=user.id, populate_existing=True
    )
    if transaction is None:
        raise LedgerError(404, "Transaction not found", "transaction_not_found")
    return transaction, holding


async def update_transaction(
    db: AsyncSession,
    user: models.User,
    transaction_id: int,
    changes: InvestmentTransactionEdit,
    *,
    stage: Stage = no_stage,
) -> models.InvestmentTransaction:
    """Edit a transaction and rebuild its holding from the corrected ledger."""
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    with stage("row_lock"):
        transaction, holding = await _locked_transaction(db, user, transaction_id)
    transactions, before = await load_backed_ledger(db, holding, rate=rate, stage=stage)
    old_delta = cash_effect(transaction, user, fallback_rate=rate)

    data = changes.dict(exclude_unset=True)
    for field in ("quantity", "price_per_unit", "fees", "executed_at", "notes"):
        if field in data and (data[field] is not None or field == "notes"):
            setattr(transaction, field, data[field])
    if data.get("affects_cash_balance") is not None:
        transaction.affects_cash_balance = data["affects_cash_balance"]
    if transaction.affects_cash_balance and transaction.transaction_type not in (
        TransactionType.BUY,
        TransactionType.SELL,
    ):
        raise LedgerError(
            422,
            "Cash balance can only be updated for buy or sell transactions",
            "cash_balance_type",
        )
    transaction.total_amount = compute_total_amount(
        transaction.transaction_type,
        transaction.quantity,
        transaction.price_per_unit,
        transaction.fees,
    )
    if transaction.total_amount < 0:
        raise LedgerError(
            422, "Disposal fees cannot exceed gross proceeds", "invalid_total_amount"
        )
    if transaction.total_amount > MAX_TOTAL:
        raise LedgerError(422, "Transaction total is too large", "invalid_total_amount")
    transaction.updated_at = datetime.now(timezone.utc)
    db.add(transaction)

    net_delta = cash_effect(transaction, user, fallback_rate=rate) - old_delta

    await apply_ledger_change(
        db,
        holding,
        before=before,
        after=transactions,
        rate=rate,
        cash_delta=net_delta,
        stage=stage,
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
    stage: Stage = no_stage,
) -> models.InvestmentTransaction:
    """Delete a transaction, rebuild its holding and give back the cash it moved."""
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    with stage("row_lock"):
        transaction, holding = await _locked_transaction(db, user, transaction_id)
    transactions, before = await load_backed_ledger(db, holding, rate=rate, stage=stage)
    remaining = [t for t in transactions if t.id != transaction.id]
    delta = -cash_effect(transaction, user, fallback_rate=rate)

    await apply_ledger_change(
        db,
        holding,
        before=before,
        after=remaining,
        rate=rate,
        cash_delta=delta,
        stage=stage,
    )
    with stage("database_write"):
        await db.delete(transaction)
    with stage("commit"):
        await db.commit()
    await invalidate_user_cache(user.id)
    return transaction
