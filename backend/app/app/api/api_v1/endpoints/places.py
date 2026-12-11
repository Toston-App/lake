from datetime import date
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app import models, schemas
from app.api import deps
from app.core.config import settings
from app.services import catalog as catalog_service
from app.services import place_analytics as place_analytics_service
from app.services import place_classifier as place_classifier_service
from app.services.rate_limits import RateLimitedError, enforce_rate_limit
from app.utilities.wide_events import enrich_event, timed

router = APIRouter()


@router.get("", response_model=list[schemas.Place])
async def read_places(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    skip: int = 0,
    limit: int = 200,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Retrieve places.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        query={"type": "list_places", "skip": skip, "limit": limit},
    )

    places = await catalog_service.list_places(db, current_user, skip=skip, limit=limit)

    enrich_event(
        request, database={"operation": "list_places", "results_count": len(places)}
    )
    return places


@router.get("/analytics", response_model=schemas.PlacesAnalyticsResponse)
async def read_places_analytics(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    start_date: date | None = Query(
        None, description="Inclusive start date (YYYY-MM-DD)"
    ),
    end_date: date | None = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    account_id: int | None = Query(None, description="Optional account filter"),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Retrieve aggregated spending, frequency, channel split, and timeline analytics across places.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        query={
            "type": "places_analytics",
            "start_date": str(start_date) if start_date else None,
            "end_date": str(end_date) if end_date else None,
            "account_id": account_id,
        },
    )

    with timed() as t:
        result = await place_analytics_service.get_places_analytics(
            db,
            current_user,
            start_date=start_date,
            end_date=end_date,
            account_id=account_id,
        )

    enrich_event(
        request,
        database={
            "operation": "places_analytics",
            "duration_ms": t.ms,
            "results_count": len(result.places),
        },
    )
    return result



@router.get(
    "/unassigned-analytics",
    response_model=schemas.UnassignedExpensesAnalyticsResponse,
)
async def read_unassigned_expenses_analytics(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    start_date: date | None = Query(
        None, description="Inclusive start date (YYYY-MM-DD)"
    ),
    end_date: date | None = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    account_id: int | None = Query(None, description="Optional account filter"),
    limit: int = Query(100, ge=1, le=500, description="Max expenses to return"),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Retrieve breakdown and list of expenses that have no site/place assigned.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        query={
            "type": "unassigned_places_analytics",
            "start_date": str(start_date) if start_date else None,
            "end_date": str(end_date) if end_date else None,
            "account_id": account_id,
            "limit": limit,
        },
    )

    with timed() as t:
        result = await place_analytics_service.get_unassigned_expenses_analytics(
            db,
            current_user,
            start_date=start_date,
            end_date=end_date,
            account_id=account_id,
            limit=limit,
        )

    enrich_event(
        request,
        database={
            "operation": "unassigned_places_analytics",
            "duration_ms": t.ms,
            "results_count": len(result.transactions),
        },
    )
    return result


@router.post("/classify", response_model=schemas.PlaceClassificationResult)
async def classify_place(
    *,
    request: Request,
    payload: schemas.PlaceClassifyRequest,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Automatically classify a place name as online or physical and resolve its brand domain/favicon.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={"type": "classify_place"},
    )
    limiter_up = True
    if payload.use_ai:
        limiter_up = await enforce_rate_limit(
            f"place_classify:{current_user.id}",
            settings.PLACE_CLASSIFY_RATE_LIMIT_PER_HOUR,
            fail_open=True,
        )
        if not limiter_up:
            enrich_event(request, operation={"ai_skipped": "rate_limiter_down"})
    with timed() as t:
        result = await place_classifier_service.classify_place_name(
            payload.name, use_ai=payload.use_ai and limiter_up
        )
    enrich_event(
        request,
        operation={
            "type": "classify_place",
            "duration_ms": t.ms,
            "status": result.status,
            "source": result.source,
        },
    )
    return result


@router.get("/classify-all/access", response_model=schemas.PlaceClassificationAccess)
async def read_place_classification_access(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Return whether the user can run a bulk place-classification scan now
    (paid tiers are unlimited; free users get 1 scan every 2 months).
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={"type": "place_classification_access"},
    )
    return await place_classifier_service.get_scan_access(db, current_user)


