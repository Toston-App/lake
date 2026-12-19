# ruff: noqa: ARG001
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.asset import Currency, Market
from app.models.investment_transaction import TransactionType
from app.models.portfolio_snapshot import PortfolioSnapshot
from app.models.price_history import AssetDailyClose, UsdMxnDailyRate
from app.services import price_history
from app.services.estimated_history import estimate_days
from app.services.ledger_math import OPENING_NOTE
from app.services.portfolio_snapshot import portfolio_today
from app.services.yahoo_finance import YahooFinanceService
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.utils import (
    create_test_account,
    create_test_asset,
    create_test_holding,
    create_test_investment_transaction,
)

PREFIX = "/api/v1/investments/portfolio"


def _day(days_ago: int) -> date:
    return portfolio_today() - timedelta(days=days_ago)


def _at(days_ago: int) -> datetime:
    """Midday of that portfolio day, so it falls inside the day."""
    tz = ZoneInfo(settings.PORTFOLIO_SNAPSHOT_TIMEZONE)
    return datetime.combine(_day(days_ago), time(12), tz)


async def _holding(
    db: AsyncSession,
    user,
    *,
    quantity=Decimal("10"),
    symbol: str = "HIST",
    market: Market = Market.NASDAQ,
):
    account = await create_test_account(db, owner_id=user.id, name="Brokerage")
    asset = await create_test_asset(db, symbol=symbol, market=market)
    holding = await create_test_holding(
        db,
        owner_id=user.id,
        account_id=account.id,
        asset_id=asset.id,
        quantity=quantity,
        avg_cost_basis=Decimal("100"),
    )
    return account, asset, holding


async def _history(
    db: AsyncSession,
    asset_id: int,
    closes: dict[int, str],
    *,
    with_fx: bool = True,
) -> None:
    """Closes by days ago, and optionally a USD/MXN rate of 20 on the same days."""
    for days_ago, close in closes.items():
        db.add(
            AssetDailyClose(
                asset_id=asset_id,
                day=_day(days_ago),
                close=Decimal(close),
                currency=Currency.USD,
            )
        )
        if with_fx:
            existing_rate = (
                await db.execute(
                    select(UsdMxnDailyRate).where(UsdMxnDailyRate.day == _day(days_ago))
                )
            ).scalar_one_or_none()
            if existing_rate is None:
                db.add(UsdMxnDailyRate(day=_day(days_ago), rate=Decimal("20")))
    await db.commit()


async def _opening(db: AsyncSession, user, account, holding, *, quantity, days_ago):
    opening = await create_test_investment_transaction(
        db,
        owner_id=user.id,
        account_id=account.id,
        holding_id=holding.id,
        transaction_type=TransactionType.TRANSFER_IN,
        quantity=quantity,
        price_per_unit=Decimal("100"),
        executed_at=_at(days_ago),
    )
    opening.notes = OPENING_NOTE
    opening.is_opening = True
    db.add(opening)
    await db.commit()
    return opening


async def _performance(client: AsyncClient, **params):
    response = await client.get(f"{PREFIX}/performance", params=params)
    assert response.status_code == 200
    return response.json()


