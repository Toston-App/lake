# ruff: noqa: ARG001
"""Ledger changes rewrite the stored portfolio snapshots they affect."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.models.asset import Currency
from app.models.portfolio_snapshot import PortfolioSnapshot, PortfolioSnapshotHolding
from app.models.price_history import AssetDailyClose
from app.services.snapshot_history import rebuild_owner
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tests.utils import (
    create_test_account,
    create_test_asset,
    create_test_asset_price,
    create_test_holding,
)

TX = "/api/v1/investments/transactions"
HOLDINGS = "/api/v1/investments/holdings"
NOW = datetime.now(timezone.utc)
RATE = Decimal("18")


def _ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


async def _snapshot(
    db: AsyncSession,
    user,
    *,
    days_ago: int,
    rows: list[tuple[int, int, Decimal, Decimal]] = (),
    invested_usd: Decimal = Decimal("0"),
) -> int:
    """A stored snapshot with (holding_id, asset_id, quantity, value_usd) rows."""
    total = sum((value for *_, value in rows), Decimal("0"))
    snapshot = PortfolioSnapshot(
        owner_id=user.id,
        snapshot_date=date.today() - timedelta(days=days_ago),
        captured_at=_ago(days_ago),
        total_value_usd=total,
        total_value_mxn=total * RATE,
        total_invested_usd=invested_usd,
        total_invested_mxn=Decimal("0"),
        usd_mxn_rate=RATE,
        holdings_count=len(rows),
        positions=[
            PortfolioSnapshotHolding(
                holding_id=holding_id,
                asset_id=asset_id,
                quantity=quantity,
                value_usd=value,
                value_mxn=value * RATE,
            )
            for holding_id, asset_id, quantity, value in rows
        ],
    )
    db.add(snapshot)
    await db.commit()
    return snapshot.id


async def _history(db: AsyncSession, user) -> dict[int, PortfolioSnapshot]:
    """Snapshots keyed by days ago."""
    result = await db.execute(
        select(PortfolioSnapshot)
        .where(PortfolioSnapshot.owner_id == user.id)
        .options(selectinload(PortfolioSnapshot.positions))
        .execution_options(populate_existing=True)
    )
    return {(date.today() - s.snapshot_date).days: s for s in result.scalars().all()}


def _quantity(snapshot: PortfolioSnapshot, holding_id: int) -> Decimal | None:
    row = next((p for p in snapshot.positions if p.holding_id == holding_id), None)
    return row.quantity if row else None


async def _record(
    client: AsyncClient, holding_id: int, account_id: int, kind: str, **fields
) -> dict:
    days_ago = fields.pop("days_ago")
    body = {
        "holding_id": holding_id,
        "account_id": account_id,
        "transaction_type": kind,
        "quantity": "1",
        "price_per_unit": "100",
        "executed_at": _ago(days_ago).isoformat(),
        **fields,
    }
    response = await client.post(
        TX, headers={"Idempotency-Key": uuid.uuid4().hex}, json=body
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _position(db: AsyncSession, user, symbol: str):
    """A holding of 10 units bought 20 days ago at 100, with three snapshots
    (15, 10 and 5 days ago) pricing it at 100, 110 and 120."""
    account = await create_test_account(db, owner_id=user.id)
    asset = await create_test_asset(db, symbol=symbol)
    holding = await create_test_holding(
        db,
        owner_id=user.id,
        account_id=account.id,
        asset_id=asset.id,
        quantity=Decimal("0"),
        avg_cost_basis=Decimal("0"),
    )
    return account, asset, holding


async def _with_history(client, db, user, symbol: str):
    account, asset, holding = await _position(db, user, symbol)
    await _record(client, holding.id, account.id, "buy", quantity="10", days_ago=20)
    for days_ago, price in ((15, 100), (10, 110), (5, 120)):
        await _snapshot(
            db,
            user,
            days_ago=days_ago,
            rows=[(holding.id, asset.id, Decimal("10"), Decimal(price) * 10)],
            invested_usd=Decimal("1000"),
        )
    return account, asset, holding


async def test_backdated_buy_edit_and_delete_rewrite_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, _, holding = await _with_history(client, db_session, test_user, "HIST")

    # A buy of 5 dated 12 days ago: the last two days hold 15 at their price.
    buy = await _record(
        client, holding.id, account.id, "buy", quantity="5", days_ago=12
    )
    history = await _history(db_session, test_user)
    assert _quantity(history[15], holding.id) == Decimal("10")
    assert history[15].total_value_usd == Decimal("1000")
    assert _quantity(history[10], holding.id) == Decimal("15")
    assert history[10].total_value_usd == Decimal("1650")
    assert history[10].total_value_mxn == Decimal("1650") * RATE
    assert history[5].total_value_usd == Decimal("1800")
    assert history[5].total_invested_usd == Decimal("1500")

    # Moved to 16 days ago: the first day now holds it too.
    moved = await client.put(
        f"{TX}/{buy['id']}", json={"executed_at": _ago(16).isoformat()}
    )
    assert moved.status_code == 200, moved.text
    history = await _history(db_session, test_user)
    assert _quantity(history[15], holding.id) == Decimal("15")
    assert history[15].total_value_usd == Decimal("1500")
    assert history[15].total_invested_usd == Decimal("1500")

    # Deleted: the history is back to the original 10 units.
    assert (await client.delete(f"{TX}/{buy['id']}")).status_code == 200
    history = await _history(db_session, test_user)
    for days_ago, value in ((15, 1000), (10, 1100), (5, 1200)):
        assert _quantity(history[days_ago], holding.id) == Decimal("10")
        assert history[days_ago].total_value_usd == Decimal(value)
        assert history[days_ago].total_invested_usd == Decimal("1000")


async def test_deleting_a_holding_removes_it_from_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, _, holding = await _with_history(client, db_session, test_user, "HISTDEL")

    assert (await client.delete(f"{HOLDINGS}/{holding.id}")).status_code == 200

    for snapshot in (await _history(db_session, test_user)).values():
        assert snapshot.positions == []
        assert snapshot.holdings_count == 0
        assert snapshot.total_value_usd == 0
        assert snapshot.total_value_mxn == 0
        assert snapshot.total_invested_usd == 0


async def test_day_without_the_holding_is_priced_from_price_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset, holding = await _position(db_session, test_user, "HISTPRICE")
    await _snapshot(db_session, test_user, days_ago=10)
    await _snapshot(db_session, test_user, days_ago=8)
    await create_test_asset_price(
        db_session, asset_id=asset.id, price=Decimal("90"), fetched_at=_ago(11)
    )

    await _record(client, holding.id, account.id, "buy", quantity="10", days_ago=12)

    history = await _history(db_session, test_user)
    assert _quantity(history[10], holding.id) == Decimal("10")
    assert history[10].holdings_count == 1
    assert history[10].total_value_usd == Decimal("900")
    assert history[10].total_invested_usd == Decimal("1000")
    # The price is more than a week older than this day: left out.
    await _snapshot(db_session, test_user, days_ago=1)
    await _record(client, holding.id, account.id, "buy", quantity="1", days_ago=2)
    history = await _history(db_session, test_user)
    assert history[1].positions == []
    assert history[1].holdings_count == 0
    assert history[1].total_invested_usd == 0


async def test_backdated_buy_falls_back_to_daily_close_with_split_scaling(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset, holding = await _position(db_session, test_user, "HISTDAILY")
    await _record(client, holding.id, account.id, "buy", quantity="10", days_ago=12)
    await _record(
        client,
        holding.id,
        account.id,
        "split",
        quantity="2",
        price_per_unit="0",
        days_ago=5,
    )

    # Empty snapshot 10 days ago (before the split) and no AssetPrice row;
    # only a split-adjusted daily close ($50 after the 2:1 split means $100
    # per pre-split share 10 days ago).
    await _snapshot(db_session, test_user, days_ago=10)
    db_session.add(
        AssetDailyClose(
            asset_id=asset.id,
            day=date.today() - timedelta(days=10),
            close=Decimal("50"),
            currency=Currency.USD,
        )
    )
    await db_session.commit()

    # Backdated buy at 11 days ago rewrites snapshot 10 days ago using the
    # AssetDailyClose fallback scaled by final_split_factor / position.split_factor.
    await _record(client, holding.id, account.id, "buy", quantity="2", days_ago=11)
    history = await _history(db_session, test_user)
    assert _quantity(history[10], holding.id) == Decimal("12")
    assert history[10].holdings_count == 1
    # 12 pre-split shares × ($50 split-adjusted close × 2) = $1,200.
    assert history[10].total_value_usd == Decimal("1200")
    assert history[10].total_invested_usd == Decimal("1200")


async def test_legacy_snapshot_old_costs_uses_pre_edit_avg_cost(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account = await create_test_account(db_session, owner_id=test_user.id)
    asset = await create_test_asset(db_session, symbol="HISTOLDCOST")
    created = (
        await client.post(
            HOLDINGS,
            json={
                "account_id": account.id,
                "asset_id": asset.id,
                "quantity": 10,
                "avg_cost_basis": 100,
            },
        )
    ).json()
    # Snapshot has a legacy mismatched row (qty 5 vs ledger qty 10) plus another
    # holding's $1,000 cost, so total_invested_usd = 500 + 1000 = 1500.
    await _snapshot(
        db_session,
        test_user,
        days_ago=0,
        rows=[(created["id"], asset.id, Decimal("5"), Decimal("500"))],
        invested_usd=Decimal("1500"),
    )
    # Move snapshot captured_at slightly into the future so it's >= opening executed_at.
    snap = (await _history(db_session, test_user))[0]
    snap.captured_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    db_session.add(snap)
    await db_session.commit()

    # Change avg_cost_basis from 100 -> 200 (new cost for 10 units = 2000).
    # Legacy row's old cost must be subtracted using PRE-edit avg cost (5 * 100 = 500),
    # leaving 1500 - 500 + 2000 = 3000 (not 1500 - 1000 + 2000 = 2500).
    response = await client.put(
        f"{HOLDINGS}/{created['id']}", json={"avg_cost_basis": 200}
    )
    assert response.status_code == 200, response.text
    updated = (await _history(db_session, test_user))[0]
    assert updated.total_invested_usd == Decimal("3000")


async def test_backdated_split_keeps_the_day_value(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, _, holding = await _with_history(
        client, db_session, test_user, "HISTSPLIT"
    )

    await _record(client, holding.id, account.id, "split", quantity="2", days_ago=7)

    history = await _history(db_session, test_user)
    assert _quantity(history[10], holding.id) == Decimal("10")
    assert _quantity(history[5], holding.id) == Decimal("20")
    assert history[5].total_value_usd == Decimal("1200")
    assert history[5].total_invested_usd == Decimal("1000")


async def test_rebuild_owner_drops_deleted_holdings_and_recomputes_cost(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset, holding = await _position(db_session, test_user, "HISTREB")
    await _record(client, holding.id, account.id, "buy", quantity="10", days_ago=20)
    # A holding deleted before history followed the ledger left its rows.
    await _snapshot(
        db_session,
        test_user,
        days_ago=5,
        rows=[
            (holding.id, asset.id, Decimal("10"), Decimal("1200")),
            (999_999, asset.id, Decimal("3"), Decimal("500")),
        ],
        invested_usd=Decimal("1300"),
    )

    report = await rebuild_owner(db_session, test_user.id, fallback_rate=RATE)
    await db_session.commit()

    assert report.orphan_rows_removed == 1
    assert report.skipped_holdings == []
    snapshot = (await _history(db_session, test_user))[5]
    assert [p.holding_id for p in snapshot.positions] == [holding.id]
    assert snapshot.holdings_count == 1
    assert snapshot.total_value_usd == Decimal("1200")
    assert snapshot.total_invested_usd == Decimal("1000")

    # Running it again changes nothing.
    await rebuild_owner(db_session, test_user.id, fallback_rate=RATE)
    await db_session.commit()
    again = (await _history(db_session, test_user))[5]
    assert again.total_value_usd == Decimal("1200")
    assert again.total_invested_usd == Decimal("1000")


async def test_change_after_the_last_snapshot_touches_nothing(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, _, holding = await _with_history(client, db_session, test_user, "HISTNEW")
    await _record(client, holding.id, account.id, "buy", quantity="5", days_ago=3)
    history = await _history(db_session, test_user)
    assert history[5].total_value_usd == Decimal("1200")
    assert _quantity(history[5], holding.id) == Decimal("10")


async def test_all_ledger_mutations_obey_strict_for_update_lock_order(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    """Every ledger write path must lock in order:
    Holding → PortfolioSnapshot → Account → User (preventing AB-BA deadlocks)."""
    import re

    from sqlalchemy import event

    lock_rank = {"holding": 0, "portfolio_snapshot": 1, "account": 2, "user": 3}
    recorded_locks: list[str] = []

    def _capture_for_update(_conn, _cursor, statement, *_args):
        if "FOR UPDATE" not in statement.upper():
            return
        match = re.search(r"FROM\s+\"?([a-zA-Z_]+)\"?", statement, re.IGNORECASE)
        if match:
            table = match.group(1).lower()
            if table in lock_rank:
                recorded_locks.append(table)

    def _assert_monotone_locks(label: str) -> None:
        ranks = [lock_rank[t] for t in recorded_locks]
        assert ranks == sorted(ranks), (
            f"{label} violated lock order Holding → PortfolioSnapshot → Account → User: "
            f"{recorded_locks}"
        )

    account = await create_test_account(db_session, owner_id=test_user.id)
    account.current_balance = 100000
    test_user.balance_total = 100000
    db_session.add_all([account, test_user])
    await db_session.commit()

    asset = await create_test_asset(db_session, symbol="LOCKORD")
    await _snapshot(db_session, test_user, days_ago=10)

    sync_engine = db_session.bind.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _capture_for_update)
    try:
        # 1. POST /transactions/with-asset (new holding + cash + snapshot)
        recorded_locks.clear()
        created = await client.post(
            f"{TX}/with-asset",
            headers={"Idempotency-Key": "lock-order-create"},
            json={
                "asset_id": asset.id,
                "account_id": account.id,
                "transaction_type": "buy",
                "quantity": "10",
                "price_per_unit": "100",
                "affects_cash_balance": True,
                "executed_at": _ago(15).isoformat(),
            },
        )
        assert created.status_code == 200, created.text
        _assert_monotone_locks("POST /transactions/with-asset")
        assert "portfolio_snapshot" in recorded_locks and "account" in recorded_locks
        holding_id = created.json()["holding_id"]

        # 2. POST /transactions (existing holding + cash + snapshot)
        recorded_locks.clear()
        buy2 = await _record(
            client,
            holding_id,
            account.id,
            "buy",
            quantity="5",
            affects_cash_balance=True,
            days_ago=12,
        )
        _assert_monotone_locks("POST /transactions")
        assert "portfolio_snapshot" in recorded_locks and "account" in recorded_locks

        # 3. PUT /transactions/{id}
        recorded_locks.clear()
        edited = await client.put(
            f"{TX}/{buy2['id']}",
            json={"quantity": "6", "executed_at": _ago(13).isoformat()},
        )
        assert edited.status_code == 200, edited.text
        _assert_monotone_locks("PUT /transactions/{id}")
        assert "portfolio_snapshot" in recorded_locks and "account" in recorded_locks

        # 4. PUT /holdings/{id}
        recorded_locks.clear()
        put_holding = await client.put(
            f"{HOLDINGS}/{holding_id}", json={"quantity": 20, "avg_cost_basis": 100}
        )
        assert put_holding.status_code == 200, put_holding.text
        _assert_monotone_locks("PUT /holdings/{id}")
        assert "portfolio_snapshot" in recorded_locks and "account" in recorded_locks

        # 5. DELETE /transactions/{id}
        recorded_locks.clear()
        deleted_tx = await client.delete(f"{TX}/{buy2['id']}")
        assert deleted_tx.status_code == 200, deleted_tx.text
        _assert_monotone_locks("DELETE /transactions/{id}")
        assert "portfolio_snapshot" in recorded_locks and "account" in recorded_locks

        # 6. DELETE /holdings/{id}
        recorded_locks.clear()
        deleted_holding = await client.delete(f"{HOLDINGS}/{holding_id}")
        assert deleted_holding.status_code == 200, deleted_holding.text
        _assert_monotone_locks("DELETE /holdings/{id}")
        assert "portfolio_snapshot" in recorded_locks and "account" in recorded_locks
    finally:
        event.remove(sync_engine, "before_cursor_execute", _capture_for_update)