@router.post("/classify-all", response_model=schemas.PlaceClassifyAllResponse)
async def classify_all_places(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    payload: schemas.PlaceClassifyAllRequest | None = Body(default=None),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Check all registered places for the current user to classify online vs physical and fetch logos.
    Paid plans scan without limit. Free users get one scan every 2 months (402 during cooldown).
    Set `apply_confident=true` to persist confident matches immediately, or leave `false` to preview
    changes and let the user decide on uncertain places before calling `/bulk-update`.
    """
    opts = payload or schemas.PlaceClassifyAllRequest()
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={
            "type": "classify_all_places",
            "apply_confident": opts.apply_confident,
        },
    )
    # Access first: a free user in cooldown gets 402, not 429.
    unlimited = await place_classifier_service.check_scan_access(db, current_user)
    limiter_up = await enforce_rate_limit(
        f"place_classify_all:{current_user.id}",
        settings.PLACE_CLASSIFY_ALL_RATE_LIMIT_PER_HOUR,
        fail_open=True,
    )
    if opts.use_ai and not limiter_up:
        enrich_event(request, operation={"ai_skipped": "rate_limiter_down"})
    with timed() as t:
        result = await place_classifier_service.classify_all_user_places(
            db,
            current_user,
            apply_confident=opts.apply_confident,
            use_ai=opts.use_ai and limiter_up,
            unlimited=unlimited,
        )
    enrich_event(
        request,
        operation={
            "type": "classify_all_places",
            "duration_ms": t.ms,
            "total": result.total,
            "detected": result.detected_count,
            "unknown": result.unknown_count,
            "applied": result.applied_count,
            "scans_remaining": result.scans_remaining,
        },
    )
    return result


@router.post("/bulk-update", response_model=schemas.PlaceBulkUpdateResponse)
async def bulk_update_places(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    payload: schemas.PlaceBulkUpdateRequest,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Apply reviewed online/physical classifications and brand domains/logos in bulk.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={"type": "bulk_update_places", "count": len(payload.updates)},
    )
    return await place_classifier_service.bulk_update_places(
        db, current_user, payload.updates
    )


@router.post("", response_model=schemas.Place)
async def create_place(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    place_in: schemas.PlaceCreate,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Create new place. If `is_online` is omitted, automatically detects whether it is online or physical
    and resolves a brand domain/favicon when recognized.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={"type": "create_place"},
    )

    use_ai = False
    if place_in.is_online is None:
        try:
            use_ai = await enforce_rate_limit(
                f"place_classify:{current_user.id}",
                settings.PLACE_CLASSIFY_RATE_LIMIT_PER_HOUR,
                fail_open=True,
            )
        except RateLimitedError:
            use_ai = False

    place = await catalog_service.create_place(
        db, current_user, place_in, use_ai=use_ai
    )

    enrich_event(request, database={"operation": "create_place", "id": place.id})
    return place


@router.get("/{id}/analytics", response_model=schemas.PlaceDetailAnalyticsResponse)
async def read_place_analytics(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    id: int,
    start_date: date | None = Query(
        None, description="Inclusive start date (YYYY-MM-DD)"
    ),
    end_date: date | None = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    account_id: int | None = Query(None, description="Optional account filter"),
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Retrieve detailed spending analytics, category/account breakdowns, day-of-week habits,
    timeline, and recent transactions for a single place.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        query={
            "type": "place_detail_analytics",
            "place_id": id,
            "start_date": str(start_date) if start_date else None,
            "end_date": str(end_date) if end_date else None,
            "account_id": account_id,
        },
    )

    with timed() as t:
        result = await place_analytics_service.get_place_detail_analytics(
            db,
            current_user,
            id,
            start_date=start_date,
            end_date=end_date,
            account_id=account_id,
        )

    enrich_event(
        request,
        database={
            "operation": "place_detail_analytics",
            "duration_ms": t.ms,
            "place_id": id,
        },
    )
    return result


@router.get("/{id}", response_model=schemas.Place)
async def read_place(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    id: int,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Get place by ID.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        query={"type": "get_place_by_id", "place_id": id},
    )

    return await catalog_service.get_place(db, current_user, id)


@router.put("/{id}", response_model=schemas.Place)
async def update_place(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    id: int,
    place_in: schemas.PlaceUpdate,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Update a place.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={"type": "update_place", "place_id": id},
    )

    return await catalog_service.update_place(db, current_user, id, place_in)


@router.delete("/{id}", response_model=schemas.DeletionResponse)
async def delete_place(
    *,
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    id: int,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Delete a place.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        operation={"type": "delete_place", "place_id": id},
    )

    await catalog_service.delete_place(db, current_user, id)
    return schemas.DeletionResponse(message=f"Place {id} deleted")
