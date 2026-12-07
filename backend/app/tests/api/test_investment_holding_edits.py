# ruff: noqa: ARG001
"""Editing a holding's quantity, cost, or cost currency rewrites its opening position."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.models.asset import Currency
from app.models.holding import Holding
from app.models.investment_transaction import InvestmentTransaction
from app.models.portfolio_snapshot import PortfolioSnapshot, PortfolioSnapshotHolding
from app.services.investment_ledger import OPENING_NOTE
from app.services.portfolio_snapshot import portfolio_today
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.utils import (
    create_test_account,
    create_test_asset,
    create_test_asset_price,
    create_test_holding,
)

TX = "/api/v1/investments/transactions"
HOLDINGS = "/api/v1/investments/holdings"


async def _holding(db: AsyncSession, holding_id: int) -> Holding:
    return (
        await db.execute(
            select(Holding)
            .where(Holding.id == holding_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _transactions(
    db: AsyncSession, holding_id: int
) -> list[InvestmentTransaction]:
    return list(
        (
            await db.execute(
                select(InvestmentTransaction)
                .where(InvestmentTransaction.holding_id == holding_id)
                .order_by(InvestmentTransaction.executed_at)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


async def _create(client: AsyncClient, account, asset, *, quantity, cost) -> dict:
    response = await client.post(
        HOLDINGS,
        json={
            "account_id": account.id,
            "asset_id": asset.id,
            "quantity": quantity,
            "avg_cost_basis": cost,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _buy(
    client: AsyncClient,
    account,
    asset,
    *,
    quantity: str,
    notes: str | None = None,
    cash: bool = False,
    key: str | None = None,
) -> dict:
    payload = {
        "asset_id": asset.id,
        "account_id": account.id,
        "transaction_type": "buy",
        "quantity": quantity,
        "price_per_unit": "100",
        "affects_cash_balance": cash,
        "executed_at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
    }
    if notes is not None:
        payload["notes"] = notes
    response = await client.post(
        f"{TX}/with-asset",
        headers={"Idempotency-Key": key or f"buy-{quantity}"},
        json=payload,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _edit(client: AsyncClient, holding_id: int, **changes):
    return await client.put(f"{HOLDINGS}/{holding_id}", json=changes)


async def test_edit_rewrites_the_opening(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDIT")
    created = await _create(client, account, asset, quantity=10, cost=100)

    response = await _edit(client, created["id"], quantity=12, avg_cost_basis=90)
    assert response.status_code == 200, response.text

    holding = await _holding(db_session, created["id"])
    assert holding.quantity == 12
    assert holding.avg_cost_basis == 90
    assert holding.total_invested == 1080
    (opening,) = await _transactions(db_session, holding.id)
    assert opening.is_opening is True
    assert opening.notes == OPENING_NOTE
    assert opening.quantity == 12
    assert opening.price_per_unit == 90


async def test_opening_flag_survives_note_edit_and_user_note_is_not_opening(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    account.current_balance = 1000
    test_user.balance_total = 1000
    db_session.add_all([account, test_user])
    await db_session.commit()
    asset = await create_test_asset(db_session, symbol="OPENFLAG")
    created = await _create(client, account, asset, quantity=10, cost=100)

    # User edits the opening's note: it must remain an opening transaction.
    (opening,) = await _transactions(db_session, created["id"])
    assert opening.is_opening is True
    note_edit = await client.put(
        f"{TX}/{opening.id}", json={"notes": "Transferred from old broker"}
    )
    assert note_edit.status_code == 200, note_edit.text
    assert note_edit.json()["is_opening"] is True

    # User records a real BUY that happens to have notes="Opening position".
    real_buy = await _buy(
        client,
        account,
        asset,
        quantity="5",
        notes=OPENING_NOTE,
        cash=True,
        key="real-buy-opening-note",
    )
    assert real_buy["transaction"]["is_opening"] is False

    # Reducing quantity to 5 removes ONLY the true opening, keeping the real buy.
    reduced = await _edit(client, created["id"], quantity=5)
    assert reduced.status_code == 200, reduced.text
    (remaining,) = await _transactions(db_session, created["id"])
    assert remaining.id == real_buy["transaction"]["id"]
    assert remaining.is_opening is False
    # Cash moved by the real buy was never silently bypassed or reversed.
    await db_session.refresh(account)
    assert account.current_balance == pytest.approx(500)


async def test_edit_cost_mismatch_when_transactions_account_for_quantity_is_refused(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="COSTMIS")
    buy = await _buy(client, account, asset, quantity="10", key="only-buy-10")
    holding_id = buy["holding_id"]

    # Transactions already account for all 10 units at $100; raising avg cost
    # to $120 has no opening units to adjust and must return 409, not silently revert.
    refused = await _edit(client, holding_id, avg_cost_basis=120)
    assert refused.status_code == 409
    holding = await _holding(db_session, holding_id)
    assert holding.avg_cost_basis == Decimal("100")


async def test_edit_cost_currency_converts_cost_and_rewrites_snapshots(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="COSTCCY")
    created = await _create(client, account, asset, quantity=10, cost=100)
    snapshot = PortfolioSnapshot(
        owner_id=test_user.id,
        snapshot_date=portfolio_today(),
        captured_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        total_value_usd=Decimal("1000"),
        total_value_mxn=Decimal("18000"),
        total_invested_usd=Decimal("1000"),
        total_invested_mxn=Decimal("0"),
        usd_mxn_rate=Decimal("18"),
        holdings_count=1,
        positions=[
            PortfolioSnapshotHolding(
                holding_id=created["id"],
                asset_id=asset.id,
                quantity=Decimal("10"),
                value_usd=Decimal("1000"),
                value_mxn=Decimal("18000"),
            )
        ],
    )
    db_session.add(snapshot)
    await db_session.commit()

    response = await _edit(client, created["id"], cost_currency="MXN")
    assert response.status_code == 200, response.text
    holding = await _holding(db_session, created["id"])
    assert holding.cost_currency == Currency.MXN
    assert holding.avg_cost_basis == Decimal("1800")
    assert holding.total_invested == Decimal("18000")

    refreshed_snap = (
        await db_session.execute(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.id == snapshot.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert refreshed_snap.total_invested_usd == Decimal("0")
    assert refreshed_snap.total_invested_mxn == Decimal("18000")


async def test_create_holding_uses_latest_cached_price(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="CACHEDP")
    await create_test_asset_price(db_session, asset_id=asset.id, price=Decimal("150"))

    created = await _create(client, account, asset, quantity=10, cost=100)
    assert Decimal(str(created["current_value"])) == Decimal("1500")
    assert Decimal(str(created["current_value_usd"])) == Decimal("1500")
    assert Decimal(str(created["unrealized_gain_loss"])) == Decimal("500")


async def test_edit_one_field_keeps_the_other(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDITONE")
    created = await _create(client, account, asset, quantity=10, cost=100)

    assert (await _edit(client, created["id"], avg_cost_basis=50)).status_code == 200
    holding = await _holding(db_session, created["id"])
    assert (holding.quantity, holding.avg_cost_basis) == (10, 50)


async def test_edit_keeps_later_transactions(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDITBUY")
    created = await _create(client, account, asset, quantity=10, cost=100)
    await _buy(client, account, asset, quantity="5")

    # 20 units in all: the opening grows to 15 and the buy stays.
    response = await _edit(client, created["id"], quantity=20, avg_cost_basis=100)
    assert response.status_code == 200, response.text
    opening, buy = await _transactions(db_session, created["id"])
    assert opening.quantity == 15
    assert opening.is_opening is True
    assert buy.quantity == 5
    assert buy.is_opening is False
    assert (await _holding(db_session, created["id"])).quantity == 20

    # Exactly what the buy holds: no opening left.
    assert (await _edit(client, created["id"], quantity=5)).status_code == 200
    (only,) = await _transactions(db_session, created["id"])
    assert only.is_opening is False

    # Less than the buy alone: refused, nothing changes.
    refused = await _edit(client, created["id"], quantity=4)
    assert refused.status_code == 409
    assert (await _holding(db_session, created["id"])).quantity == 5


async def test_edit_holding_without_transactions(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDITLEGACY")
    holding = await create_test_holding(
        db_session, owner_id=test_user.id, account_id=account.id, asset_id=asset.id
    )

    assert (await _edit(client, holding.id, quantity=3)).status_code == 200
    (opening,) = await _transactions(db_session, holding.id)
    assert opening.is_opening is True
    assert opening.notes == OPENING_NOTE
    assert opening.quantity == 3
    assert (await _holding(db_session, holding.id)).quantity == 3


async def test_edit_rewrites_stored_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDITHIST")
    created = await _create(client, account, asset, quantity=10, cost=100)
    snapshot = PortfolioSnapshot(
        owner_id=test_user.id,
        snapshot_date=portfolio_today(),
        captured_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        total_value_usd=Decimal("1000"),
        total_value_mxn=Decimal("18000"),
        total_invested_usd=Decimal("1000"),
        total_invested_mxn=Decimal("0"),
        usd_mxn_rate=Decimal("18"),
        holdings_count=1,
        positions=[
            PortfolioSnapshotHolding(
                holding_id=created["id"],
                asset_id=asset.id,
                quantity=Decimal("10"),
                value_usd=Decimal("1000"),
                value_mxn=Decimal("18000"),
            )
        ],
    )
    db_session.add(snapshot)
    await db_session.commit()

    assert (await _edit(client, created["id"], quantity=4)).status_code == 200
    position = (
        await db_session.execute(
            select(PortfolioSnapshotHolding)
            .where(PortfolioSnapshotHolding.holding_id == created["id"])
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert position.quantity == 4
    assert position.value_usd == 400


async def test_edit_refuses_non_positive_quantity(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDITZERO")
    created = await _create(client, account, asset, quantity=10, cost=100)

    assert (await _edit(client, created["id"], quantity=0)).status_code == 422
    assert (await _holding(db_session, created["id"])).quantity == 10


async def test_edit_with_earlier_transactions_keeps_the_requested_cost(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    # Added today, then older history backfilled: the opening is the latest
    # entry until the edit moves it before them.
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EDITBACKFILL")
    created = await _create(client, account, asset, quantity=10, cost=100)
    now = datetime.now(timezone.utc)
    for kind, quantity, price, days_ago in (
        ("buy", "10", "50", 10),
        ("sell", "5", "80", 5),
    ):
        response = await client.post(
            f"{TX}/with-asset",
            headers={"Idempotency-Key": f"backfill-{kind}"},
            json={
                "asset_id": asset.id,
                "account_id": account.id,
                "transaction_type": kind,
                "quantity": quantity,
                "price_per_unit": price,
                "executed_at": (now - timedelta(days=days_ago)).isoformat(),
            },
        )
        assert response.status_code == 200, response.text

    response = await _edit(client, created["id"], quantity=20, avg_cost_basis=100)
    assert response.status_code == 200, response.text
    holding = await _holding(db_session, created["id"])
    assert holding.quantity == 20
    assert holding.avg_cost_basis == 100
    opening, *_ = await _transactions(db_session, created["id"])
    assert opening.is_opening is True
    assert opening.notes == OPENING_NOTE
