# ruff: noqa: ARG001
"""Editing and deleting investment transactions rebuilds the holding."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.models.holding import Holding
from app.models.investment_transaction import InvestmentTransaction, TransactionType
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.utils import (
    create_test_account,
    create_test_asset,
    create_test_holding,
    create_test_investment_transaction,
    create_test_user,
)

TX = "/api/v1/investments/transactions"
HOLDINGS = "/api/v1/investments/holdings"
NOW = datetime.now(timezone.utc)


def _when(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


async def _empty_position(db: AsyncSession, user, symbol: str):
    """An account and asset with no holding yet."""
    account = await create_test_account(db, owner_id=user.id)
    asset = await create_test_asset(db, symbol=symbol)
    return account, asset


async def _record(
    client: AsyncClient,
    account,
    asset,
    kind: str,
    *,
    quantity: str,
    price: str = "100",
    fees: str = "0",
    days_ago: int = 0,
    cash: bool = False,
) -> dict:
    response = await client.post(
        f"{TX}/with-asset",
        headers={"Idempotency-Key": f"{kind}-{quantity}-{price}-{days_ago}-{cash}"},
        json={
            "asset_id": asset.id,
            "account_id": account.id,
            "transaction_type": kind,
            "quantity": quantity,
            "price_per_unit": price,
            "fees": fees,
            "affects_cash_balance": cash,
            "executed_at": _when(days_ago),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _holding(db: AsyncSession, holding_id: int) -> Holding:
    return (
        await db.execute(
            select(Holding)
            .where(Holding.id == holding_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_edit_buy_rebuilds_holding(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "EDITBUY")
    first = await _record(client, account, asset, "buy", quantity="10", days_ago=3)
    await _record(client, account, asset, "buy", quantity="10", price="200", days_ago=1)
    tx_id = first["transaction"]["id"]

    response = await client.put(
        f"{TX}/{tx_id}", json={"quantity": "5", "price_per_unit": "120"}
    )

    assert response.status_code == 200, response.text
    assert Decimal(response.json()["total_amount"]) == Decimal("600")
    assert response.json()["is_opening"] is False
    holding = await _holding(db_session, first["holding_id"])
    assert holding.quantity == Decimal("15")
    assert holding.total_invested == Decimal("2600")


async def test_edit_moving_sell_before_its_buy_is_refused(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "EDITORDER")
    await _record(client, account, asset, "buy", quantity="10", days_ago=5)
    sell = await _record(client, account, asset, "sell", quantity="4", days_ago=1)

    response = await client.put(
        f"{TX}/{sell['transaction']['id']}", json={"executed_at": _when(9)}
    )

    assert response.status_code == 400
    assert "Only 0 held then" in response.json()["detail"]
    holding = await _holding(db_session, sell["holding_id"])
    assert holding.quantity == Decimal("6")


async def test_delete_buy_rebuilds_or_refuses_when_a_sale_depends_on_it(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "DELBUY")
    first = await _record(client, account, asset, "buy", quantity="6", days_ago=5)
    second = await _record(client, account, asset, "buy", quantity="4", days_ago=4)
    await _record(client, account, asset, "sell", quantity="5", days_ago=1)

    # The sale of 5 needs more than the 4 units left without the first buy.
    refused = await client.delete(f"{TX}/{first['transaction']['id']}")
    assert refused.status_code == 400
    assert (await _holding(db_session, first["holding_id"])).quantity == Decimal("5")

    deleted = await client.delete(f"{TX}/{second['transaction']['id']}")
    assert deleted.status_code == 200
    holding = await _holding(db_session, first["holding_id"])
    assert holding.quantity == Decimal("1")
    assert holding.total_invested == Decimal("100")


async def test_backdated_sell_before_any_buy_is_refused(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "BACKSELL")
    buy = await _record(client, account, asset, "buy", quantity="10", days_ago=1)
    response = await client.post(
        TX,
        headers={"Idempotency-Key": "backdated-sell"},
        json={
            "account_id": account.id,
            "holding_id": buy["holding_id"],
            "transaction_type": "sell",
            "quantity": "2",
            "price_per_unit": "100",
            "executed_at": _when(30),
        },
    )
    assert response.status_code == 400


async def test_backdated_sell_before_reverse_split_succeeds(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    # Buy 10 shares 10d ago, then 1:2 reverse split 5d ago (now holding 5 shares).
    # A backdated sell of 6 shares 7d ago was valid then (10 held), leaving
    # (10 - 6) * 0.5 = 2 shares today.
    account, asset = await _empty_position(db_session, test_user, "REVSPLT")
    buy = await _record(client, account, asset, "buy", quantity="10", days_ago=10)
    await _record(
        client, account, asset, "split", quantity="0.5", price="0", days_ago=5
    )
    assert (await _holding(db_session, buy["holding_id"])).quantity == Decimal("5")

    response = await client.post(
        TX,
        headers={"Idempotency-Key": "pre-reverse-split-sell"},
        json={
            "account_id": account.id,
            "holding_id": buy["holding_id"],
            "transaction_type": "sell",
            "quantity": "6",
            "price_per_unit": "100",
            "executed_at": _when(7),
        },
    )
    assert response.status_code == 200, response.text
    holding = await _holding(db_session, buy["holding_id"])
    assert holding.quantity == Decimal("2")
    assert holding.total_invested == Decimal("400")


async def test_edit_and_delete_give_back_cash(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "EDITCASH")
    account.current_balance = 1000
    test_user.balance_total = 1000
    db_session.add_all([account, test_user])
    await db_session.commit()

    buy = await _record(
        client, account, asset, "buy", quantity="2", price="50", fees="10", cash=True
    )
    tx_id = buy["transaction"]["id"]
    await db_session.refresh(account)
    assert account.current_balance == pytest.approx(890)

    edited = await client.put(f"{TX}/{tx_id}", json={"fees": "0"})
    assert edited.status_code == 200
    await db_session.refresh(account)
    await db_session.refresh(test_user)
    assert account.current_balance == pytest.approx(900)
    assert test_user.balance_total == pytest.approx(900)

    off = await client.put(f"{TX}/{tx_id}", json={"affects_cash_balance": False})
    assert off.status_code == 200
    await db_session.refresh(account)
    assert account.current_balance == pytest.approx(1000)

    on = await client.put(f"{TX}/{tx_id}", json={"affects_cash_balance": True})
    assert on.status_code == 200
    assert (await client.delete(f"{TX}/{tx_id}")).status_code == 200
    await db_session.refresh(account)
    await db_session.refresh(test_user)
    assert account.current_balance == pytest.approx(1000)
    assert test_user.balance_total == pytest.approx(1000)


async def test_edit_rejects_fixed_fields_and_other_users(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "EDITFIXED")
    buy = await _record(client, account, asset, "buy", quantity="1")
    tx_id = buy["transaction"]["id"]
    assert (
        await client.put(f"{TX}/{tx_id}", json={"transaction_type": "sell"})
    ).status_code == 422
    assert (
        await client.put(f"{TX}/{tx_id}", json={"quantity": "0"})
    ).status_code == 422

    other = await create_test_user(db_session, email="edit-other@example.com")
    other_account = await create_test_account(db_session, owner_id=other.id)
    other_asset = await create_test_asset(db_session, symbol="EDITOTHER")
    other_holding = await create_test_holding(
        db_session,
        owner_id=other.id,
        account_id=other_account.id,
        asset_id=other_asset.id,
    )
    private = await create_test_investment_transaction(
        db_session,
        owner_id=other.id,
        account_id=other_account.id,
        holding_id=other_holding.id,
    )
    assert (
        await client.put(f"{TX}/{private.id}", json={"quantity": "2"})
    ).status_code == 404
    assert (await client.delete(f"{TX}/{private.id}")).status_code == 404


async def test_new_holding_records_an_opening_transaction(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset = await _empty_position(db_session, test_user, "OPENNEW")
    created = await client.post(
        HOLDINGS,
        json={
            "asset_id": asset.id,
            "account_id": account.id,
            "quantity": 8,
            "avg_cost_basis": 25,
            "cost_currency": "USD",
        },
    )
    assert created.status_code == 200, created.text

    listed = (await client.get(f"{TX}?holding_id={created.json()['id']}")).json()
    assert len(listed) == 1
    assert listed[0]["transaction_type"] == "transfer_in"
    assert listed[0]["is_opening"] is True
    assert Decimal(listed[0]["quantity"]) == Decimal("8")
    assert Decimal(listed[0]["price_per_unit"]) == Decimal("25")
    assert listed[0]["notes"] == "Opening position"


async def test_legacy_holding_gets_an_opening_before_it_changes(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    # 10 units at 100 with only a 1-unit buy on record: 9 came from before.
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="LEGACYH")
    holding = await create_test_holding(
        db_session, owner_id=test_user.id, account_id=account.id, asset_id=asset.id
    )
    buy = await create_test_investment_transaction(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        holding_id=holding.id,
        executed_at=NOW - timedelta(days=2),
    )

    assert (await client.delete(f"{TX}/{buy.id}")).status_code == 200

    refreshed = await _holding(db_session, holding.id)
    assert refreshed.quantity == Decimal("9")
    assert refreshed.total_invested == Decimal("900")
    opening = (
        await db_session.execute(
            select(InvestmentTransaction).where(
                InvestmentTransaction.holding_id == holding.id
            )
        )
    ).scalar_one()
    assert opening.transaction_type == TransactionType.TRANSFER_IN
    assert opening.is_opening is True
    assert opening.quantity == Decimal("9")
    assert opening.executed_at < buy.executed_at


async def test_holding_that_no_opening_explains_is_refused(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    # Stored quantity 1, but the record shows buys of 5: edited by hand.
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="DRIFTH")
    holding = await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=asset.id,
        quantity=Decimal("1"),
    )
    buy = await create_test_investment_transaction(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        holding_id=holding.id,
        quantity=Decimal("5"),
    )
    response = await client.put(f"{TX}/{buy.id}", json={"notes": "fix"})
    assert response.status_code == 409
