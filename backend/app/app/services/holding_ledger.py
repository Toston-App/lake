"""Holding-level ledger mutations: create, edit position, and delete holdings.

Owns FX lookup, row locking, DB transaction commit, account total
recalculation, and cache invalidation so ``endpoints/holdings.py`` stays a
thin HTTP and telemetry adapter matching ``endpoints/investment_transactions.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.schemas.holding import HoldingCreate, HoldingUpdate
from app.services import snapshot_history
from app.services.investment_ledger import (
    OnAsset,
    Stage,
    apply_latest_price,
    apply_ledger_change,
    no_asset,
    no_stage,
    resolve_or_create_asset,
)
from app.services.investments import usd_mxn_rate
from app.services.ledger_cash import apply_cash_delta, cash_effect
from app.services.ledger_math import (
    QUANTITY_ZERO_TOLERANCE,
    HoldingBefore,
    LedgerError,
    backed_ledger_entries,
    convert_amount,
    is_opening_transaction,
    ledger_entries,
    solve_opening,
)
from app.services.ledger_openings import (
    load_backed_ledger,
    record_opening,
    redenominate_openings,
    rewrite_opening_rows,
)
from app.utilities.redis import invalidate_user_cache

OnHolding = Callable[[models.Holding], None]


def _no_holding(_holding: models.Holding) -> None:
    return None


async def _lock_holding_for_user(
    db: AsyncSession,
    holding_id: int,
    user: models.User,
    *,
    stage: Stage,
) -> models.Holding:
    owner_id = None if crud.user.is_superuser(user) else user.id
    with stage("row_lock"):
        holding = await crud.holding.get_with_asset(
            db, holding_id=holding_id, owner_id=owner_id, for_update=True
        )
    if not holding:
        raise LedgerError(
            404, "Holding not found", "holding_not_found", stage="row_lock"
        )
    return holding


async def create_holding(
    db: AsyncSession,
    user: models.User,
    holding_in: HoldingCreate,
    *,
    stage: Stage = no_stage,
    on_asset: OnAsset = no_asset,
) -> models.Holding:
    """Create a ledger-backed holding with an opening transfer-in and market valuation."""
    with stage("ownership_check"):
        account = await crud.account.get_by_id(
            db, id=holding_in.account_id, owner_id=user.id
        )
    if not account:
        raise LedgerError(404, "Account not found", "account_not_found")

    if holding_in.quantity <= 0:
        raise LedgerError(
            422,
            "Initial holding quantity must be positive",
            "initial_quantity_not_positive",
            stage="validation",
        )

    asset, _ = await resolve_or_create_asset(
        db,
        user,
        asset_id=holding_in.asset_id,
        provider=holding_in.provider,
        external_id=holding_in.external_id,
        stage=stage,
    )
    if not asset.is_active:
        raise LedgerError(409, "Asset is inactive", "asset_inactive", "validation")

    holding_payload = holding_in.copy(update={"asset_id": asset.id})
    on_asset(asset)

    with stage("fx_lookup"):
        rate = await usd_mxn_rate()

    existing = await crud.holding.get_by_account_and_asset(
        db, account_id=account.id, asset_id=asset.id, owner_id=user.id
    )
    if existing:
        raise LedgerError(
            409,
            f"You already have a holding for {asset.symbol} in this account.",
            "holding_already_exists",
            stage="identity_check",
        )

    try:
        holding = await crud.holding.create_with_owner(
            db,
            obj_in=holding_payload,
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
            "A holding for this asset already exists in the account",
            "holding_identity_conflict",
            stage="database_write",
        ) from None

    # The position is ledger-backed from the start: an opening transfer in.
    with stage("ledger_write"):
        await record_opening(
            db,
            holding,
            (holding.quantity, holding.total_invested),
            executed_at=holding.created_at or datetime.now(timezone.utc),
            rate=rate,
            asset_currency=asset.currency,
        )
    await apply_latest_price(db, holding)
    await crud.account.recalculate_total_investments(
        db, account_id=holding.account_id, commit=False
    )
    with stage("commit"):
        await db.commit()
        await db.refresh(holding)
    return holding


async def update_holding(
    db: AsyncSession,
    user: models.User,
    holding_id: int,
    holding_in: HoldingUpdate,
    *,
    stage: Stage = no_stage,
    on_holding: OnHolding = _no_holding,
) -> models.Holding:
    """Edit a holding's quantity, average cost, or cost currency, commit, and
    invalidate user cache.

    Resolves FX before acquiring the ``FOR UPDATE`` holding lock. When only
    ``cost_currency`` changes (no explicit ``avg_cost_basis`` and unchanged
    quantity), only opening rows are re-denominated at ``rate`` and dated
    transactions replay directly in the new currency using their stored
    historical FX rates.
    """
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    holding = await _lock_holding_for_user(db, holding_id, user, stage=stage)
    on_holding(holding)

    quantity = holding_in.quantity
    avg_cost_basis = holding_in.avg_cost_basis
    cost_currency = holding_in.cost_currency

    target_quantity = holding.quantity if quantity is None else quantity
    if target_quantity <= 0:
        raise LedgerError(
            422,
            "Quantity must be positive; delete the holding to remove it",
            "quantity_not_positive",
            stage="validation",
        )

    target_cost_currency = cost_currency or holding.cost_currency
    quantity_unchanged = (
        quantity is None
        or abs(target_quantity - holding.quantity) <= QUANTITY_ZERO_TOLERANCE
    )
    avg_cost_unchanged = avg_cost_basis is None or (
        target_cost_currency == holding.cost_currency
        and (
            abs(avg_cost_basis - holding.avg_cost_basis) <= QUANTITY_ZERO_TOLERANCE
            or avg_cost_basis == round(holding.avg_cost_basis, 6)
        )
    )
    if (
        target_cost_currency == holding.cost_currency
        and quantity_unchanged
        and avg_cost_unchanged
    ):
        return holding

    transactions, before = await load_backed_ledger(db, holding, rate=rate, stage=stage)
    openings = [t for t in transactions if is_opening_transaction(t)]
    others = [t for t in transactions if not is_opening_transaction(t)]

    if (
        avg_cost_basis is None
        and quantity_unchanged
        and target_cost_currency != holding.cost_currency
    ):
        holding.cost_currency = target_cost_currency
        if openings:
            with stage("database_write"):
                await redenominate_openings(
                    db,
                    holding,
                    openings,
                    from_currency=before.cost_currency,
                    rate=rate,
                )
        after = list(transactions)
    else:
        if avg_cost_basis is not None and not avg_cost_unchanged:
            target_avg_cost = avg_cost_basis
        elif target_cost_currency != holding.cost_currency:
            target_avg_cost = convert_amount(
                holding.avg_cost_basis,
                from_currency=holding.cost_currency,
                to_currency=target_cost_currency,
                usd_mxn_rate=rate,
            )
        else:
            target_avg_cost = holding.avg_cost_basis

        target_position = (target_quantity, target_quantity * target_avg_cost)
        opening = solve_opening(
            holding,
            others,
            target_position=target_position,
            cost_currency=target_cost_currency,
            rate=rate,
        )
        holding.cost_currency = target_cost_currency
        with stage("database_write"):
            after = await rewrite_opening_rows(
                db, holding, openings, others, opening, rate=rate
            )

    await apply_ledger_change(
        db, holding, before=before, after=after, rate=rate, stage=stage
    )

    holding.updated_at = datetime.now(timezone.utc)
    db.add(holding)
    with stage("commit"):
        await db.commit()
        await db.refresh(holding)
    await invalidate_user_cache(holding.owner_id)
    return holding


async def delete_holding(
    db: AsyncSession,
    user: models.User,
    holding_id: int,
    *,
    stage: Stage = no_stage,
    on_holding: OnHolding = _no_holding,
) -> tuple[str, int]:
    """Delete a holding and all its transactions in strict lock order:
    Holding → PortfolioSnapshot → Account → User.

    Returns ``(asset_symbol, deleted_transaction_count)``. Commits and
    invalidates user cache.
    """
    with stage("fx_lookup"):
        rate = await usd_mxn_rate()
    holding = await _lock_holding_for_user(db, holding_id, user, stage=stage)
    on_holding(holding)

    symbol = holding.asset.symbol
    owner_id = holding.owner_id
    account_id = holding.account_id

    with stage("database_write"):
        transactions = await crud.investment_transaction.get_all_by_holding(
            db,
            holding_id=holding.id,
            owner_id=owner_id,
            populate_existing=True,
        )
        before_entries = backed_ledger_entries(
            holding, transactions, fallback_rate=rate
        )
        before = HoldingBefore(
            entries=tuple(
                before_entries
                if before_entries is not None
                else ledger_entries(transactions)
            ),
            avg_cost_basis=holding.avg_cost_basis,
            cost_currency=holding.cost_currency,
        )
        delta = Decimal("0")
        if any(t.affects_cash_balance for t in transactions):
            owner = await crud.user.get(db, id=owner_id)
            if owner is None:
                raise LedgerError(404, "Account or user not found", "account_not_found")
            delta = -sum(
                (cash_effect(t, owner, fallback_rate=rate) for t in transactions),
                Decimal("0"),
            )

        await snapshot_history.rewrite_holding(
            db,
            holding,
            before=before,
            after=[],
            fallback_rate=rate,
            every_day=True,
        )
        for transaction in transactions:
            await db.delete(transaction)
        await db.delete(holding)
        await db.flush()

        # Lock Account once for investment totals, then Account -> User for cash.
        await crud.account.recalculate_total_investments(
            db, account_id=account_id, commit=False
        )
        if delta != 0:
            await apply_cash_delta(
                db, owner_id=owner_id, account_id=account_id, delta=delta
            )

    with stage("commit"):
        await db.commit()
    await invalidate_user_cache(owner_id)
    return symbol, len(transactions)