async def test_holding_without_history_is_estimated_from_closes(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, asset, _ = await _holding(db_session, test_user)
    await _history(db_session, asset.id, {3: "90", 2: "110", 1: "120"})

    data = await _performance(client, period="1W")
    points = data["data_points"]
    estimated = [p for p in points if p["estimated"]]
    assert [p["date"] for p in estimated] == [_day(d).isoformat() for d in (3, 2, 1)]
    assert [p["value"] for p in estimated] == [900, 1100, 1200]
    assert all(p["invested"] == 1000 for p in estimated)
    assert data["estimated_excluded_holdings"] == 0
    assert points[-1]["estimated"] is False
    assert points[-1]["date"] == portfolio_today().isoformat()
    # Estimates draw the chart; returns only cover real valuations.
    assert data["start_date"] == portfolio_today().isoformat()
    assert data["absolute_return"] == 0
    assert data["percentage_return"] == 0


async def test_estimate_converts_to_mxn_at_each_days_rate(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, asset, _ = await _holding(db_session, test_user)
    await _history(db_session, asset.id, {2: "110"})

    data = await _performance(client, period="1W", currency="MXN")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert estimated[0]["value"] == 1100 * 20
    assert estimated[0]["invested"] == 1000 * 20


async def test_weekends_reuse_the_last_close(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, asset, _ = await _holding(db_session, test_user)
    await _history(db_session, asset.id, {4: "110"})

    data = await _performance(client, period="1W")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["date"] for p in estimated] == [_day(d).isoformat() for d in (4, 3, 2, 1)]
    assert all(p["value"] == 1100 for p in estimated)


async def test_no_price_history_means_no_estimate(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    await _holding(db_session, test_user)

    data = await _performance(client, period="1W")
    assert len(data["data_points"]) == 1
    assert data["data_points"][0]["estimated"] is False
    assert data["estimated_excluded_holdings"] == 0


async def test_estimate_stops_before_first_snapshot(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, asset, holding = await _holding(db_session, test_user)
    await _history(db_session, asset.id, {5: "90", 4: "95", 3: "100", 2: "110"})
    db_session.add(
        PortfolioSnapshot(
            owner_id=test_user.id,
            snapshot_date=_day(3),
            captured_at=_at(3),
            total_value_usd=Decimal("1000"),
            total_value_mxn=Decimal("20000"),
            total_invested_usd=Decimal("1000"),
            total_invested_mxn=Decimal("0"),
            usd_mxn_rate=Decimal("20"),
            holdings_count=1,
        )
    )
    holding.created_at = _at(10)
    db_session.add(holding)
    await db_session.commit()

    data = await _performance(client, period="1W")
    estimated = [p["date"] for p in data["data_points"] if p["estimated"]]
    assert estimated == [_day(5).isoformat(), _day(4).isoformat()]
    assert data["start_date"] == _day(3).isoformat()


async def test_holding_opened_after_first_valuation_is_not_estimated(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset, holding = await _holding(db_session, test_user)
    await _history(db_session, asset.id, {5: "90", 4: "95", 2: "110"})
    db_session.add(
        PortfolioSnapshot(
            owner_id=test_user.id,
            snapshot_date=_day(3),
            captured_at=_at(3),
            total_value_usd=Decimal("0"),
            total_value_mxn=Decimal("0"),
            total_invested_usd=Decimal("0"),
            total_invested_mxn=Decimal("0"),
            usd_mxn_rate=Decimal("20"),
            holdings_count=0,
        )
    )
    await _opening(
        db_session, test_user, account, holding, quantity=Decimal("10"), days_ago=1
    )

    data = await _performance(client, period="1W")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    # No holding existed before the first snapshot, so no leading $0 points are emitted.
    assert estimated == []


async def test_later_opened_holding_contributes_zero_before_first_snapshot(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, earlier_asset, earlier_holding = await _holding(
        db_session, test_user, symbol="EARLY"
    )
    later_asset = await create_test_asset(db_session, symbol="LATER")
    later_holding = await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=later_asset.id,
        quantity=Decimal("10"),
        avg_cost_basis=Decimal("100"),
    )
    await _history(db_session, earlier_asset.id, {5: "90", 4: "95", 2: "110"})
    await _history(db_session, later_asset.id, {5: "50", 4: "55", 2: "60"})
    db_session.add(
        PortfolioSnapshot(
            owner_id=test_user.id,
            snapshot_date=_day(3),
            captured_at=_at(3),
            total_value_usd=Decimal("1000"),
            total_value_mxn=Decimal("20000"),
            total_invested_usd=Decimal("1000"),
            total_invested_mxn=Decimal("0"),
            usd_mxn_rate=Decimal("20"),
            holdings_count=1,
        )
    )
    await _opening(
        db_session,
        test_user,
        account,
        earlier_holding,
        quantity=Decimal("10"),
        days_ago=4,
    )
    await _opening(
        db_session,
        test_user,
        account,
        later_holding,
        quantity=Decimal("10"),
        days_ago=1,
    )

    data = await _performance(client, period="1W")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["value"] for p in estimated] == [900, 950]


async def test_dated_buy_counts_from_its_date(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset, holding = await _holding(
        db_session, test_user, quantity=Decimal("15")
    )
    await _history(db_session, asset.id, {3: "100", 2: "100", 1: "100"})
    await _opening(
        db_session, test_user, account, holding, quantity=Decimal("10"), days_ago=1
    )
    await create_test_investment_transaction(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        holding_id=holding.id,
        quantity=Decimal("5"),
        price_per_unit=Decimal("100"),
        executed_at=_at(2),
    )

    data = await _performance(client, period="1W")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["value"] for p in estimated] == [1000, 1500, 1500]


async def test_newly_ipod_dated_buy_does_not_clip_earlier_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, older_asset, older_holding = await _holding(
        db_session, test_user, symbol="OLDCO"
    )
    ipo_asset = await create_test_asset(db_session, symbol="NEWIPO")
    ipo_holding = await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=ipo_asset.id,
        quantity=Decimal("5"),
        avg_cost_basis=Decimal("100"),
    )
    # OLDCO has history back to 5 days ago; NEWIPO only starts 2 days ago.
    await _history(
        db_session, older_asset.id, {5: "100", 4: "100", 3: "100", 2: "100", 1: "100"}
    )
    await _history(db_session, ipo_asset.id, {2: "50", 1: "60"})
    await _opening(
        db_session,
        test_user,
        account,
        older_holding,
        quantity=Decimal("10"),
        days_ago=1,
    )
    await create_test_investment_transaction(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        holding_id=ipo_holding.id,
        quantity=Decimal("5"),
        price_per_unit=Decimal("50"),
        executed_at=_at(1),
    )

    data = await _performance(client, period="ALL")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["date"] for p in estimated] == [
        _day(d).isoformat() for d in (5, 4, 3, 2, 1)
    ]
    assert [p["value"] for p in estimated] == [1000, 1000, 1000, 1000, 1300]


async def test_all_usd_portfolio_estimates_without_fx_rates(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    _, asset, _ = await _holding(db_session, test_user, symbol="USDONLY")
    await _history(db_session, asset.id, {3: "90", 2: "110", 1: "120"}, with_fx=False)

    data = await _performance(client, period="1W", currency="USD")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["value"] for p in estimated] == [900, 1100, 1200]


async def test_estimated_excluded_holdings_counts_unpriced_active_holdings(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, stock_asset, _ = await _holding(db_session, test_user, symbol="PRICED")
    await _history(db_session, stock_asset.id, {3: "100", 2: "110", 1: "120"})

    btc = await create_test_asset(db_session, symbol="BTCX", market=Market.CRYPTO)
    await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=btc.id,
        quantity=Decimal("1"),
        avg_cost_basis=Decimal("50000"),
    )
    # Closed unpriced holding should NOT be counted as excluded.
    eth = await create_test_asset(db_session, symbol="ETHX", market=Market.CRYPTO)
    await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=eth.id,
        quantity=Decimal("0"),
        avg_cost_basis=Decimal("0"),
    )

    data = await _performance(client, period="1W")
    assert len([p for p in data["data_points"] if p["estimated"]]) == 3
    assert data["estimated_excluded_holdings"] == 1


async def test_split_values_earlier_units_at_adjusted_closes(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, asset, holding = await _holding(
        db_session, test_user, quantity=Decimal("20")
    )
    # Yahoo closes are split-adjusted: 50 before the 2:1 split is 100 then.
    await _history(db_session, asset.id, {3: "50", 1: "55"})
    await _opening(
        db_session, test_user, account, holding, quantity=Decimal("10"), days_ago=1
    )
    await create_test_investment_transaction(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        holding_id=holding.id,
        transaction_type=TransactionType.SPLIT,
        quantity=Decimal("2"),
        price_per_unit=Decimal("0"),
        executed_at=_at(2),
    )

    data = await _performance(client, period="1W")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["value"] for p in estimated] == [1000, 1000, 1100]


def test_estimate_days_are_weekly_beyond_a_year():
    last = date(2026, 12, 4)
    days = estimate_days(date(2024, 12, 4), last)
    daily = [last - timedelta(days=n) for n in range(365, -1, -1)]
    assert days[-len(daily) :] == daily
    weekly = days[: -len(daily) + 1]
    assert all(b - a == timedelta(days=7) for a, b in pairwise(weekly))
    assert days[0] >= date(2024, 12, 4) > days[0] - timedelta(days=7)


async def _close_count(db: AsyncSession, asset_id: int) -> int:
    return (
        await db.execute(
            select(func.count()).where(AssetDailyClose.asset_id == asset_id)
        )
    ).scalar_one()


async def test_sync_fetches_full_history_then_recent_days(
    db_session: AsyncSession, monkeypatch
):
    asset = await create_test_asset(db_session, symbol="SYNC")
    today = date(2026, 12, 7)
    fetch = AsyncMock(
        return_value=[
            (date(2026, 12, 1), Decimal("10")),
            (date(2026, 12, 2), Decimal("11")),
        ]
    )
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)

    assert (await price_history.sync_asset(db_session, asset, today=today)).written == 2
    assert fetch.await_args.kwargs["start"] is None

    fetch.return_value = [(date(2026, 12, 2), Decimal("12"))]
    await price_history.sync_asset(db_session, asset, today=today)
    assert fetch.await_args.kwargs["start"] == date(2026, 11, 25)
    assert await _close_count(db_session, asset.id) == 2
    closes = await price_history.closes_by_asset(db_session, [asset.id], since=None)
    assert closes[asset.id][-1] == (date(2026, 12, 2), Decimal("12"))

    # Up to date: nothing to fetch.
    fetch.reset_mock()
    outcome = await price_history.sync_asset(db_session, asset, today=date(2026, 12, 3))
    assert outcome.written == 0
    assert outcome.settled is True
    fetch.assert_not_awaited()


