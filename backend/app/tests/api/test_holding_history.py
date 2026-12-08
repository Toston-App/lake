# ruff: noqa: ARG001
"""A holding's price history: its asset's closes and its average cost."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.models.asset import Currency, Market
from app.models.price_history import AssetDailyClose
from app.services import price_history
from app.services.portfolio_snapshot import portfolio_today
from app.services.price_history import thin_closes
from app.services.yahoo_finance import YahooFinanceService
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.utils import (
    create_test_account,
    create_test_asset,
    create_test_asset_price,
    create_test_holding,
    create_test_user,
)

PREFIX = "/api/v1/investments/holdings"


async def _holding(db: AsyncSession, user, *, symbol="HISTP", **asset_fields):
    account = await create_test_account(db, owner_id=user.id)
    asset = await create_test_asset(db, symbol=symbol, **asset_fields)
    holding = await create_test_holding(
        db,
        owner_id=user.id,
        account_id=account.id,
        asset_id=asset.id,
        quantity=Decimal("10"),
        avg_cost_basis=Decimal("100"),
        cost_currency=asset.currency,
        asset_currency=asset.currency,
    )
    return asset, holding


async def _closes(db: AsyncSession, asset, closes: dict[int, str]) -> None:
    for days_ago, close in closes.items():
        db.add(
            AssetDailyClose(
                asset_id=asset.id,
                day=portfolio_today() - timedelta(days=days_ago),
                close=Decimal(close),
                currency=asset.currency,
            )
        )
    await db.commit()


async def _history(client: AsyncClient, holding_id: int, **params) -> dict:
    response = await client.get(f"{PREFIX}/{holding_id}/history", params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_closes_end_at_the_latest_price(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    asset, holding = await _holding(db_session, test_user)
    await _closes(db_session, asset, {40: "70", 20: "80", 3: "90", 0: "95"})
    await create_test_asset_price(db_session, asset_id=asset.id, price=Decimal("120"))

    data = await _history(client, holding.id, period="1M")
    assert data["history"] == "available"
    assert data["currency"] == "USD"
    assert data["avg_cost"] == 100
    assert data["avg_cost_converted"] is False
    today = portfolio_today()
    # The 40-day close is outside the month; today's close gives way to the
    # latest price.
    assert data["points"] == [
        {"date": (today - timedelta(days=20)).isoformat(), "price": 80},
        {"date": (today - timedelta(days=3)).isoformat(), "price": 90},
        {"date": today.isoformat(), "price": 120},
    ]
    assert data["change"] == 40
    assert data["change_pct"] == pytest.approx(50)

    everything = await _history(client, holding.id, period="ALL")
    assert len(everything["points"]) == 4


async def test_cost_in_another_currency_is_converted(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="HISTFX")
    holding = await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=asset.id,
        avg_cost_basis=Decimal("1800"),
        cost_currency=Currency.MXN,
    )

    data = await _history(client, holding.id)
    assert data["avg_cost"] == pytest.approx(100)  # 1800 MXN at 18
    assert data["avg_cost_converted"] is True


async def test_history_not_synced_yet_is_pending(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, holding = await _holding(db_session, test_user)

    data = await _history(client, holding.id)
    assert data["history"] == "pending"
    assert data["points"] == []
    assert data["change"] is None


async def test_markets_without_history_are_unsupported(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, holding = await _holding(
        db_session, test_user, symbol="CETESH", market=Market.OTC
    )

    data = await _history(client, holding.id)
    assert data["history"] == "unsupported"
    assert data["points"] == []
    assert data["avg_cost"] == 100


async def test_other_users_holding_is_not_found(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    other = await create_test_user(db_session, email="history-other@example.com")
    _, holding = await _holding(db_session, other, symbol="HISTOTHER")

    response = await client.get(f"{PREFIX}/{holding.id}/history")
    assert response.status_code == 404


async def test_superuser_can_read_other_users_holding_history(
    superuser_client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
):
    asset, holding = await _holding(db_session, test_user, symbol="HISTSU")
    await _closes(db_session, asset, {3: "100.12345", 1: "110.56789"})

    data = await _history(superuser_client, holding.id, period="1W")
    assert data["holding_id"] == holding.id
    assert data["history"] == "available"
    assert data["change"] == pytest.approx(10.4444)
    assert data["change_pct"] == pytest.approx(10.43)


def test_thin_closes_keeps_the_last_close_of_each_older_week():
    last = date(2026, 12, 4)  # a Friday
    closes = [(last - timedelta(days=n), Decimal(n)) for n in range(400, -1, -1)]
    thinned = thin_closes(closes)
    recent = [day for day, _ in thinned if last - day <= timedelta(days=365)]
    older = [day for day, _ in thinned if last - day > timedelta(days=365)]
    assert len(recent) == 366
    assert all(day.weekday() == 6 for day in older)  # Sundays end ISO weeks
    assert thin_closes([]) == []


async def test_new_holding_syncs_its_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="HISTNEW")

    response = await client.post(
        PREFIX,
        json={
            "account_id": account.id,
            "asset_id": asset.id,
            "quantity": 1,
            "avg_cost_basis": 10,
        },
    )
    assert response.status_code == 200, response.text
    price_history.sync_new_asset.assert_awaited_once_with(
        asset.id, today=portfolio_today()
    )


async def test_transaction_creating_a_holding_syncs_its_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="HISTTX")

    async def buy(key: str) -> None:
        response = await client.post(
            "/api/v1/investments/transactions/with-asset",
            headers={"Idempotency-Key": key},
            json={
                "asset_id": asset.id,
                "account_id": account.id,
                "transaction_type": "buy",
                "quantity": "1",
                "price_per_unit": "10",
                "executed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        assert response.status_code == 200, response.text

    await buy("first")
    price_history.sync_new_asset.assert_awaited_once_with(
        asset.id, today=portfolio_today()
    )
    # A buy into an existing holding doesn't sync again.
    await buy("second")
    price_history.sync_new_asset.assert_awaited_once()


async def test_sync_new_asset_stores_history(db_session: AsyncSession, monkeypatch):
    asset = await create_test_asset(db_session, symbol="HISTSYNC")
    fetch = AsyncMock(return_value=[(date(2026, 12, 1), Decimal("10"))])
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)
    # Its own session, bound to the test database.
    monkeypatch.setattr(
        price_history, "async_session", lambda: _SessionContext(db_session)
    )

    await price_history.sync_new_asset(asset.id, today=date(2026, 12, 7))
    closes = await price_history.closes_by_asset(db_session, [asset.id], since=None)
    assert closes[asset.id] == [(date(2026, 12, 1), Decimal("10"))]
    assert await price_history.usd_mxn_rates(db_session, since=None) == [
        (date(2026, 12, 1), Decimal("10"))
    ]


async def test_sync_new_asset_catches_session_lookup_errors(monkeypatch, caplog):
    def _broken_session():
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(price_history, "async_session", _broken_session)

    await price_history.sync_new_asset(123, today=date(2026, 12, 7))
    assert "Price history sync failed for new asset 123" in caplog.text


async def test_schedule_new_asset_sync_logs_detached_task_errors(monkeypatch, caplog):
    import asyncio

    monkeypatch.setattr(
        price_history,
        "sync_new_asset",
        AsyncMock(side_effect=RuntimeError("boom")),
    )

    price_history.schedule_new_asset_sync(456, today=date(2026, 12, 7))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not price_history._background_tasks
    assert "Background price history sync task failed" in caplog.text


class _SessionContext:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def __aenter__(self) -> AsyncSession:
        return self.session

    async def __aexit__(self, *exc: object) -> None:
        return None
