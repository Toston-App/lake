"""Tests for GET /api/v1/places/analytics and GET /api/v1/places/{id}/analytics."""

from datetime import date

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.utils import (
    create_test_account,
    create_test_category,
    create_test_expense,
    create_test_income,
    create_test_place,
    create_test_subcategory,
    create_test_user,
)

PREFIX = "/api/v1/places"


class TestPlacesAnalytics:
    """GET /places/analytics"""

    async def test_empty_state(self, client: AsyncClient):
        resp = await client.get(f"{PREFIX}/analytics")
        assert resp.status_code == 200
        data = resp.json()
        assert data["summary"]["total_spent"] == 0.0
        assert data["summary"]["total_transactions"] == 0
        assert data["summary"]["total_places"] == 0
        assert data["summary"]["active_places"] == 0
        assert data["summary"]["top_place_by_spend"] is None
        assert data["summary"]["most_frequent_place"] is None
        assert data["channel_split"]["online"]["total_spent"] == 0.0
        assert data["channel_split"]["physical"]["total_spent"] == 0.0
        assert data["timeline"] == []
        assert data["places"] == []

    async def test_aggregates_spending_channels_categories_and_unassigned(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        acc = await create_test_account(db_session, owner_id=test_user.id, name="Card")
        groceries = await create_test_category(
            db_session, owner_id=test_user.id, name="Groceries", color="#22C55E"
        )
        shopping = await create_test_category(
            db_session, owner_id=test_user.id, name="Shopping", color="#3B82F6"
        )
        coffee = await create_test_category(
            db_session, owner_id=test_user.id, name="Coffee", color="#F59E0B"
        )

        amazon = await create_test_place(
            db_session, owner_id=test_user.id, name="Amazon", is_online=True
        )
        costco = await create_test_place(
            db_session, owner_id=test_user.id, name="Costco", is_online=False
        )
        starbucks = await create_test_place(
            db_session, owner_id=test_user.id, name="Starbucks", is_online=False
        )
        unused = await create_test_place(
            db_session, owner_id=test_user.id, name="Unused Store", is_online=False
        )

        # Amazon: 2 expenses = 300.0
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=200.0,
            expense_date=date(2026, 2, 10),
            account_id=acc.id,
            category_id=shopping.id,
            place_id=amazon.id,
        )
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=100.0,
            expense_date=date(2026, 3, 5),
            account_id=acc.id,
            category_id=shopping.id,
            place_id=amazon.id,
        )
        # Costco: 1 expense = 500.0
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=500.0,
            expense_date=date(2026, 3, 12),
            account_id=acc.id,
            category_id=groceries.id,
            place_id=costco.id,
        )
        # Starbucks: 3 expenses = 150.0 (most frequent!)
        for day in (1, 8, 15):
            await create_test_expense(
                db_session,
                owner_id=test_user.id,
                amount=50.0,
                expense_date=date(2026, 3, day),
                account_id=acc.id,
                category_id=coffee.id,
                place_id=starbucks.id,
            )
        # Unassigned expense (no place_id) = 50.0
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=50.0,
            expense_date=date(2026, 3, 20),
            account_id=acc.id,
            category_id=coffee.id,
            place_id=None,
        )

        # Other user's data should be isolated
        other_user = await create_test_user(db_session, email="other_place@test.com")
        other_place = await create_test_place(
            db_session, owner_id=other_user.id, name="Other Merchant", is_online=True
        )
        await create_test_expense(
            db_session,
            owner_id=other_user.id,
            amount=9999.0,
            expense_date=date(2026, 3, 10),
            place_id=other_place.id,
        )

        resp = await client.get(f"{PREFIX}/analytics")
        assert resp.status_code == 200
        data = resp.json()

        # Summary checks (tracked = 950, unassigned = 50)
        summary = data["summary"]
        assert summary["total_spent"] == 950.0
        assert summary["total_transactions"] == 6
        assert summary["total_places"] == 4
        assert summary["active_places"] == 3
        assert summary["online_places_count"] == 1
        assert summary["physical_places_count"] == 3
        assert summary["unassigned_spent"] == 50.0
        assert summary["unassigned_transactions"] == 1
        assert summary["tracked_spend_pct"] == 95.0
        assert summary["top_3_concentration_pct"] == 100.0
        assert summary["top_place_by_spend"]["id"] == costco.id
        assert summary["top_place_by_spend"]["total_spent"] == 500.0
        assert summary["most_frequent_place"]["id"] == starbucks.id
        assert summary["most_frequent_place"]["transaction_count"] == 3

        # Channel split checks
        online = data["channel_split"]["online"]
        physical = data["channel_split"]["physical"]
        assert online["total_spent"] == 300.0
        assert online["transaction_count"] == 2
        assert online["average_ticket"] == 150.0
        assert online["place_count"] == 1
        assert online["active_place_count"] == 1
        assert physical["total_spent"] == 650.0
        assert physical["transaction_count"] == 4
        assert physical["average_ticket"] == 162.5
        assert physical["place_count"] == 3
        assert physical["active_place_count"] == 2

        # Places list sorted by spend desc; includes unused place at bottom
        places = data["places"]
        assert [p["name"] for p in places] == [
            "Costco",
            "Amazon",
            "Starbucks",
            "Unused Store",
        ]
        assert places[0]["top_category"]["name"] == "Groceries"
        assert places[1]["top_category"]["name"] == "Shopping"
        assert places[3]["id"] == unused.id
        assert places[3]["total_spent"] == 0.0
        assert places[3]["transaction_count"] == 0

        # Timeline should cover Feb and Mar 2026
        assert len(data["timeline"]) == 2
        assert data["timeline"][0]["bucket"] == "2026-02-01"
        assert data["timeline"][0]["online"] == 200.0
        assert data["timeline"][0]["physical"] == 0.0
        assert data["timeline"][1]["bucket"] == "2026-03-01"
        assert data["timeline"][1]["online"] == 100.0
        assert data["timeline"][1]["physical"] == 650.0

    async def test_date_range_and_previous_period_comparison(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        amazon = await create_test_place(
            db_session, owner_id=test_user.id, name="Amazon", is_online=True
        )
        # Previous period (Feb 1 - Feb 28): 100
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=100.0,
            expense_date=date(2026, 2, 15),
            place_id=amazon.id,
        )
        # Current period (Mar 1 - Mar 28): 150 -> +50%
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=150.0,
            expense_date=date(2026, 3, 10),
            place_id=amazon.id,
        )

        resp = await client.get(
            f"{PREFIX}/analytics",
            params={"start_date": "2026-03-01", "end_date": "2026-03-28"},
        )
        assert resp.status_code == 200
        data = resp.json()

        assert data["period"]["granularity"] == "day"
        assert data["period"]["previous_start_date"] == "2026-02-01"
        assert data["period"]["previous_end_date"] == "2026-02-28"
        assert data["summary"]["total_spent"] == 150.0
        assert data["summary"]["previous_total_spent"] == 100.0
        assert data["summary"]["spend_change_pct"] == 50.0
        assert data["places"][0]["previous_total_spent"] == 100.0
        assert data["places"][0]["spend_change_pct"] == 50.0
        assert len(data["timeline"]) == 28

    async def test_invalid_date_range_returns_400(self, client: AsyncClient):
        resp = await client.get(
            f"{PREFIX}/analytics",
            params={"start_date": "2026-04-10", "end_date": "2026-04-01"},
        )
        assert resp.status_code == 400


