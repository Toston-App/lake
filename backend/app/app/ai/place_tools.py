"""Place analytics, channel classification, and bulk-update tools shared by chat and MCP.

Handlers, confirmation previews and confirmation wording for the places feature
live here so ``dispatch``, ``previews`` and ``confirmation`` stay small.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app import models, schemas
from app.ai.results import Handler, Outcome, ok
from app.core.config import settings
from app.services import catalog as catalog_service
from app.services import place_analytics as place_analytics_service
from app.services import place_classifier as place_classifier_service
from app.services.rate_limits import RateLimitedError, enforce_rate_limit

ENTITY_TYPE = "place_classification"
BULK_UPDATE_ENTITY_TYPE = "place_bulk_update"


def _parse_optional_date(value: str | date | None) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _slim_place(place: models.Place | schemas.Place) -> dict[str, Any]:
    return {
        "id": place.id,
        "name": place.name,
        "is_online": place.is_online,
        "domain": place.domain,
        "logo_url": place.logo_url,
    }


async def create_place_with_rate_limit(
    db: AsyncSession,
    user: models.User,
    place_in: schemas.PlaceCreate,
) -> models.Place:
    """Create a place, applying the same AI classification rate limit as the HTTP route."""
    use_ai = False
    if place_in.is_online is None:
        try:
            use_ai = await enforce_rate_limit(
                f"place_classify:{user.id}",
                settings.PLACE_CLASSIFY_RATE_LIMIT_PER_HOUR,
                fail_open=True,
            )
        except RateLimitedError:
            use_ai = False
    return await catalog_service.create_place(db, user, place_in, use_ai=use_ai)


# -- handlers -------------------------------------------------------------------


async def _get_places_analytics(
    args, db: AsyncSession, user: models.User, _ctx
) -> Outcome:
    result = await place_analytics_service.get_places_analytics(
        db,
        user,
        start_date=_parse_optional_date(args.start_date),
        end_date=_parse_optional_date(args.end_date),
        account_id=args.account_id,
    )
    return ok(result.model_dump(mode="json")), "places_analytics_fetched"


async def _get_place_detail_analytics(
    args, db: AsyncSession, user: models.User, _ctx
) -> Outcome:
    result = await place_analytics_service.get_place_detail_analytics(
        db,
        user,
        args.place_id,
        start_date=_parse_optional_date(args.start_date),
        end_date=_parse_optional_date(args.end_date),
        account_id=args.account_id,
    )
    return ok(result.model_dump(mode="json")), "place_detail_analytics_fetched"


async def _get_unassigned_expenses_analytics(
    args, db: AsyncSession, user: models.User, _ctx
) -> Outcome:
    result = await place_analytics_service.get_unassigned_expenses_analytics(
        db,
        user,
        start_date=_parse_optional_date(args.start_date),
        end_date=_parse_optional_date(args.end_date),
        account_id=args.account_id,
        limit=args.limit,
    )
    return ok(result.model_dump(mode="json")), "unassigned_expenses_analytics_fetched"


async def _classify_place(args, _db: AsyncSession, user: models.User, _ctx) -> Outcome:
    limiter_up = True
    if args.use_ai:
        limiter_up = await enforce_rate_limit(
            f"place_classify:{user.id}",
            settings.PLACE_CLASSIFY_RATE_LIMIT_PER_HOUR,
            fail_open=True,
        )
    result = await place_classifier_service.classify_place_name(
        args.name, use_ai=args.use_ai and limiter_up
    )
    return ok(result.model_dump(mode="json")), "place_classified"


async def _get_place_classification_access(
    _args, db: AsyncSession, user: models.User, _ctx
) -> Outcome:
    access = await place_classifier_service.get_scan_access(db, user)
    return ok(access.model_dump(mode="json")), "place_classification_access_fetched"


async def _classify_all_places(
    args, db: AsyncSession, user: models.User, _ctx
) -> Outcome:
    unlimited = await place_classifier_service.check_scan_access(db, user)
    limiter_up = await enforce_rate_limit(
        f"place_classify_all:{user.id}",
        settings.PLACE_CLASSIFY_ALL_RATE_LIMIT_PER_HOUR,
        fail_open=True,
    )
    result = await place_classifier_service.classify_all_user_places(
        db,
        user,
        apply_confident=args.apply_confident,
        use_ai=args.use_ai and limiter_up,
        unlimited=unlimited,
    )
    return ok(result.model_dump(mode="json")), "places_classified"


async def _bulk_update_places(
    args, db: AsyncSession, user: models.User, _ctx
) -> Outcome:
    items = [
        schemas.PlaceBulkUpdateItem(**item.model_dump(exclude_unset=True))
        for item in args.updates
    ]
    result = await place_classifier_service.bulk_update_places(db, user, items)
    return ok(
        {
            "updated_count": result.updated_count,
            "places": [_slim_place(p) for p in result.places],
        }
    ), "places_bulk_updated"


PLACE_HANDLERS: dict[str, Handler] = {
    "get_places_analytics": _get_places_analytics,
    "get_place_detail_analytics": _get_place_detail_analytics,
    "get_unassigned_expenses_analytics": _get_unassigned_expenses_analytics,
    "classify_place": _classify_place,
    "get_place_classification_access": _get_place_classification_access,
    "classify_all_places": _classify_all_places,
    "bulk_update_places": _bulk_update_places,
}


# -- previews -------------------------------------------------------------------


async def _preview_classify_all(
    db: AsyncSession, user: models.User, tool_name: str, tool_args: dict[str, Any]
) -> dict[str, Any]:
    # Fail before staging if a free user is currently in cooldown.
    await place_classifier_service.check_scan_access(db, user)
    access = await place_classifier_service.get_scan_access(db, user)
    return {
        "kind": tool_name,
        "operation": "scan",
        "entity_type": ENTITY_TYPE,
        "display_name": "your saved places",
        "apply_confident": bool(tool_args.get("apply_confident", False)),
        "use_ai": bool(tool_args.get("use_ai", True)),
        "scans_remaining": access.scans_remaining,
        "unlimited": access.unlimited,
    }


async def _preview_bulk_update_places(
    db: AsyncSession, user: models.User, tool_name: str, tool_args: dict[str, Any]
) -> dict[str, Any]:
    raw_updates = tool_args.get("updates") or []
    changes_preview: list[dict[str, Any]] = []
    for item in raw_updates:
        place = await catalog_service.get_place(db, user, item["id"])
        patch = {k: v for k, v in item.items() if k != "id"}
        changes_preview.append(
            {
                "id": place.id,
                "name": place.name,
                "changes": patch,
            }
        )
    return {
        "kind": tool_name,
        "operation": "bulk_update",
        "entity_type": BULK_UPDATE_ENTITY_TYPE,
        "count": len(changes_preview),
        "updates": changes_preview,
    }


PLACE_PREVIEW_BUILDERS = {
    "classify_all_places": _preview_classify_all,
    "bulk_update_places": _preview_bulk_update_places,
}


# -- messages -------------------------------------------------------------------

_MESSAGES: dict[str, tuple[str, str]] = {
    "scan_preview": (
        "Approve a scan of your saved places to detect online vs physical channels and logos. Nothing is saved yet.",
        "Aprueba analizar tus lugares guardados para detectar si son en línea o físicos y buscar logos. Todavía no se guarda nada.",
    ),
    "scan_apply": (
        "Approve a scan of your saved places to detect online vs physical channels and logos. Confident matches will be saved immediately.",
        "Aprueba analizar tus lugares guardados para detectar si son en línea o físicos y buscar logos. Las coincidencias seguras se guardarán de inmediato.",
    ),
    "scan_ai": (
        " Unrecognized place names are sent to Toston's AI provider.",
        " Los nombres de lugares no reconocidos se envían al proveedor de IA de Toston.",
    ),
    "scan_free_cooldown": (
        " On the free plan, this uses your scan for the next 2 months.",
        " En el plan gratuito, esto usa tu análisis de los próximos 2 meses.",
    ),
    "bulk_update": (
        "Review updates to **{count} places**, then approve to apply them.",
        "Revisa los cambios en **{count} lugares** y aprueba para aplicarlos.",
    ),
    "bulk_update_one": (
        "Review updates to **{name}**, then approve to apply them.",
        "Revisa los cambios en **{name}** y aprueba para aplicarlos.",
    ),
}


def format_place_classification_message(preview: dict[str, Any], language: str) -> str:
    index = 1 if language == "es" else 0
    key = "scan_apply" if preview.get("apply_confident") else "scan_preview"
    message = _MESSAGES[key][index]
    if preview.get("use_ai"):
        message += _MESSAGES["scan_ai"][index]
    if not preview.get("unlimited"):
        message += _MESSAGES["scan_free_cooldown"][index]
    return message


def format_place_bulk_update_message(preview: dict[str, Any], language: str) -> str:
    index = 1 if language == "es" else 0
    updates = preview.get("updates") or []
    count = preview.get("count", len(updates))
    if count == 1 and updates:
        return _MESSAGES["bulk_update_one"][index].format(
            name=updates[0].get("name") or "?"
        )
    return _MESSAGES["bulk_update"][index].format(count=count)
