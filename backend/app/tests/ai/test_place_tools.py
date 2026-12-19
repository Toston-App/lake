"""Place analytics, classification, and bulk-update tools through the shared dispatcher and MCP."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock

import pytest
from app.ai.confirmation import (
    ConfirmEditRejected,
    apply_untrusted_confirm_edits,
    build_pending_preview,
    format_confirmation_message,
    requires_confirmation,
)
from app.ai.dispatch import execute_tool
from app.core.config import settings
from app.mcp_server import tools as mcp_tools
from app.models import Place, User
from app.services.errors import PermissionDeniedError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.utils import (
    create_test_account,
    create_test_category,
    create_test_expense,
    create_test_user,
)


@pytest.fixture(autouse=True)
def _no_cache_or_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.catalog.invalidate_user_cache", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        "app.services.place_classifier.invalidate_user_cache",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "app.ai.place_tools.enforce_rate_limit", AsyncMock(return_value=True)
    )


async def _make_place(
    db: AsyncSession,
    user: User,
    *,
    name: str,
    is_online: bool = False,
    domain: str | None = None,
    logo_url: str | None = None,
) -> Place:
    place = Place(
        name=name,
        is_online=is_online,
        domain=domain,
        logo_url=logo_url,
        owner_id=user.id,
    )
    db.add(place)
    await db.commit()
    await db.refresh(place)
    return place


async def test_manage_place_and_list_places_expose_domain_and_logo(
    db_session: AsyncSession, test_user: User
) -> None:
    created, action = await execute_tool(
        "manage_place",
        {"action": "create", "data": {"name": "Netflix"}, "response_language": "en"},
        db_session,
        test_user,
    )
    assert created["success"], created
    assert action == "place_created"
    assert created["data"]["is_online"] is True
    assert created["data"]["domain"] == "netflix.com"
    assert created["data"]["logo_url"]

    place_id = created["data"]["id"]
    updated, action = await execute_tool(
        "manage_place",
        {
            "action": "update",
            "id": place_id,
            "data": {"domain": "custom.netflix.com"},
            "response_language": "en",
        },
        db_session,
        test_user,
    )
    assert updated["success"], updated
    assert action == "place_updated"
    assert updated["data"]["domain"] == "custom.netflix.com"
    assert "custom.netflix.com" in (updated["data"]["logo_url"] or "")

    listed, _ = await execute_tool("list_places", {}, db_session, test_user)
    assert listed["success"]
    assert listed["data"][0]["domain"] == "custom.netflix.com"
    assert listed["data"][0]["logo_url"] == updated["data"]["logo_url"]

    bad_logo, _ = await execute_tool(
        "manage_place",
        {
            "action": "create",
            "data": {"name": "Bad", "logo_url": "http://insecure.example/logo.png"},
            "response_language": "en",
        },
        db_session,
        test_user,
    )
    assert bad_logo["success"] is False
    assert "https://" in bad_logo["error"]


async def test_place_analytics_and_unassigned_tools(
    db_session: AsyncSession, test_user: User
) -> None:
    account = await create_test_account(db_session, owner_id=test_user.id, name="Card")
    category = await create_test_category(
        db_session, owner_id=test_user.id, name="Food", is_income=False
    )
    place = await _make_place(
        db_session, test_user, name="Netflix", is_online=True, domain="netflix.com"
    )
    await create_test_expense(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        category_id=category.id,
        place_id=place.id,
        amount=15.0,
        description="Monthly plan",
        expense_date=date(2026, 5, 10),
    )
    await create_test_expense(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        category_id=category.id,
        place_id=None,
        amount=25.0,
        description="Cash snack",
        expense_date=date(2026, 5, 11),
    )

    overview, action = await execute_tool(
        "get_places_analytics",
        {"start_date": "2026-05-01", "end_date": "2026-05-31"},
        db_session,
        test_user,
    )
    assert overview["success"], overview
    assert action == "places_analytics_fetched"
    assert overview["data"]["summary"]["total_spent"] == 15.0
    assert overview["data"]["summary"]["unassigned_spent"] == 25.0
    assert overview["data"]["places"][0]["name"] == "Netflix"

    detail, action = await execute_tool(
        "get_place_detail_analytics",
        {
            "place_id": place.id,
            "start_date": "2026-05-01",
            "end_date": "2026-05-31",
        },
        db_session,
        test_user,
    )
    assert detail["success"], detail
    assert action == "place_detail_analytics_fetched"
    assert detail["data"]["place"]["id"] == place.id
    assert detail["data"]["place"]["total_spent"] == 15.0

    unassigned, action = await execute_tool(
        "get_unassigned_expenses_analytics",
        {"start_date": "2026-05-01", "end_date": "2026-05-31", "limit": 10},
        db_session,
        test_user,
    )
    assert unassigned["success"], unassigned
    assert action == "unassigned_expenses_analytics_fetched"
    assert unassigned["data"]["total_spent"] == 25.0
    assert unassigned["data"]["transaction_count"] == 1

    bad_date, _ = await execute_tool(
        "get_places_analytics", {"start_date": "not-a-date"}, db_session, test_user
    )
    assert bad_date["success"] is False
    assert "YYYY-MM-DD" in bad_date["error"]


async def test_classify_place_and_access_read_tools(
    db_session: AsyncSession, test_user: User
) -> None:
    assert requires_confirmation("classify_place", {}) is False
    assert requires_confirmation("get_place_classification_access", {}) is False

    classified, action = await execute_tool(
        "classify_place", {"name": "Spotify", "use_ai": False}, db_session, test_user
    )
    assert classified["success"], classified
    assert action == "place_classified"
    assert classified["data"]["status"] == "detected"
    assert classified["data"]["is_online"] is True
    assert classified["data"]["domain"] == "spotify.com"

    access, action = await execute_tool(
        "get_place_classification_access", {}, db_session, test_user
    )
    assert access["success"], access
    assert action == "place_classification_access_fetched"
    assert access["data"]["can_scan"] is True


async def test_classify_all_places_preview_messages_and_execution(
    db_session: AsyncSession, test_user: User
) -> None:
    assert requires_confirmation("classify_all_places", {}) is True
    place = await _make_place(db_session, test_user, name="Spotify", is_online=False)

    preview = await build_pending_preview(
        db_session,
        test_user,
        "classify_all_places",
        {"apply_confident": True, "use_ai": False, "response_language": "en"},
    )
    assert preview["entity_type"] == "place_classification"
    assert preview["apply_confident"] is True
    assert preview["arguments"]["apply_confident"] is True

    en_msg = format_confirmation_message("classify_all_places", preview, "en")
    es_msg = format_confirmation_message("classify_all_places", preview, "es")
    assert "saved immediately" in en_msg
    assert "guardarán de inmediato" in es_msg

    result, action = await execute_tool(
        "classify_all_places",
        {"apply_confident": True, "use_ai": False, "response_language": "en"},
        db_session,
        test_user,
    )
    assert result["success"], result
    assert action == "places_classified"
    assert result["data"]["applied_count"] == 1

    await db_session.refresh(place)
    assert place.is_online is True
    assert place.domain == "spotify.com"


async def test_bulk_update_places_preview_execution_and_guards(
    db_session: AsyncSession, test_user: User
) -> None:
    assert requires_confirmation("bulk_update_places", {}) is True
    assert mcp_tools.MCP_TOOLS["bulk_update_places"].destructive is True

    p1 = await _make_place(db_session, test_user, name="Shop A", is_online=False)
    p2 = await _make_place(
        db_session, test_user, name="Shop B", is_online=True, domain="old.example"
    )
    other_user = await create_test_user(db_session)
    foreign = await _make_place(db_session, other_user, name="Other", is_online=False)

    preview = await build_pending_preview(
        db_session,
        test_user,
        "bulk_update_places",
        {
            "updates": [
                {"id": p1.id, "is_online": True, "domain": "shopa.com"},
                {"id": p2.id, "domain": None},
            ],
            "response_language": "en",
        },
    )
    assert preview["count"] == 2
    assert [u["name"] for u in preview["updates"]] == ["Shop A", "Shop B"]
    assert "2 places" in format_confirmation_message(
        "bulk_update_places", preview, "en"
    )
    assert "2 lugares" in format_confirmation_message(
        "bulk_update_places", preview, "es"
    )

    with pytest.raises(ConfirmEditRejected):
        apply_untrusted_confirm_edits(
            "bulk_update_places",
            {"updates": [{"id": p1.id, "is_online": True}]},
            {"updates": [{"id": p2.id, "is_online": False}]},
        )

    # Ownership is enforced when building the preview.
    with pytest.raises(PermissionDeniedError):
        await build_pending_preview(
            db_session,
            test_user,
            "bulk_update_places",
            {"updates": [{"id": foreign.id, "is_online": True}]},
        )

    result, action = await execute_tool(
        "bulk_update_places",
        {
            "updates": [
                {"id": p1.id, "is_online": True, "domain": "shopa.com"},
                {"id": p2.id, "domain": None},
            ],
            "response_language": "en",
        },
        db_session,
        test_user,
    )
    assert result["success"], result
    assert action == "places_bulk_updated"
    assert result["data"]["updated_count"] == 2

    await db_session.refresh(p1)
    await db_session.refresh(p2)
    assert p1.is_online is True
    assert p1.domain == "shopa.com"
    assert p2.domain is None
    assert p2.logo_url is None


@pytest.mark.parametrize("count", [0, settings.MCP_BULK_MAX_ITEMS + 1])
async def test_mcp_bulk_update_places_enforces_size_limit(
    count: int, db_session: AsyncSession, test_user: User
) -> None:
    updates = [{"id": i + 1, "is_online": True} for i in range(count)]
    result = await mcp_tools.call_tool(
        "bulk_update_places", {"updates": updates}, db_session, test_user
    )
    assert result["success"] is False
    assert "At most" in result["error"] or "Nothing to do" in result["error"]