class TestPlaceDetailAnalytics:
    """GET /places/{id}/analytics"""

    async def test_place_detail_breakdowns_and_transactions(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        acc1 = await create_test_account(
            db_session, owner_id=test_user.id, name="Visa", color="#111111"
        )
        acc2 = await create_test_account(
            db_session, owner_id=test_user.id, name="Debit", color="#222222"
        )
        cat_food = await create_test_category(
            db_session, owner_id=test_user.id, name="Food", color="#10B981"
        )
        cat_home = await create_test_category(
            db_session, owner_id=test_user.id, name="Home", color="#6366F1"
        )
        sub_refund = await create_test_subcategory(
            db_session,
            owner_id=test_user.id,
            category_id=cat_home.id,
            name="Refunds",
        )
        costco = await create_test_place(
            db_session, owner_id=test_user.id, name="Costco", is_online=False
        )

        # Monday 2026-03-02: Food 300 on Visa
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=300.0,
            expense_date=date(2026, 3, 2),
            description="Weekly groceries",
            account_id=acc1.id,
            category_id=cat_food.id,
            place_id=costco.id,
        )
        # Saturday 2026-03-07: Home 100 on Debit
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=100.0,
            expense_date=date(2026, 3, 7),
            description="Paper towels",
            account_id=acc2.id,
            category_id=cat_home.id,
            place_id=costco.id,
        )
        # Refund income at Costco
        await create_test_income(
            db_session,
            owner_id=test_user.id,
            amount=40.0,
            income_date=date(2026, 3, 8),
            description="Cashback rebate",
            account_id=acc1.id,
            subcategory_id=sub_refund.id,
            place_id=costco.id,
        )

        resp = await client.get(f"{PREFIX}/{costco.id}/analytics")
        assert resp.status_code == 200
        data = resp.json()

        assert data["place"]["id"] == costco.id
        assert data["place"]["total_spent"] == 400.0
        assert data["place"]["transaction_count"] == 2
        assert data["place"]["average_ticket"] == 200.0
        assert data["place"]["min_expense"] == 100.0
        assert data["place"]["max_expense"] == 300.0
        assert data["place"]["total_income"] == 40.0
        assert data["place"]["income_count"] == 1
        assert data["place"]["share_pct"] == 100.0

        # Categories
        assert len(data["categories"]) == 2
        assert data["categories"][0]["name"] == "Food"
        assert data["categories"][0]["share_pct"] == 75.0
        assert data["categories"][1]["name"] == "Home"
        assert data["categories"][1]["share_pct"] == 25.0

        # Accounts
        assert len(data["accounts"]) == 2
        assert data["accounts"][0]["name"] == "Visa"
        assert data["accounts"][0]["total_spent"] == 300.0

        # Day of week: 7 entries (0=Mon has 300, 5=Sat has 100)
        assert len(data["day_of_week"]) == 7
        assert data["day_of_week"][0]["total_spent"] == 300.0
        assert data["day_of_week"][5]["total_spent"] == 100.0

        # Recent transactions (newest first: income Mar 8, expense Mar 7, expense Mar 2)
        txs = data["recent_transactions"]
        assert len(txs) == 3
        assert txs[0]["type"] == "income"
        assert txs[0]["description"] == "Cashback rebate"
        assert txs[1]["type"] == "expense"
        assert txs[1]["description"] == "Paper towels"

    async def test_place_detail_not_found_and_forbidden(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        resp_404 = await client.get(f"{PREFIX}/999999/analytics")
        assert resp_404.status_code == 404

        other_user = await create_test_user(db_session, email="private_place@test.com")
        other_place = await create_test_place(
            db_session, owner_id=other_user.id, name="Private", is_online=True
        )
        resp_403 = await client.get(f"{PREFIX}/{other_place.id}/analytics")
        assert resp_403.status_code == 403


class TestUnassignedExpensesAnalytics:
    async def test_unassigned_analytics_breakdown_and_assignment(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        acc1 = await create_test_account(db_session, owner_id=test_user.id, name="Debit")
        acc2 = await create_test_account(db_session, owner_id=test_user.id, name="Amex")
        cat_food = await create_test_category(
            db_session, owner_id=test_user.id, name="Food", color="#22c55e"
        )
        cat_travel = await create_test_category(
            db_session, owner_id=test_user.id, name="Travel", color="#3b82f6"
        )
        amazon = await create_test_place(
            db_session, owner_id=test_user.id, name="Amazon", is_online=True
        )

        # Linked expense (200)
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=200.0,
            expense_date=date(2026, 4, 1),
            description="Headphones",
            account_id=acc1.id,
            category_id=cat_food.id,
            place_id=amazon.id,
        )
        # Unassigned expenses (150 + 50 = 200 -> 50% of 400 total)
        unassigned_1 = await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=150.0,
            expense_date=date(2026, 4, 10),
            description="Airport taxi",
            account_id=acc2.id,
            category_id=cat_travel.id,
            place_id=None,
        )
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=50.0,
            expense_date=date(2026, 4, 5),
            description="Corner bakery",
            account_id=acc1.id,
            category_id=cat_food.id,
            place_id=None,
        )

        resp = await client.get(f"{PREFIX}/unassigned-analytics")
        assert resp.status_code == 200
        data = resp.json()

        assert data["total_spent"] == 200.0
        assert data["transaction_count"] == 2
        assert data["average_ticket"] == 100.0
        assert data["min_expense"] == 50.0
        assert data["max_expense"] == 150.0
        assert data["share_of_all_spend_pct"] == 50.0
        assert data["first_transaction_date"] == "2026-04-05"
        assert data["last_transaction_date"] == "2026-04-10"

        assert len(data["categories"]) == 2
        assert data["categories"][0]["name"] == "Travel"
        assert data["categories"][0]["share_pct"] == 75.0

        assert len(data["accounts"]) == 2
        assert data["accounts"][0]["name"] == "Amex"
        assert data["accounts"][0]["total_spent"] == 150.0

        txs = data["transactions"]
        assert len(txs) == 2
        assert txs[0]["id"] == unassigned_1.id
        assert txs[0]["description"] == "Airport taxi"
        assert txs[1]["description"] == "Corner bakery"

        # Assign a place to unassigned_1 and verify it disappears from unassigned analytics
        update_resp = await client.put(
            f"/api/v1/expenses/{unassigned_1.id}",
            json={"place_id": amazon.id},
        )
        assert update_resp.status_code == 200

        after_resp = await client.get(f"{PREFIX}/unassigned-analytics")
        assert after_resp.status_code == 200
        after = after_resp.json()
        assert after["transaction_count"] == 1
        assert after["total_spent"] == 50.0
        assert len(after["transactions"]) == 1
        assert after["transactions"][0]["description"] == "Corner bakery"

    async def test_unassigned_analytics_date_filter_and_empty(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=80.0,
            expense_date=date(2026, 1, 15),
            description="Old unlinked",
            place_id=None,
        )

        resp = await client.get(
            f"{PREFIX}/unassigned-analytics",
            params={"start_date": "2026-02-01", "end_date": "2026-02-28"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["transaction_count"] == 0
        assert data["total_spent"] == 0.0
        assert data["transactions"] == []

    async def test_bounded_range_over_120_months_still_returns_timeline(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        place = await create_test_place(
            db_session, owner_id=test_user.id, name="Spotify", is_online=True
        )

        await create_test_expense(
            db_session,
            owner_id=test_user.id,
            amount=15.0,
            expense_date=date(2020, 6, 10),
            description="Spotify",
            place_id=place.id,
        )

        # > 120 months span
        params = {"start_date": "2010-01-01", "end_date": "2026-12-31"}
        overview = await client.get(f"{PREFIX}/analytics", params=params)
        assert overview.status_code == 200
        assert len(overview.json()["timeline"]) == 1
        assert overview.json()["timeline"][0]["bucket"] == "2020-06-01"

        detail = await client.get(f"{PREFIX}/{place.id}/analytics", params=params)
        assert detail.status_code == 200
        assert len(detail.json()["timeline"]) == 1
        assert detail.json()["timeline"][0]["bucket"] == "2020-06-01"
