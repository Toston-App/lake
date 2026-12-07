"""
Holdings management endpoints for the Investment Dashboard.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.api import deps
from app.models.asset import ASSET_TYPE_TO_CLASS, AssetClass, Currency
from app.schemas.asset import AssetCreate
from app.schemas.holding import (
    Holding,
    HoldingCreate,
    HoldingDeletionResponse,
    HoldingPriceHistory,
    HoldingPricePoint,
    HoldingUpdate,
    HoldingWithAsset,
)
from app.schemas.portfolio import PerformancePeriod
from app.services import investment_ledger as ledger
from app.services import investments as investment_service
from app.services import price_history
from app.services.asset_resolver import AssetResolverService
from app.services.currency_converter import CurrencyConverter, CurrencyRateUnavailable
from app.services.errors import ServiceError
from app.services.investment_rate_limiter import enforce_investment_rate_limit
from app.services.portfolio_performance import period_start
from app.services.portfolio_snapshot import portfolio_today
from app.utilities.investment_telemetry import (
    add_investment_context,
    complete_investment_event,
    fail_investment_event,
    investment_stage,
)
from app.utilities.redis import invalidate_user_cache

router = APIRouter()


async def _trusted_usd_mxn_rate() -> Decimal:
    try:
        return await CurrencyConverter.get_usd_to_mxn_rate()
    except CurrencyRateUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="A current USD/MXN rate is unavailable"
        ) from exc


@router.get("", response_model=list[HoldingWithAsset])
async def list_holdings(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    account_id: int | None = Query(None, ge=1, description="Filter by account"),
    asset_class: AssetClass | None = Query(None, description="Filter by asset class"),
    currency: Currency | None = Query(None, description="Filter by asset currency"),
) -> Any:
    """
    List all holdings for the current user.

    Optional filters:
    - account_id: Filter by specific account
    - asset_class: Filter by EQUITIES, FIXED_INCOME, CRYPTO, or FUNDS
    - currency: Filter by USD or MXN exposure
    """
    if account_id is not None:
        add_investment_context(request, account_id=account_id)
        # Validate account ownership
        with investment_stage(request, "ownership_check"):
            account = await crud.account.get_by_id(
                db, id=account_id, owner_id=current_user.id
            )
        if not account:
            fail_investment_event(request, reason="account_not_found")
            raise HTTPException(status_code=404, detail="Account not found")
        with investment_stage(request, "database_query"):
            holdings = await crud.holding.get_by_account(
                db,
                account_id=account_id,
                owner_id=current_user.id,
                skip=skip,
                limit=limit,
            )
    else:
        with investment_stage(request, "database_query"):
            holdings = await crud.holding.get_filtered(
                db,
                owner_id=current_user.id,
                asset_class=asset_class,
                currency=currency,
                skip=skip,
                limit=limit,
            )

    result = await investment_service.holdings_with_assets(db, holdings)

    complete_investment_event(request, result_count=len(result))
    return result


@router.post("", response_model=Holding)
async def create_holding(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    holding_in: HoldingCreate,
    background_tasks: BackgroundTasks,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Create a new holding.

    If a holding already exists for this asset in the account, use PUT to update it.
    """
    # Verify account belongs to user
    add_investment_context(
        request,
        account_id=holding_in.account_id,
        asset_id=holding_in.asset_id,
        provider=holding_in.provider,
    )
    with investment_stage(request, "ownership_check"):
        account = await crud.account.get_by_id(
            db, id=holding_in.account_id, owner_id=current_user.id
        )
    if not account:
        fail_investment_event(request, reason="account_not_found")
        raise HTTPException(status_code=404, detail="Account not found")

    if holding_in.quantity <= 0:
        fail_investment_event(
            request, reason="initial_quantity_not_positive", stage="validation"
        )
        raise HTTPException(
            status_code=422, detail="Initial holding quantity must be positive"
        )

    # Resolve asset from existing ID or external identifier
    if holding_in.asset_id is not None:
        with investment_stage(request, "asset_lookup"):
            asset = await crud.asset.get(db, id=holding_in.asset_id)
        if not asset:
            fail_investment_event(request, reason="asset_not_found")
            raise HTTPException(status_code=404, detail="Asset not found")
    else:
        if not holding_in.provider or not holding_in.external_id:
            fail_investment_event(
                request, reason="asset_identity_missing", stage="validation"
            )
            raise HTTPException(
                status_code=422,
                detail="Provide asset_id or provider+external_id",
            )

        with investment_stage(request, "rate_limit"):
            await enforce_investment_rate_limit(
                f"user:{current_user.id}:resolve-asset", 1.0
            )
        with investment_stage(request, "asset_resolution"):
            if holding_in.provider.value == "yahoo":
                resolved_asset = await AssetResolverService.resolve_from_yahoo(
                    holding_in.external_id
                )
            else:
                resolved_asset = await AssetResolverService.resolve_from_coingecko(
                    holding_in.external_id
                )
        add_investment_context(request, symbol=resolved_asset.symbol)

        if resolved_asset.coingecko_id:
            existing_asset = await crud.asset.get_by_coingecko_id(
                db, coingecko_id=resolved_asset.coingecko_id
            )
            if existing_asset is None and await crud.asset.get_by_symbol(
                db, symbol=resolved_asset.symbol
            ):
                raise HTTPException(
                    status_code=409,
                    detail="External asset symbol conflicts with an existing global asset",
                )
        else:
            existing_asset = await crud.asset.get_by_symbol(
                db, symbol=resolved_asset.symbol
            )
        if existing_asset:
            if (
                existing_asset.asset_type != resolved_asset.asset_type
                or existing_asset.market != resolved_asset.market
                or existing_asset.currency != resolved_asset.currency
            ):
                raise HTTPException(
                    status_code=409,
                    detail="External asset conflicts with an existing global asset",
                )
            asset = existing_asset
        else:
            asset_in = AssetCreate(
                symbol=resolved_asset.symbol,
                name=resolved_asset.name,
                asset_type=resolved_asset.asset_type,
                asset_class=ASSET_TYPE_TO_CLASS.get(resolved_asset.asset_type),
                currency=resolved_asset.currency,
                market=resolved_asset.market,
                country=resolved_asset.country,
                coingecko_id=resolved_asset.coingecko_id,
            )
            try:
                asset = await crud.asset.create(db, obj_in=asset_in, commit=False)
            except IntegrityError:
                await db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail="Asset was concurrently created; retry the request",
                )

    if not asset.is_active:
        fail_investment_event(request, reason="asset_inactive", stage="validation")
        raise HTTPException(status_code=409, detail="Asset is inactive")

    holding_in.asset_id = asset.id
    add_investment_context(request, asset_id=asset.id, symbol=asset.symbol)
    usd_mxn_rate = await _trusted_usd_mxn_rate()

    # Check if holding already exists in this account
    existing = await crud.holding.get_by_account_and_asset(
        db,
        account_id=account.id,
        asset_id=asset.id,
        owner_id=current_user.id,
    )
    if existing:
        fail_investment_event(
            request, reason="holding_already_exists", stage="identity_check"
        )
        raise HTTPException(
            status_code=409,
            detail=f"You already have a holding for {asset.symbol} in this account.",
        )

    try:
        holding = await crud.holding.create_with_owner(
            db,
            obj_in=holding_in,
            owner_id=current_user.id,
            asset_currency=asset.currency,
            usd_mxn_rate=usd_mxn_rate,
            commit=False,
        )
    except IntegrityError:
        await db.rollback()
        fail_investment_event(
            request, reason="holding_identity_conflict", stage="database_write"
        )
        raise HTTPException(
            status_code=409,
            detail="A holding for this asset already exists in the account",
        )
    # The position is ledger-backed from the start: an opening transfer in.
    with investment_stage(request, "ledger_write"):
        await ledger.ensure_ledger_backed(db, holding, [], rate=usd_mxn_rate)
    # Value against the latest cached price when available so the new holding
    # immediately reflects market value rather than cost basis.
    latest_price = await crud.asset_price.get_latest_by_asset(db, asset_id=asset.id)
    if latest_price is not None:
        await crud.holding.update_holding_value(
            db,
            holding=holding,
            current_price=latest_price.price,
            price_usd=latest_price.price_usd,
            price_mxn=latest_price.price_mxn,
            commit=False,
        )
        await crud.account.recalculate_total_investments(
            db, account_id=holding.account_id, commit=False
        )
    with investment_stage(request, "commit"):
        await db.commit()
        await db.refresh(holding)
    add_investment_context(request, holding_id=holding.id)
    background_tasks.add_task(
        price_history.sync_new_asset, asset.id, today=portfolio_today()
    )
    complete_investment_event(request, holding_created=True)
    return holding


