# ruff: noqa: ARG001
"""Editing a holding's quantity, cost, or cost currency rewrites its opening position."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.models.asset import Currency
from app.models.holding import Holding
from app.models.investment_transaction import InvestmentTransaction
from app.models.portfolio_snapshot import PortfolioSnapshot, PortfolioSnapshotHolding
from app.services.ledger_math import OPENING_NOTE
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


@pytest.mark.parametrize(
    ("buy_fx", "edit_fx"),
    [
        pytest.param(Decimal("20"), Decimal("16"), id="fx-dropped"),
        pytest.param(Decimal("16"), Decimal("20"), id="fx-rose"),
    ],
)
async def test_cost_currency_only_edit_on_tx_backed_holding_uses_historical_fx(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch: pytest.MonkeyPatch,
    buy_fx: Decimal,
    edit_fx: Decimal,
):
    from unittest.mock import AsyncMock

    from app.services.currency_converter import CurrencyConverter

    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol=f"FXONLY{buy_fx}")
    monkeypatch.setattr(
        CurrencyConverter, "get_usd_to_mxn_rate", AsyncMock(return_value=buy_fx)
    )
    buy = await _buy(client, account, asset, quantity="10", key=f"fx-buy-{buy_fx}")
    holding_id = buy["holding_id"]

    # FX moves before switching cost_currency to MXN without changing quantity/cost.
    monkeypatch.setattr(
        CurrencyConverter, "get_usd_to_mxn_rate", AsyncMock(return_value=edit_fx)
    )
    response = await _edit(client, holding_id, cost_currency="MXN")
    assert response.status_code == 200, response.text
    holding = await _holding(db_session, holding_id)
    assert holding.cost_currency == Currency.MXN
    assert holding.total_invested == Decimal("1000") * buy_fx
    assert holding.avg_cost_basis == Decimal("100") * buy_fx
    # No synthetic opening row should have been created.
    txs = await _transactions(db_session, holding_id)
    assert len(txs) == 1
    assert txs[0].is_opening is False


async def test_cost_currency_only_edit_with_opening_and_buy_preserves_buy_fx(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock

    from app.services.currency_converter import CurrencyConverter

    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="FXMIXED")

    # Opening 10 @ $100 at FX=18, then BUY 5 @ $100 at FX=16.
    monkeypatch.setattr(
        CurrencyConverter, "get_usd_to_mxn_rate", AsyncMock(return_value=Decimal("18"))
    )
    created = await _create(client, account, asset, quantity=10, cost=100)
    monkeypatch.setattr(
        CurrencyConverter, "get_usd_to_mxn_rate", AsyncMock(return_value=Decimal("16"))
    )
    await _buy(client, account, asset, quantity="5", key="mixed-fx-buy")

    # FX moves to 20; switching cost_currency re-denominates only the opening at 20
    # and replays the dated BUY at its historical FX=16.
    monkeypatch.setattr(
        CurrencyConverter, "get_usd_to_mxn_rate", AsyncMock(return_value=Decimal("20"))
    )
    response = await _edit(client, created["id"], cost_currency="MXN")
    assert response.status_code == 200, response.text
    holding = await _holding(db_session, created["id"])
    assert holding.cost_currency == Currency.MXN
    # 10*100*20 + 5*100*16 = 20000 + 8000 = 28000 MXN
    assert holding.total_invested == Decimal("28000")
    assert holding.avg_cost_basis == pytest.approx(Decimal("28000") / Decimal("15"))


async def test_edit_closed_holding_returns_422(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="CLOSEDED")
    buy = await _buy(client, account, asset, quantity="10", key="closed-buy")
    holding_id = buy["holding_id"]
    sell = await client.post(
        TX,
        headers={"Idempotency-Key": "closed-sell"},
        json={
            "holding_id": holding_id,
            "account_id": account.id,
            "transaction_type": "sell",
            "quantity": "10",
            "price_per_unit": "110",
            "executed_at": (
                datetime.now(timezone.utc) + timedelta(seconds=5)
            ).isoformat(),
        },
    )
    assert sell.status_code == 200, sell.text

    assert (await _edit(client, holding_id, cost_currency="MXN")).status_code == 422
    assert (await _edit(client, holding_id, avg_cost_basis=120)).status_code == 422


async def test_cost_edit_after_full_sale_is_refused_and_preserves_opening(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    # Scenario A: Opening 10 @ $100 -> SELL 10 @ $120 -> BUY 5 @ $100.
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset_a = await create_test_asset(db_session, symbol="FULLSALEA")
    created = await _create(client, account, asset_a, quantity=10, cost=100)
    now = datetime.now(timezone.utc)
    sell_a = await client.post(
        TX,
        headers={"Idempotency-Key": "full-sale-a-sell"},
        json={
            "holding_id": created["id"],
            "account_id": account.id,
            "transaction_type": "sell",
            "quantity": "10",
            "price_per_unit": "120",
            "executed_at": (now + timedelta(seconds=2)).isoformat(),
        },
    )
    assert sell_a.status_code == 200, sell_a.text
    buy_a = await client.post(
        TX,
        headers={"Idempotency-Key": "full-sale-a-buy"},
        json={
            "holding_id": created["id"],
            "account_id": account.id,
            "transaction_type": "buy",
            "quantity": "5",
            "price_per_unit": "100",
            "executed_at": (now + timedelta(seconds=4)).isoformat(),
        },
    )
    assert buy_a.status_code == 200, buy_a.text

    refused_a = await _edit(client, created["id"], avg_cost_basis=150)
    assert refused_a.status_code == 409
    holding_a = await _holding(db_session, created["id"])
    assert holding_a.avg_cost_basis == Decimal("100")
    opening_a = next(
        t for t in await _transactions(db_session, created["id"]) if t.is_opening
    )
    assert opening_a.price_per_unit == Decimal("100")

    # Scenario B: Pure BUY 10 @ $100 -> SELL 10 @ $100 -> BUY 5 @ $100 (no opening).
    asset_b = await create_test_asset(db_session, symbol="FULLSALEB")
    buy_b1 = await _buy(client, account, asset_b, quantity="10", key="full-sale-b-buy1")
    holding_b_id = buy_b1["holding_id"]
    for key, kind, qty, offset in (
        ("full-sale-b-sell", "sell", "10", 5),
        ("full-sale-b-buy2", "buy", "5", 10),
    ):
        resp = await client.post(
            TX,
            headers={"Idempotency-Key": key},
            json={
                "holding_id": holding_b_id,
                "account_id": account.id,
                "transaction_type": kind,
                "quantity": qty,
                "price_per_unit": "100",
                "executed_at": (now + timedelta(seconds=offset)).isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text

    refused_b = await _edit(client, holding_b_id, avg_cost_basis=999)
    assert refused_b.status_code == 409
    assert (await _holding(db_session, holding_b_id)).avg_cost_basis == Decimal("100")


async def test_opening_fees_are_not_double_counted_on_currency_or_cost_edit(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock

    from app.services.currency_converter import CurrencyConverter

    account = await create_test_account(db_session, owner_id=test_user.id)
    asset1 = await create_test_asset(db_session, symbol="OPENFEE1")
    created1 = await _create(client, account, asset1, quantity=10, cost=100)
    (opening1,) = await _transactions(db_session, created1["id"])
    assert (
        await client.put(f"{TX}/{opening1.id}", json={"fees": "50"})
    ).status_code == 200
    assert (await _holding(db_session, created1["id"])).total_invested == Decimal(
        "1050"
    )

    monkeypatch.setattr(
        CurrencyConverter, "get_usd_to_mxn_rate", AsyncMock(return_value=Decimal("20"))
    )
    resp1 = await _edit(client, created1["id"], cost_currency="MXN")
    assert resp1.status_code == 200, resp1.text
    holding1 = await _holding(db_session, created1["id"])
    assert holding1.total_invested == Decimal("21000")
    (opening1_after,) = await _transactions(db_session, created1["id"])
    assert opening1_after.fees == Decimal("0")

    # Editing avg_cost_basis on an opening that has fees must zero fees and hit exact target.
    asset2 = await create_test_asset(db_session, symbol="OPENFEE2")
    created2 = await _create(client, account, asset2, quantity=10, cost=100)
    (opening2,) = await _transactions(db_session, created2["id"])
    assert (
        await client.put(f"{TX}/{opening2.id}", json={"fees": "50"})
    ).status_code == 200
    resp2 = await _edit(client, created2["id"], avg_cost_basis=120)
    assert resp2.status_code == 200, resp2.text
    holding2 = await _holding(db_session, created2["id"])
    assert holding2.total_invested == Decimal("1200")
    assert holding2.avg_cost_basis == Decimal("120")
    (opening2_after,) = await _transactions(db_session, created2["id"])
    assert opening2_after.fees == Decimal("0")


async def test_six_decimal_fractional_quantity_edits_are_not_swallowed_by_tolerance(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="MICROBTC")
    created = await _create(client, account, asset, quantity="0.000001", cost="100000")

    # Cost edit on a 0.000001-unit holding must succeed (not 409).
    cost_edit = await _edit(client, created["id"], avg_cost_basis="90000")
    assert cost_edit.status_code == 200, cost_edit.text
    holding = await _holding(db_session, created["id"])
    assert holding.quantity == Decimal("0.000001")
    assert holding.avg_cost_basis == Decimal("90000")

    # 0.000001 quantity delta alongside a cost_currency change must NOT be dropped.
    both_edit = await _edit(
        client, created["id"], quantity="0.000002", cost_currency="MXN"
    )
    assert both_edit.status_code == 200, both_edit.text
    holding = await _holding(db_session, created["id"])
    assert holding.quantity == Decimal("0.000002")
    assert holding.cost_currency == Currency.MXN

    # Low-cost 0.000001 holding: doubling qty or changing avg_cost_basis must not no-op.
    asset_low = await create_test_asset(db_session, symbol="MICROLOW")
    created_low = await _create(
        client, account, asset_low, quantity="0.000001", cost="1.00"
    )
    double_qty = await _edit(client, created_low["id"], quantity="0.000002")
    assert double_qty.status_code == 200, double_qty.text
    assert (await _holding(db_session, created_low["id"])).quantity == Decimal(
        "0.000002"
    )
    bump_cost = await _edit(client, created_low["id"], avg_cost_basis="1.50")
    assert bump_cost.status_code == 200, bump_cost.text
    assert (await _holding(db_session, created_low["id"])).avg_cost_basis == Decimal(
        "1.50"
    )


async def test_cross_currency_holding_with_non_terminating_fx_never_goes_out_of_sync(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock

    from app.services.currency_converter import CurrencyConverter

    monkeypatch.setattr(
        CurrencyConverter,
        "get_usd_to_mxn_rate",
        AsyncMock(return_value=Decimal("17.15")),
    )
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="NONTERMFX")
    response = await client.post(
        HOLDINGS,
        json={
            "account_id": account.id,
            "asset_id": asset.id,
            "quantity": 10,
            "avg_cost_basis": 100,
            "cost_currency": "MXN",
        },
    )
    assert response.status_code == 200, response.text
    holding_id = response.json()["id"]

    # Subsequent transaction and holding edit must both succeed without 409 holding_out_of_sync.
    buy = await _buy(client, account, asset, quantity="1", key="nonterm-buy")
    assert buy["holding_id"] == holding_id
    edit = await _edit(client, holding_id, quantity=12)
    assert edit.status_code == 200, edit.text
    assert (await _holding(db_session, holding_id)).quantity == Decimal("12")


async def test_post_split_sub_micro_opening_persists_without_500(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="SUBMICRO")
    buy = await _buy(client, account, asset, quantity="1", key="submicro-buy")
    holding_id = buy["holding_id"]
    now = datetime.now(timezone.utc)
    split = await client.post(
        TX,
        headers={"Idempotency-Key": "submicro-split"},
        json={
            "holding_id": holding_id,
            "account_id": account.id,
            "transaction_type": "split",
            "quantity": "10",
            "price_per_unit": "0",
            "executed_at": (now + timedelta(seconds=5)).isoformat(),
        },
    )
    assert split.status_code == 200, split.text

    # Adding +0.000001 post-split requires a 0.0000001 (1e-7) pre-split opening.
    edit = await _edit(client, holding_id, quantity="10.000001", avg_cost_basis="10")
    assert edit.status_code == 200, edit.text
    assert (await _holding(db_session, holding_id)).quantity == Decimal("10.000001")


async def test_full_payload_currency_edit_succeeds_after_profitable_full_sale(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock

    from app.services.currency_converter import CurrencyConverter

    monkeypatch.setattr(
        CurrencyConverter,
        "get_usd_to_mxn_rate",
        AsyncMock(return_value=Decimal("20")),
    )
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="PROFSALE")
    buy1 = await _buy(client, account, asset, quantity="10", key="profsale-buy1")
    holding_id = buy1["holding_id"]
    now = datetime.now(timezone.utc)
    for key, kind, qty, price, offset in (
        ("profsale-sell", "sell", "10", "150", 5),
        ("profsale-buy2", "buy", "5", "100", 10),
    ):
        resp = await client.post(
            TX,
            headers={"Idempotency-Key": key},
            json={
                "holding_id": holding_id,
                "account_id": account.id,
                "transaction_type": kind,
                "quantity": qty,
                "price_per_unit": price,
                "executed_at": (now + timedelta(seconds=offset)).isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text

    # Submitting all fields during MXN conversion matches the dated ledger alone (no opening).
    edit = await _edit(
        client, holding_id, quantity=5, avg_cost_basis=2000, cost_currency="MXN"
    )
    assert edit.status_code == 200, edit.text
    holding = await _holding(db_session, holding_id)
    assert holding.cost_currency == Currency.MXN
    assert holding.avg_cost_basis == Decimal("2000")
    assert not any(t.is_opening for t in await _transactions(db_session, holding_id))


async def test_empty_put_on_closed_holding_returns_422(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="EMPTYPUT")
    buy = await _buy(client, account, asset, quantity="5", key="emptyput-buy")
    holding_id = buy["holding_id"]
    sell = await client.post(
        TX,
        headers={"Idempotency-Key": "emptyput-sell"},
        json={
            "holding_id": holding_id,
            "account_id": account.id,
            "transaction_type": "sell",
            "quantity": "5",
            "price_per_unit": "100",
            "executed_at": (
                datetime.now(timezone.utc) + timedelta(seconds=5)
            ).isoformat(),
        },
    )
    assert sell.status_code == 200, sell.text
    assert (await _edit(client, holding_id)).status_code == 422


async def test_large_mxn_asset_usd_cost_holding_stays_in_sync_at_non_terminating_fx(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock

    from app.models.asset import Market
    from app.services.currency_converter import CurrencyConverter

    monkeypatch.setattr(
        CurrencyConverter,
        "get_usd_to_mxn_rate",
        AsyncMock(return_value=Decimal("17.13")),
    )
    account = await create_test_account(db_session, owner_id=test_user.id)
    bmv_asset = await create_test_asset(
        db_session, symbol="WHALEBMV", currency=Currency.MXN, market=Market.BMV
    )
    created = await client.post(
        HOLDINGS,
        json={
            "account_id": account.id,
            "asset_id": bmv_asset.id,
            "quantity": 1000,
            "avg_cost_basis": 150,
            "cost_currency": "USD",
        },
    )
    assert created.status_code == 200, created.text
    holding_id = created.json()["id"]

    # Subsequent transaction and holding edit must succeed (no 409 holding_out_of_sync).
    buy = await _buy(client, account, bmv_asset, quantity="10", key="whale-bmv-buy")
    assert buy["holding_id"] == holding_id
    edited = await _edit(client, holding_id, quantity=1020)
    assert edited.status_code == 200, edited.text
    assert (await _holding(db_session, holding_id)).quantity == Decimal("1020")


async def test_noop_put_on_legacy_holding_does_not_flush_opening_row(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="NOOPLEG")
    holding = await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=asset.id,
        quantity=Decimal("10"),
        avg_cost_basis=Decimal("100"),
    )

    resp = await _edit(client, holding.id, quantity=10, avg_cost_basis=100)
    assert resp.status_code == 200, resp.text
    assert await _transactions(db_session, holding.id) == []


async def test_echoing_six_decimal_avg_cost_after_three_to_one_split_succeeds(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="SPLIT3")
    buy = await _buy(client, account, asset, quantity="10", key="split3-buy")
    holding_id = buy["holding_id"]
    split = await client.post(
        TX,
        headers={"Idempotency-Key": "split3-split"},
        json={
            "holding_id": holding_id,
            "account_id": account.id,
            "transaction_type": "split",
            "quantity": "3",
            "price_per_unit": "0",
            "executed_at": (
                datetime.now(timezone.utc) + timedelta(seconds=5)
            ).isoformat(),
        },
    )
    assert split.status_code == 200, split.text

    fetched = (await client.get(f"{HOLDINGS}/{holding_id}")).json()
    # Echoing the API-rounded 6-decimal avg_cost_basis (33.333333) must return 200, not 409.
    echo = await _edit(
        client,
        holding_id,
        quantity=fetched["quantity"],
        avg_cost_basis=fetched["avg_cost_basis"],
        cost_currency=fetched["cost_currency"],
    )
    assert echo.status_code == 200, echo.text