async def test_sync_detects_stock_split_and_resyncs_full_history(
    db_session: AsyncSession, monkeypatch
):
    asset = await create_test_asset(db_session, symbol="SPLTSYNC")
    initial = [
        (date(2026, 11, 1), Decimal("200")),
        (date(2026, 12, 1), Decimal("210")),
        (date(2026, 12, 2), Decimal("220")),
    ]
    fetch = AsyncMock(return_value=initial)
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)

    assert (
        await price_history.sync_asset(db_session, asset, today=date(2026, 12, 3))
    ).written == 3

    # After a 2:1 split, Yahoo rescales earlier closes by half.
    rescaled_window = [
        (date(2026, 12, 1), Decimal("105")),
        (date(2026, 12, 2), Decimal("110")),
        (date(2026, 12, 4), Decimal("112")),
    ]
    rescaled_full = [
        (date(2026, 11, 1), Decimal("100")),
        *rescaled_window,
    ]
    fetch.reset_mock()
    fetch.side_effect = [rescaled_window, rescaled_full]

    outcome = await price_history.sync_asset(db_session, asset, today=date(2026, 12, 8))
    assert outcome.written == 4
    assert fetch.await_count == 2
    assert fetch.await_args_list[0].kwargs["start"] == date(2026, 11, 25)
    assert fetch.await_args_list[1].kwargs["start"] is None
    closes = await price_history.closes_by_asset(db_session, [asset.id], since=None)
    assert closes[asset.id] == rescaled_full


