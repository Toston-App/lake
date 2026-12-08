"""
Holdings management endpoints for the Investment Dashboard.
"""

from datetime import date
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
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.api import deps
from app.models.asset import AssetClass, Currency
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
from app.services import holding_ledger, price_history
from app.services import investments as investment_service
from app.services.errors import ServiceError
from app.services.ledger_math import convert_amount
from app.services.portfolio_performance import period_start
from app.services.portfolio_snapshot import portfolio_today
from app.utilities.investment_telemetry import (
    add_investment_context,
    complete_investment_event,
    fail_investment_event,
    investment_stage,
)

router = APIRouter()


async def _get_holding_for_user(
    db: AsyncSession,
    holding_id: int,
    current_user: models.User,
) -> models.Holding | None:
    owner_id = None if crud.user.is_superuser(current_user) else current_user.id
    return await crud.holding.get_with_asset(
        db, holding_id=holding_id, owner_id=owner_id
    )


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
    add_investment_context(
        request,
        account_id=holding_in.account_id,
        asset_id=holding_in.asset_id,
        provider=holding_in.provider,
    )
    try:
        holding = await holding_ledger.create_holding(
            db,
            current_user,
            holding_in,
            stage=lambda name: investment_stage(request, name),
            on_asset=lambda asset: add_investment_context(
                request, asset_id=asset.id, symbol=asset.symbol
            ),
        )
    except ServiceError as exc:
        fail_investment_event(
            request, reason=exc.reason, stage=getattr(exc, "stage", None)
        )
        raise
    add_investment_context(request, holding_id=holding.id)
    price_history.schedule_new_asset_sync(
        holding.asset_id, background_tasks=background_tasks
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
        holding = await _get_holding_for_user(db, holding_id, current_user)
    if not holding:
        fail_investment_event(request, reason="holding_not_found")
        raise HTTPException(status_code=404, detail="Holding not found")

    asset = holding.asset
    latest_price = await crud.asset_price.get_latest_by_asset(db, asset_id=asset.id)
    result = investment_service.holding_with_asset(holding, latest_price)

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
        holding = await _get_holding_for_user(db, holding_id, current_user)
        if not holding:
            fail_investment_event(request, reason="holding_not_found")
            raise HTTPException(status_code=404, detail="Holding not found")
        asset = holding.asset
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
                rate = await investment_service.usd_mxn_rate()
            avg_cost = convert_amount(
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
    try:
        holding = await holding_ledger.update_holding(
            db,
            current_user,
            holding_id,
            holding_in,
            stage=lambda name: investment_stage(request, name),
            on_holding=lambda h: add_investment_context(
                request, account_id=h.account_id, asset_id=h.asset_id
            ),
        )
    except ServiceError as exc:
        fail_investment_event(
            request, reason=exc.reason, stage=getattr(exc, "stage", None)
        )
        raise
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
    try:
        symbol, deleted_transactions = await holding_ledger.delete_holding(
            db,
            current_user,
            holding_id,
            stage=lambda name: investment_stage(request, name),
            on_holding=lambda h: add_investment_context(
                request,
                account_id=h.account_id,
                asset_id=h.asset_id,
                symbol=h.asset.symbol,
            ),
        )
    except ServiceError as exc:
        fail_investment_event(
            request, reason=exc.reason, stage=getattr(exc, "stage", None)
        )
        raise

    complete_investment_event(request, result_count=deleted_transactions)
    return HoldingDeletionResponse(message=f"Holding for {symbol} deleted")