@router.get("/{holding_id}", response_model=HoldingWithAsset)
async def get_holding(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    holding_id: int = Path(..., ge=1),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Get a specific holding by ID.
    """
    add_investment_context(request, holding_id=holding_id)
    with investment_stage(request, "database_query"):
        if crud.user.is_superuser(current_user):
            holding = await crud.holding.get(db, id=holding_id)
        else:
            holding = await crud.holding.get_by_id_and_owner(
                db, holding_id=holding_id, owner_id=current_user.id
            )
    if not holding:
        fail_investment_event(request, reason="holding_not_found")
        raise HTTPException(status_code=404, detail="Holding not found")

    asset = await crud.asset.get(db, id=holding.asset_id)
    latest_price = await crud.asset_price.get_latest_by_asset(db, asset_id=asset.id)

    result = HoldingWithAsset(
        id=holding.id,
        owner_id=holding.owner_id,
        account_id=holding.account_id,
        asset_id=holding.asset_id,
        quantity=holding.quantity,
        avg_cost_basis=holding.avg_cost_basis,
        cost_currency=holding.cost_currency,
        total_invested=holding.total_invested,
        current_value=holding.current_value,
        current_value_mxn=holding.current_value_mxn,
        current_value_usd=holding.current_value_usd,
        unrealized_gain_loss=holding.unrealized_gain_loss,
        unrealized_gain_loss_pct=holding.unrealized_gain_loss_pct,
        symbol=asset.symbol,
        asset_name=asset.name,
        asset_class=asset.asset_class,
        asset_type=asset.asset_type,
        asset_currency=asset.currency,
        market=asset.market,
        sector=asset.sector,
        country=asset.country,
    )

    if latest_price:
        result.current_price = latest_price.price
        result.price_change = latest_price.change
        result.price_change_percent = latest_price.change_percent

    add_investment_context(
        request,
        account_id=holding.account_id,
        asset_id=holding.asset_id,
        symbol=asset.symbol,
    )
    complete_investment_event(request, price_available=latest_price is not None)
    return result


@router.get("/{holding_id}/history", response_model=HoldingPriceHistory)
async def get_holding_history(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    holding_id: int = Path(..., ge=1),
    period: PerformancePeriod = Query(PerformancePeriod.ONE_YEAR),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    The holding's asset closing prices over a period, ending at its latest
    price, with the holding's average cost per unit to compare against.

    Closes are split-adjusted, and so is the average cost (it is per unit held
    now). One point per day for the last year, one per week before that.
    """
    add_investment_context(request, holding_id=holding_id)
    with investment_stage(request, "database_query"):
        if crud.user.is_superuser(current_user):
            holding = await crud.holding.get(db, id=holding_id)
        else:
            holding = await crud.holding.get_by_id_and_owner(
                db, holding_id=holding_id, owner_id=current_user.id
            )
        if not holding:
            fail_investment_event(request, reason="holding_not_found")
            raise HTTPException(status_code=404, detail="Holding not found")
        asset = await crud.asset.get(db, id=holding.asset_id)
        add_investment_context(request, asset_id=asset.id, symbol=asset.symbol)
        has_history = bool(await price_history.first_close_days(db, [asset.id]))
        start = period_start(period, portfolio_today())
        closes = (await price_history.closes_by_asset(db, [asset.id], since=start)).get(
            asset.id, []
        )
        latest = await crud.asset_price.get_latest_by_asset(db, asset_id=asset.id)

    if has_history:
        history = "available"
    elif asset.market in price_history.HISTORY_MARKETS:
        history = "pending"
    else:
        history = "unsupported"

    points: list[tuple[date, Decimal]] = []
    if has_history:
        today = portfolio_today()
        points = [
            (day, close)
            for day, close in closes
            if (start is None or day >= start) and day < today
        ]
        if latest is not None:
            points.append((today, latest.price))
        points = price_history.thin_closes(points)

    avg_cost = None
    converted = holding.cost_currency != asset.currency
    if holding.quantity > 0:
        avg_cost = holding.avg_cost_basis
        if converted:
            with investment_stage(request, "fx_lookup"):
                rate = await _trusted_usd_mxn_rate()
            avg_cost = ledger.convert_amount(
                avg_cost,
                from_currency=holding.cost_currency,
                to_currency=asset.currency,
                usd_mxn_rate=rate,
            )

    change = change_pct = None
    if len(points) >= 2:
        first, last = points[0][1], points[-1][1]
        change = last - first
        change_pct = change / first * 100 if first > 0 else Decimal("0")

    complete_investment_event(request, result_count=len(points))
    return HoldingPriceHistory(
        holding_id=holding.id,
        period=period,
        currency=asset.currency,
        history=history,
        avg_cost=round(avg_cost, 4) if avg_cost is not None else None,
        avg_cost_converted=converted,
        change=round(change, 4) if change is not None else None,
        change_pct=round(change_pct, 2) if change_pct is not None else None,
        points=[
            HoldingPricePoint(date=day, price=round(price, 4)) for day, price in points
        ],
    )


@router.put("/{holding_id}", response_model=Holding)
async def update_holding(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    holding_id: int = Path(..., ge=1),
    holding_in: HoldingUpdate,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Update a holding's quantity, average cost or cost currency.

    A quantity, cost or cost-currency edit rewrites the holding's opening
    position so that its transactions replay to the new position; they stay as
    recorded, and stored history is rewritten to match. Refused (409) when the
    transactions alone already hold more than the new quantity or leave
    unaccounted cost without an opening position. For buys and sells, use the
    transactions endpoint instead.
    """
    add_investment_context(request, holding_id=holding_id)
    with investment_stage(request, "fx_lookup"):
        usd_mxn_rate = await _trusted_usd_mxn_rate()
    owner_id = None if crud.user.is_superuser(current_user) else current_user.id
    if owner_id is None:
        existing_holding = await crud.holding.get(db, id=holding_id)
        owner_id = existing_holding.owner_id if existing_holding else None
    holding = (
        await crud.holding.get_for_update_by_owner(
            db, holding_id=holding_id, owner_id=owner_id
        )
        if owner_id is not None
        else None
    )
    if not holding:
        fail_investment_event(request, reason="holding_not_found", stage="row_lock")
        raise HTTPException(status_code=404, detail="Holding not found")
    add_investment_context(
        request,
        account_id=holding.account_id,
        asset_id=holding.asset_id,
    )

    if holding_in.quantity is not None and holding_in.quantity <= 0:
        fail_investment_event(
            request, reason="quantity_not_positive", stage="validation"
        )
        raise HTTPException(
            status_code=422,
            detail="Quantity must be positive; delete the holding to remove it",
        )

    if (
        holding_in.quantity is not None
        or holding_in.avg_cost_basis is not None
        or holding_in.cost_currency is not None
    ):
        target_cost_currency = holding_in.cost_currency or holding.cost_currency
        target_quantity = (
            holding.quantity if holding_in.quantity is None else holding_in.quantity
        )
        if holding_in.avg_cost_basis is not None:
            target_avg_cost = holding_in.avg_cost_basis
        elif target_cost_currency != holding.cost_currency:
            target_avg_cost = ledger.convert_amount(
                holding.avg_cost_basis,
                from_currency=holding.cost_currency,
                to_currency=target_cost_currency,
                usd_mxn_rate=usd_mxn_rate,
            )
        else:
            target_avg_cost = holding.avg_cost_basis
        try:
            await ledger.set_position(
                db,
                holding,
                quantity=target_quantity,
                avg_cost_basis=target_avg_cost,
                cost_currency=target_cost_currency,
                rate=usd_mxn_rate,
                stage=lambda name: investment_stage(request, name),
            )
        except ServiceError as exc:
            fail_investment_event(
                request, reason=exc.reason, stage=getattr(exc, "stage", None)
            )
            raise
    holding.updated_at = datetime.now(timezone.utc)
    db.add(holding)
    with investment_stage(request, "commit"):
        await db.commit()
        await db.refresh(holding)
    await invalidate_user_cache(holding.owner_id)
    complete_investment_event(request)

    return holding


@router.delete("/{holding_id}", response_model=HoldingDeletionResponse)
async def delete_holding(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    holding_id: int = Path(..., ge=1),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Delete a holding and all its transactions.

    Cash moved by those transactions is given back, and the holding is
    removed from the stored portfolio history.
    """
    add_investment_context(request, holding_id=holding_id)
    with investment_stage(request, "fx_lookup"):
        usd_mxn_rate = await _trusted_usd_mxn_rate()
    owner_id = None if crud.user.is_superuser(current_user) else current_user.id
    if owner_id is None:
        existing_holding = await crud.holding.get(db, id=holding_id)
        owner_id = existing_holding.owner_id if existing_holding else None
    holding = (
        await crud.holding.get_for_update_by_owner(
            db, holding_id=holding_id, owner_id=owner_id
        )
        if owner_id is not None
        else None
    )
    if not holding:
        fail_investment_event(request, reason="holding_not_found", stage="row_lock")
        raise HTTPException(status_code=404, detail="Holding not found")

    asset = await crud.asset.get(db, id=holding.asset_id)
    account_id = holding.account_id
    holding_owner_id = holding.owner_id

    add_investment_context(
        request,
        account_id=account_id,
        asset_id=holding.asset_id,
        symbol=asset.symbol,
    )
    with investment_stage(request, "database_write"):
        deleted_transactions = await ledger.delete_holding_ledger(
            db, holding, rate=usd_mxn_rate
        )
        await crud.holding.remove_with_commit(db, id=holding_id, commit=False)

        # Recalculate account total_investments after deletion
        await crud.account.recalculate_total_investments(
            db, account_id=account_id, commit=False
        )
    with investment_stage(request, "commit"):
        await db.commit()
    await invalidate_user_cache(holding_owner_id)

    complete_investment_event(request, result_count=deleted_transactions)

    return HoldingDeletionResponse(message=f"Holding for {asset.symbol} deleted")