async def test_sync_skips_weekend_and_monday_when_friday_close_stored(
    db_session: AsyncSession, monkeypatch
):
    asset = await create_test_asset(db_session, symbol="WKND")
    friday = date(2026, 12, 4)
    fetch = AsyncMock(return_value=[(friday, Decimal("100"))])
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)

    # First sync on Saturday stores Friday's close.
    outcome = await price_history.sync_asset(db_session, asset, today=date(2026, 12, 5))
    assert outcome.written == 1
    assert outcome.settled is True
    fetch.reset_mock()

    # Saturday, Sunday, and Monday all skip because Friday is the last weekday.
    for day in (date(2026, 12, 5), date(2026, 12, 6), date(2026, 12, 7)):
        skip = await price_history.sync_asset(db_session, asset, today=day)
        assert skip.written == 0
        assert skip.settled is True
    fetch.assert_not_awaited()

    # Tuesday fetches Monday's close.
    fetch.return_value = [(friday, Decimal("100")), (date(2026, 12, 7), Decimal("102"))]
    assert (
        await price_history.sync_asset(db_session, asset, today=date(2026, 12, 8))
    ).written == 2
    fetch.assert_awaited_once()


async def test_sync_ignores_intraday_bar_for_today(
    db_session: AsyncSession, monkeypatch
):
    asset = await create_test_asset(db_session, symbol="INTRA")
    today = date(2026, 12, 8)
    fetch = AsyncMock(
        return_value=[
            (date(2026, 12, 7), Decimal("100")),
            (today, Decimal("105")),  # partial intraday bar
        ]
    )
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)

    assert (await price_history.sync_asset(db_session, asset, today=today)).written == 1
    closes = await price_history.closes_by_asset(db_session, [asset.id], since=None)
    assert closes[asset.id] == [(date(2026, 12, 7), Decimal("100"))]


async def test_sync_skips_markets_without_history(
    db_session: AsyncSession, monkeypatch
):
    asset = await create_test_asset(db_session, symbol="CETES28", market=Market.OTC)
    fetch = AsyncMock()
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)

    outcome = await price_history.sync_asset(db_session, asset, today=date(2026, 12, 7))
    assert outcome.written == 0
    assert outcome.settled is True
    fetch.assert_not_awaited()


async def test_sync_usd_mxn_upserts_rates(db_session: AsyncSession, monkeypatch):
    fetch = AsyncMock(return_value=[(date(2026, 12, 1), Decimal("19.5"))])
    monkeypatch.setattr(YahooFinanceService, "get_daily_closes", fetch)

    assert (
        await price_history.sync_usd_mxn(db_session, today=date(2026, 12, 7))
    ).written == 1
    assert fetch.await_args.args == (price_history.USD_MXN_TICKER,)
    rates = await price_history.usd_mxn_rates(db_session, since=None)
    assert rates == [(date(2026, 12, 1), Decimal("19.5"))]


async def test_sync_stores_histories_longer_than_one_query(
    db_session: AsyncSession, monkeypatch
):
    # asyncpg caps a query at 32767 parameters; KO alone has 16,000+ days.
    asset = await create_test_asset(db_session, symbol="LONGHIST")
    closes = [
        (date(1962, 1, 1) + timedelta(days=n), Decimal("1")) for n in range(12_000)
    ]
    monkeypatch.setattr(
        YahooFinanceService, "get_daily_closes", AsyncMock(return_value=closes)
    )

    stored = await price_history.sync_asset(db_session, asset, today=date(2026, 12, 7))
    assert stored.written == 12_000
    assert await _close_count(db_session, asset.id) == 12_000


async def test_empty_zero_quantity_holding_does_not_clip_estimated_history(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, old_asset, _ = await _holding(db_session, test_user, symbol="OLDHIST")
    await _history(
        db_session,
        old_asset.id,
        {5: "100", 4: "100", 3: "100", 2: "100", 1: "100"},
    )
    # Empty 0-quantity holding with recent IPO price history and no transactions.
    empty_asset = await create_test_asset(db_session, symbol="EMPTYIPO")
    await _history(db_session, empty_asset.id, {1: "50"})
    await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=empty_asset.id,
        quantity=Decimal("0"),
        avg_cost_basis=Decimal("0"),
    )

    data = await _performance(client, period="ALL", currency="USD")
    estimated = [p for p in data["data_points"] if p["estimated"]]
    assert [p["date"] for p in estimated] == [
        _day(d).isoformat() for d in (5, 4, 3, 2, 1)
    ]


async def test_unpriced_holding_bought_today_is_not_counted_as_excluded(
    client: AsyncClient, db_session: AsyncSession, test_user, enable_investments
):
    account, stock_asset, _ = await _holding(db_session, test_user, symbol="PRICED2")
    await _history(db_session, stock_asset.id, {3: "100", 2: "110", 1: "120"})

    btc = await create_test_asset(db_session, symbol="BTCTODAY", market=Market.CRYPTO)
    btc_holding = await create_test_holding(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        asset_id=btc.id,
        quantity=Decimal("1"),
        avg_cost_basis=Decimal("50000"),
    )
    # Bought today (before live cutoff, but not held during any estimated day < today).
    await create_test_investment_transaction(
        db_session,
        owner_id=test_user.id,
        account_id=account.id,
        holding_id=btc_holding.id,
        quantity=Decimal("1"),
        price_per_unit=Decimal("50000"),
        executed_at=_at(0),
    )

    data = await _performance(client, period="1W")
    assert len([p for p in data["data_points"] if p["estimated"]]) == 3
    assert data["estimated_excluded_holdings"] == 0


async def test_all_period_fx_query_is_bounded_by_first_estimated_day(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    enable_investments,
    monkeypatch,
):
    _, asset, _ = await _holding(db_session, test_user, symbol="FXBOUND")
    await _history(db_session, asset.id, {3: "100", 2: "110", 1: "120"})

    seen_since: list[date | None] = []
    real_usd_mxn_rates = price_history.usd_mxn_rates

    async def _spy_rates(db, *, since):
        seen_since.append(since)
        return await real_usd_mxn_rates(db, since=since)

    monkeypatch.setattr(price_history, "usd_mxn_rates", _spy_rates)

    data = await _performance(client, period="ALL", currency="MXN")
    assert len([p for p in data["data_points"] if p["estimated"]]) == 3
    assert seen_since == [_day(3)]
