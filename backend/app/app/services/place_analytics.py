"""Analytics aggregations for user places (merchants/sites)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

from sqlalchemy import and_, desc, extract, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.models.account import Account
from app.models.category import Category
from app.models.expense import Expense
from app.models.income import Income
from app.models.place import Place
from app.models.subcategory import Subcategory
from app.schemas.place import (
    PlaceAccountBreakdown,
    PlaceAnalyticsItem,
    PlaceAnalyticsPeriod,
    PlaceAnalyticsSummary,
    PlaceCategoryBreakdown,
    PlaceChannelSplit,
    PlaceChannelStats,
    PlaceDayOfWeekPoint,
    PlaceDetailAnalyticsResponse,
    PlaceDetailTimelinePoint,
    PlaceHighlight,
    PlacesAnalyticsResponse,
    PlaceTimelinePoint,
    PlaceTransactionItem,
    UnassignedExpensesAnalyticsResponse,
)
from app.services import catalog as catalog_service
from app.services.errors import DomainError, NotFoundError
from app.utilities.redis import get_cached, store_cached

PLACES_CACHE_PREFIX = "places_analytics"

DAILY_GRANULARITY_MAX_DAYS = 45
MAX_FILLED_MONTH_BUCKETS = 120
RECENT_TRANSACTIONS_LIMIT = 25
UNASSIGNED_TRANSACTIONS_DEFAULT_LIMIT = 100
UNCATEGORIZED_LABEL = "Uncategorized"
UNASSIGNED_ACCOUNT_LABEL = "Unassigned"


@dataclass(frozen=True)
class _ResolvedPeriod:
    start_date: date | None
    end_date: date | None
    previous_start_date: date | None
    previous_end_date: date | None
    granularity: Literal["day", "month"]

    def to_schema(self) -> PlaceAnalyticsPeriod:
        return PlaceAnalyticsPeriod(
            start_date=self.start_date,
            end_date=self.end_date,
            previous_start_date=self.previous_start_date,
            previous_end_date=self.previous_end_date,
            granularity=self.granularity,
        )


def _resolve_period(start_date: date | None, end_date: date | None) -> _ResolvedPeriod:
    if start_date and end_date:
        if start_date > end_date:
            raise DomainError("start_date must be on or before end_date")
        span_days = (end_date - start_date).days + 1
        previous_end = start_date - timedelta(days=1)
        previous_start = previous_end - timedelta(days=span_days - 1)
        granularity: Literal["day", "month"] = (
            "day" if span_days <= DAILY_GRANULARITY_MAX_DAYS else "month"
        )
        return _ResolvedPeriod(
            start_date=start_date,
            end_date=end_date,
            previous_start_date=previous_start,
            previous_end_date=previous_end,
            granularity=granularity,
        )

    return _ResolvedPeriod(
        start_date=start_date,
        end_date=end_date,
        previous_start_date=None,
        previous_end_date=None,
        granularity="month",
    )


def _to_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _month_start(d: date) -> date:
    return date(d.year, d.month, 1)


def _next_month(d: date) -> date:
    if d.month == 12:
        return date(d.year + 1, 1, 1)
    return date(d.year, d.month + 1, 1)


def _iter_buckets(
    granularity: Literal["day", "month"],
    first_bucket: date,
    last_bucket: date,
) -> list[date]:
    buckets: list[date] = []
    if granularity == "day":
        current = first_bucket
        while current <= last_bucket:
            buckets.append(current)
            current += timedelta(days=1)
        return buckets

    current = _month_start(first_bucket)
    end = _month_start(last_bucket)
    while current <= end:
        buckets.append(current)
        if len(buckets) > MAX_FILLED_MONTH_BUCKETS:
            return []
        current = _next_month(current)
    return buckets


def _pct(part: float, total: float) -> float:
    if total <= 0:
        return 0.0
    return round((part / total) * 100.0, 1)


def _change_pct(current: float, previous: float | None) -> float | None:
    if previous is None or previous <= 0:
        return None
    return round(((current - previous) / previous) * 100.0, 1)


def _expense_filters(
    owner_id: int,
    start_date: date | None,
    end_date: date | None,
    account_id: int | None,
    place_id: int | None = None,
) -> list:
    conditions = [Expense.owner_id == owner_id]
    if start_date is not None:
        conditions.append(Expense.date >= start_date)
    if end_date is not None:
        conditions.append(Expense.date <= end_date)
    if account_id is not None:
        conditions.append(Expense.account_id == account_id)
    if place_id is not None:
        conditions.append(Expense.place_id == place_id)
    return conditions


def _income_filters(
    owner_id: int,
    start_date: date | None,
    end_date: date | None,
    account_id: int | None,
    place_id: int | None = None,
) -> list:
    conditions = [Income.owner_id == owner_id]
    if start_date is not None:
        conditions.append(Income.date >= start_date)
    if end_date is not None:
        conditions.append(Income.date <= end_date)
    if account_id is not None:
        conditions.append(Income.account_id == account_id)
    if place_id is not None:
        conditions.append(Income.place_id == place_id)
    return conditions


async def _require_account(
    db: AsyncSession, user: models.User, account_id: int | None
) -> None:
    if account_id is None:
        return
    account = await crud.account.get(db=db, id=account_id)
    if not account or (
        not crud.user.is_superuser(user) and account.owner_id != user.id
    ):
        raise NotFoundError("Account not found")


def _to_highlight(item: PlaceAnalyticsItem) -> PlaceHighlight:
    return PlaceHighlight(
        id=item.id,
        name=item.name,
        is_online=item.is_online,
        domain=item.domain,
        logo_url=item.logo_url,
        total_spent=item.total_spent,
        transaction_count=item.transaction_count,
        average_ticket=item.average_ticket,
        share_pct=item.share_pct,
    )


async def get_places_analytics(
    db: AsyncSession,
    user: models.User,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    account_id: int | None = None,
) -> PlacesAnalyticsResponse:
    """Compute spending, frequency, channel split, and timeline analytics across user's places."""
    period = _resolve_period(start_date, end_date)
    await _require_account(db, user, account_id)

    owner_id = user.id
    cache_key = f"{start_date or 'all'}:{end_date or 'all'}:acc:{account_id or 'all'}"
    cached = await get_cached(PLACES_CACHE_PREFIX, owner_id, "overview", cache_key)
    if cached:
        return PlacesAnalyticsResponse.model_validate(cached)

    # 1. Fetch all places owned by user
    places_result = await db.execute(
        select(Place).where(Place.owner_id == owner_id).order_by(Place.name, Place.id)
    )
    user_places: list[Place] = list(places_result.scalars().all())
    places_by_id = {p.id: p for p in user_places}

    # 2. Aggregate expenses by place_id (merging current + previous period in 1 scan when bounded)
    expense_conds = _expense_filters(owner_id, start_date, end_date, account_id)
    prev_expense_by_place: dict[int, float] | None = None

    if period.previous_start_date and period.previous_end_date and start_date and end_date:
        combined_conds = _expense_filters(
            owner_id, period.previous_start_date, end_date, account_id
        )
        cur_filter = and_(Expense.date >= start_date, Expense.date <= end_date)
        prev_filter = and_(
            Expense.date >= period.previous_start_date,
            Expense.date <= period.previous_end_date,
        )
        expense_agg_rows = await db.execute(
            select(
                Expense.place_id,
                func.coalesce(func.sum(Expense.amount).filter(cur_filter), 0.0).label(
                    "total_spent"
                ),
                func.count(Expense.id).filter(cur_filter).label("tx_count"),
                func.min(Expense.amount).filter(cur_filter).label("min_amount"),
                func.max(Expense.amount).filter(cur_filter).label("max_amount"),
                func.min(Expense.date).filter(cur_filter).label("first_date"),
                func.max(Expense.date).filter(cur_filter).label("last_date"),
                func.coalesce(func.sum(Expense.amount).filter(prev_filter), 0.0).label(
                    "prev_spent"
                ),
            )
            .where(and_(*combined_conds))
            .group_by(Expense.place_id)
        )
        prev_expense_by_place = {}
    else:
        expense_agg_rows = await db.execute(
            select(
                Expense.place_id,
                func.coalesce(func.sum(Expense.amount), 0.0).label("total_spent"),
                func.count(Expense.id).label("tx_count"),
                func.min(Expense.amount).label("min_amount"),
                func.max(Expense.amount).label("max_amount"),
                func.min(Expense.date).label("first_date"),
                func.max(Expense.date).label("last_date"),
            )
            .where(and_(*expense_conds))
            .group_by(Expense.place_id)
        )

    expense_stats: dict[int, dict] = {}
    unassigned_spent = 0.0
    unassigned_transactions = 0
    for row in expense_agg_rows.all():
        pid = row.place_id
        amount = round(float(row.total_spent or 0.0), 2)
        count = int(row.tx_count or 0)
        if prev_expense_by_place is not None and pid is not None and pid in places_by_id:
            prev_val = round(float(row.prev_spent or 0.0), 2)
            if prev_val > 0:
                prev_expense_by_place[pid] = prev_val
        if count == 0:
            continue
        if pid is None or pid not in places_by_id:
            unassigned_spent += amount
            unassigned_transactions += count
        else:
            expense_stats[pid] = {
                "total_spent": amount,
                "tx_count": count,
                "min_amount": round(float(row.min_amount), 2)
                if row.min_amount is not None
                else None,
                "max_amount": round(float(row.max_amount), 2)
                if row.max_amount is not None
                else None,
                "first_date": row.first_date,
                "last_date": row.last_date,
            }

    unassigned_spent = round(unassigned_spent, 2)

    # 3. Aggregate incomes by place_id
    income_conds = _income_filters(owner_id, start_date, end_date, account_id)
    income_agg_rows = await db.execute(
        select(
            Income.place_id,
            func.coalesce(func.sum(Income.amount), 0.0).label("total_income"),
            func.count(Income.id).label("tx_count"),
        )
        .where(and_(*income_conds, Income.place_id.is_not(None)))
        .group_by(Income.place_id)
    )
    income_stats: dict[int, tuple[float, int]] = {
        row.place_id: (round(float(row.total_income or 0.0), 2), int(row.tx_count or 0))
        for row in income_agg_rows.all()
        if row.place_id in places_by_id
    }

    has_tracked_expenses = bool(expense_stats)

    # 4. Top category per place (skip when no tracked expenses in period)
    top_cat_by_place: dict[int, PlaceCategoryBreakdown] = {}
    if has_tracked_expenses:
        cat_rows = await db.execute(
            select(
                Expense.place_id,
                Expense.category_id,
                Category.name.label("cat_name"),
                Category.color.label("cat_color"),
                Category.icon.label("cat_icon"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("cat_spent"),
                func.count(Expense.id).label("cat_count"),
            )
            .outerjoin(Category, Expense.category_id == Category.id)
            .where(and_(*expense_conds, Expense.place_id.is_not(None)))
            .group_by(
                Expense.place_id,
                Expense.category_id,
                Category.name,
                Category.color,
                Category.icon,
            )
        )

        for row in cat_rows.all():
            pid = row.place_id
            if pid not in places_by_id:
                continue
            place_total = expense_stats.get(pid, {}).get("total_spent", 0.0)
            cat_spent = round(float(row.cat_spent or 0.0), 2)
            cat_count = int(row.cat_count or 0)
            existing = top_cat_by_place.get(pid)
            if existing is None or (cat_spent, cat_count) > (
                existing.total_spent,
                existing.transaction_count,
            ):
                top_cat_by_place[pid] = PlaceCategoryBreakdown(
                    id=row.category_id,
                    name=row.cat_name or UNCATEGORIZED_LABEL,
                    color=row.cat_color,
                    icon=row.cat_icon,
                    total_spent=cat_spent,
                    transaction_count=cat_count,
                    share_pct=_pct(cat_spent, place_total),
                )

    # 5. Timeline (online vs physical over time; skip DB query when no tracked expenses)
    timeline_map: dict[date, dict[str, float | int]] = {}
    if has_tracked_expenses:
        bucket_expr = (
            Expense.date
            if period.granularity == "day"
            else func.date_trunc(literal_column("'month'"), Expense.date)
        )
        timeline_rows = await db.execute(
            select(
                bucket_expr.label("bucket"),
                Place.is_online.label("is_online"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("spent"),
                func.count(Expense.id).label("tx_count"),
            )
            .join(Place, Expense.place_id == Place.id)
            .where(and_(*expense_conds, Place.owner_id == owner_id))
            .group_by(bucket_expr, Place.is_online)
            .order_by(bucket_expr)
        )

        for row in timeline_rows.all():
            if row.bucket is None:
                continue
            b_date = _to_date(row.bucket)
            if period.granularity == "month":
                b_date = _month_start(b_date)
            entry = timeline_map.setdefault(
                b_date, {"online": 0.0, "physical": 0.0, "count": 0}
            )
            amount = float(row.spent or 0.0)
            if row.is_online:
                entry["online"] = float(entry["online"]) + amount
            else:
                entry["physical"] = float(entry["physical"]) + amount
            entry["count"] = int(entry["count"]) + int(row.tx_count or 0)

    timeline_points: list[PlaceTimelinePoint] = []
    if period.start_date and period.end_date:
        filled_buckets = _iter_buckets(
            period.granularity, period.start_date, period.end_date
        ) or sorted(timeline_map.keys())
    elif timeline_map:
        sorted_keys = sorted(timeline_map.keys())
        filled_buckets = (
            _iter_buckets(period.granularity, sorted_keys[0], sorted_keys[-1])
            or sorted_keys
        )
    else:
        filled_buckets = []

    for b_date in filled_buckets:
        entry = timeline_map.get(b_date)
        online_val = round(float(entry["online"]), 2) if entry else 0.0
        physical_val = round(float(entry["physical"]), 2) if entry else 0.0
        tx_count = int(entry["count"]) if entry else 0
        timeline_points.append(
            PlaceTimelinePoint(
                bucket=b_date,
                online=online_val,
                physical=physical_val,
                total=round(online_val + physical_val, 2),
                transaction_count=tx_count,
            )
        )

    # 7. Assemble per-place analytics items and summary totals
    total_tracked_spent = round(
        sum(stat["total_spent"] for stat in expense_stats.values()), 2
    )
    total_tracked_tx = sum(stat["tx_count"] for stat in expense_stats.values())
    total_tracked_income = round(sum(val[0] for val in income_stats.values()), 2)

    previous_total_spent: float | None = None
    if prev_expense_by_place is not None:
        previous_total_spent = round(sum(prev_expense_by_place.values()), 2)

    place_items: list[PlaceAnalyticsItem] = []
    online_spent = 0.0
    online_tx = 0
    online_place_count = 0
    online_active_count = 0
    physical_spent = 0.0
    physical_tx = 0
    physical_place_count = 0
    physical_active_count = 0

    for place in user_places:
        exp = expense_stats.get(place.id)
        inc_amount, inc_count = income_stats.get(place.id, (0.0, 0))
        spent = exp["total_spent"] if exp else 0.0
        tx_count = exp["tx_count"] if exp else 0
        avg_ticket = round(spent / tx_count, 2) if tx_count > 0 else 0.0
        prev_spent = (
            prev_expense_by_place.get(place.id, 0.0)
            if prev_expense_by_place is not None
            else None
        )

        if place.is_online:
            online_place_count += 1
            online_spent += spent
            online_tx += tx_count
            if tx_count > 0:
                online_active_count += 1
        else:
            physical_place_count += 1
            physical_spent += spent
            physical_tx += tx_count
            if tx_count > 0:
                physical_active_count += 1

        place_items.append(
            PlaceAnalyticsItem(
                id=place.id,
                name=place.name,
                is_online=bool(place.is_online),
                domain=place.domain,
                logo_url=place.logo_url,
                owner_id=place.owner_id,
                total_spent=spent,
                previous_total_spent=prev_spent,
                spend_change_pct=_change_pct(spent, prev_spent),
                total_income=inc_amount,
                transaction_count=tx_count,
                income_count=inc_count,
                average_ticket=avg_ticket,
                min_expense=exp["min_amount"] if exp else None,
                max_expense=exp["max_amount"] if exp else None,
                share_pct=_pct(spent, total_tracked_spent),
                first_transaction_date=exp["first_date"] if exp else None,
                last_transaction_date=exp["last_date"] if exp else None,
                top_category=top_cat_by_place.get(place.id),
            )
        )

    # Sort by highest spending, then visits, then name
    place_items.sort(
        key=lambda item: (-item.total_spent, -item.transaction_count, item.name.lower())
    )

    active_places_list = [p for p in place_items if p.transaction_count > 0]
    top_by_spend = (
        _to_highlight(active_places_list[0])
        if active_places_list and active_places_list[0].total_spent > 0
        else None
    )
    most_frequent_item = (
        max(
            active_places_list,
            key=lambda p: (p.transaction_count, p.total_spent, -p.id),
        )
        if active_places_list
        else None
    )
    most_frequent = _to_highlight(most_frequent_item) if most_frequent_item else None

    top_3_spend = sum(p.total_spent for p in place_items[:3])
    top_3_concentration = _pct(top_3_spend, total_tracked_spent)

    all_expenses_total = round(total_tracked_spent + unassigned_spent, 2)
    tracked_spend_pct = (
        _pct(total_tracked_spent, all_expenses_total)
        if all_expenses_total > 0
        else 100.0
    )

    online_spent = round(online_spent, 2)
    physical_spent = round(physical_spent, 2)

    channel_split = PlaceChannelSplit(
        online=PlaceChannelStats(
            total_spent=online_spent,
            transaction_count=online_tx,
            average_ticket=round(online_spent / online_tx, 2) if online_tx > 0 else 0.0,
            share_pct=_pct(online_spent, total_tracked_spent),
            place_count=online_place_count,
            active_place_count=online_active_count,
        ),
        physical=PlaceChannelStats(
            total_spent=physical_spent,
            transaction_count=physical_tx,
            average_ticket=round(physical_spent / physical_tx, 2)
            if physical_tx > 0
            else 0.0,
            share_pct=_pct(physical_spent, total_tracked_spent),
            place_count=physical_place_count,
            active_place_count=physical_active_count,
        ),
    )

    summary = PlaceAnalyticsSummary(
        total_spent=total_tracked_spent,
        previous_total_spent=previous_total_spent,
        spend_change_pct=_change_pct(total_tracked_spent, previous_total_spent),
        total_income=total_tracked_income,
        total_transactions=total_tracked_tx,
        average_ticket=round(total_tracked_spent / total_tracked_tx, 2)
        if total_tracked_tx > 0
        else 0.0,
        total_places=len(user_places),
        active_places=len(active_places_list),
        online_places_count=online_place_count,
        physical_places_count=physical_place_count,
        unassigned_spent=unassigned_spent,
        unassigned_transactions=unassigned_transactions,
        tracked_spend_pct=tracked_spend_pct,
        top_3_concentration_pct=top_3_concentration,
        top_place_by_spend=top_by_spend,
        most_frequent_place=most_frequent,
    )

    response = PlacesAnalyticsResponse(
        period=period.to_schema(),
        summary=summary,
        channel_split=channel_split,
        timeline=timeline_points,
        places=place_items,
    )
    await store_cached(
        PLACES_CACHE_PREFIX,
        owner_id,
        "overview",
        cache_key,
        response.model_dump(mode="json"),
    )
    return response


async def get_place_detail_analytics(
    db: AsyncSession,
    user: models.User,
    place_id: int,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    account_id: int | None = None,
) -> PlaceDetailAnalyticsResponse:
    """Detailed analytics for a single place: timeline, categories, accounts, day-of-week, and recent transactions."""
    period = _resolve_period(start_date, end_date)
    place = await catalog_service.get_place(db, user, place_id)
    await _require_account(db, user, account_id)

    owner_id = place.owner_id
    cache_key = (
        f"{place.id}:{start_date or 'all'}:{end_date or 'all'}:acc:{account_id or 'all'}"
    )
    cached = await get_cached(PLACES_CACHE_PREFIX, owner_id, "detail", cache_key)
    if cached:
        return PlaceDetailAnalyticsResponse.model_validate(cached)

    all_expense_conds = _expense_filters(owner_id, start_date, end_date, account_id)
    place_expense_conds = _expense_filters(
        owner_id, start_date, end_date, account_id, place_id=place.id
    )
    place_income_conds = _income_filters(
        owner_id, start_date, end_date, account_id, place_id=place.id
    )

    # 1. Total tracked spend across all user's places (to calculate accurate share_pct)
    total_tracked_scalar = await db.scalar(
        select(func.coalesce(func.sum(Expense.amount), 0.0))
        .join(Place, Expense.place_id == Place.id)
        .where(and_(*all_expense_conds, Place.owner_id == owner_id))
    )
    total_tracked_spent = round(float(total_tracked_scalar or 0.0), 2)

    # 2. Place summary aggregates (merged with previous period when bounded)
    previous_spent: float | None = None
    if period.previous_start_date and period.previous_end_date and start_date and end_date:
        combined_place_conds = _expense_filters(
            owner_id,
            period.previous_start_date,
            end_date,
            account_id,
            place_id=place.id,
        )
        cur_filter = and_(Expense.date >= start_date, Expense.date <= end_date)
        prev_filter = and_(
            Expense.date >= period.previous_start_date,
            Expense.date <= period.previous_end_date,
        )
        place_exp_row = (
            await db.execute(
                select(
                    func.coalesce(func.sum(Expense.amount).filter(cur_filter), 0.0).label(
                        "total_spent"
                    ),
                    func.count(Expense.id).filter(cur_filter).label("tx_count"),
                    func.min(Expense.amount).filter(cur_filter).label("min_amount"),
                    func.max(Expense.amount).filter(cur_filter).label("max_amount"),
                    func.min(Expense.date).filter(cur_filter).label("first_date"),
                    func.max(Expense.date).filter(cur_filter).label("last_date"),
                    func.coalesce(func.sum(Expense.amount).filter(prev_filter), 0.0).label(
                        "prev_spent"
                    ),
                ).where(and_(*combined_place_conds))
            )
        ).one()
        previous_spent = round(float(place_exp_row.prev_spent or 0.0), 2)
    else:
        place_exp_row = (
            await db.execute(
                select(
                    func.coalesce(func.sum(Expense.amount), 0.0).label("total_spent"),
                    func.count(Expense.id).label("tx_count"),
                    func.min(Expense.amount).label("min_amount"),
                    func.max(Expense.amount).label("max_amount"),
                    func.min(Expense.date).label("first_date"),
                    func.max(Expense.date).label("last_date"),
                ).where(and_(*place_expense_conds))
            )
        ).one()

    spent = round(float(place_exp_row.total_spent or 0.0), 2)
    tx_count = int(place_exp_row.tx_count or 0)
    avg_ticket = round(spent / tx_count, 2) if tx_count > 0 else 0.0

    place_inc_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(Income.amount), 0.0).label("total_income"),
                func.count(Income.id).label("tx_count"),
            ).where(and_(*place_income_conds))
        )
    ).one()
    inc_amount = round(float(place_inc_row.total_income or 0.0), 2)
    inc_count = int(place_inc_row.tx_count or 0)

    # 3-6. Expense breakdowns, timeline, day-of-week & recent expenses (skip 5 queries when tx_count == 0)
    categories: list[PlaceCategoryBreakdown] = []
    accounts: list[PlaceAccountBreakdown] = []
    timeline_map: dict[date, tuple[float, int]] = {}
    dow_map: dict[int, tuple[float, int]] = {}
    recent_expenses_list: list[PlaceTransactionItem] = []

    if tx_count > 0:
        cat_rows = await db.execute(
            select(
                Expense.category_id,
                Category.name.label("cat_name"),
                Category.color.label("cat_color"),
                Category.icon.label("cat_icon"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("cat_spent"),
                func.count(Expense.id).label("cat_count"),
            )
            .outerjoin(Category, Expense.category_id == Category.id)
            .where(and_(*place_expense_conds))
            .group_by(
                Expense.category_id,
                Category.name,
                Category.color,
                Category.icon,
            )
            .order_by(desc("cat_spent"), desc("cat_count"))
        )
        categories = [
            PlaceCategoryBreakdown(
                id=row.category_id,
                name=row.cat_name or UNCATEGORIZED_LABEL,
                color=row.cat_color,
                icon=row.cat_icon,
                total_spent=round(float(row.cat_spent or 0.0), 2),
                transaction_count=int(row.cat_count or 0),
                share_pct=_pct(float(row.cat_spent or 0.0), spent),
            )
            for row in cat_rows.all()
        ]

        acc_rows = await db.execute(
            select(
                Expense.account_id,
                Account.name.label("acc_name"),
                Account.color.label("acc_color"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("acc_spent"),
                func.count(Expense.id).label("acc_count"),
            )
            .outerjoin(Account, Expense.account_id == Account.id)
            .where(and_(*place_expense_conds))
            .group_by(Expense.account_id, Account.name, Account.color)
            .order_by(desc("acc_spent"), desc("acc_count"))
        )
        accounts = [
            PlaceAccountBreakdown(
                id=row.account_id,
                name=row.acc_name or UNASSIGNED_ACCOUNT_LABEL,
                color=row.acc_color,
                total_spent=round(float(row.acc_spent or 0.0), 2),
                transaction_count=int(row.acc_count or 0),
                share_pct=_pct(float(row.acc_spent or 0.0), spent),
            )
            for row in acc_rows.all()
        ]

        bucket_expr = (
            Expense.date
            if period.granularity == "day"
            else func.date_trunc(literal_column("'month'"), Expense.date)
        )
        timeline_rows = await db.execute(
            select(
                bucket_expr.label("bucket"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("spent"),
                func.count(Expense.id).label("tx_count"),
            )
            .where(and_(*place_expense_conds))
            .group_by(bucket_expr)
            .order_by(bucket_expr)
        )
        for row in timeline_rows.all():
            if row.bucket is None:
                continue
            b_date = _to_date(row.bucket)
            if period.granularity == "month":
                b_date = _month_start(b_date)
            prev_amt, prev_cnt = timeline_map.get(b_date, (0.0, 0))
            timeline_map[b_date] = (
                prev_amt + float(row.spent or 0.0),
                prev_cnt + int(row.tx_count or 0),
            )

        dow_rows = await db.execute(
            select(
                extract("isodow", Expense.date).label("isodow"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("spent"),
                func.count(Expense.id).label("tx_count"),
            )
            .where(and_(*place_expense_conds))
            .group_by("isodow")
        )
        dow_map = {
            int(row.isodow) - 1: (
                round(float(row.spent or 0.0), 2),
                int(row.tx_count or 0),
            )
            for row in dow_rows.all()
            if row.isodow is not None
        }

        recent_expenses_rows = await db.execute(
            select(
                Expense.id,
                Expense.amount,
                Expense.date,
                Expense.description,
                Expense.category_id,
                Category.name.label("category_name"),
                Category.color.label("category_color"),
                Category.icon.label("category_icon"),
                Expense.subcategory_id,
                Subcategory.name.label("subcategory_name"),
                Expense.account_id,
                Account.name.label("account_name"),
                Account.color.label("account_color"),
            )
            .outerjoin(Category, Expense.category_id == Category.id)
            .outerjoin(Subcategory, Expense.subcategory_id == Subcategory.id)
            .outerjoin(Account, Expense.account_id == Account.id)
            .where(and_(*place_expense_conds))
            .order_by(Expense.date.desc(), Expense.id.desc())
            .limit(RECENT_TRANSACTIONS_LIMIT)
        )
        recent_expenses_list = [
            PlaceTransactionItem(
                id=row.id,
                type="expense",
                amount=round(float(row.amount), 2),
                date=row.date,
                description=row.description,
                category_id=row.category_id,
                category_name=row.category_name,
                category_color=row.category_color,
                category_icon=row.category_icon,
                subcategory_id=row.subcategory_id,
                subcategory_name=row.subcategory_name,
                account_id=row.account_id,
                account_name=row.account_name,
                account_color=row.account_color,
            )
            for row in recent_expenses_rows.all()
        ]

    if period.start_date and period.end_date:
        filled_buckets = _iter_buckets(
            period.granularity, period.start_date, period.end_date
        ) or sorted(timeline_map.keys())
    elif timeline_map:
        sorted_keys = sorted(timeline_map.keys())
        filled_buckets = (
            _iter_buckets(period.granularity, sorted_keys[0], sorted_keys[-1])
            or sorted_keys
        )
    else:
        filled_buckets = []

    timeline = [
        PlaceDetailTimelinePoint(
            bucket=b_date,
            total_spent=round(timeline_map.get(b_date, (0.0, 0))[0], 2),
            transaction_count=timeline_map.get(b_date, (0.0, 0))[1],
        )
        for b_date in filled_buckets
    ]

    day_of_week = [
        PlaceDayOfWeekPoint(
            weekday=day_idx,
            total_spent=dow_map.get(day_idx, (0.0, 0))[0],
            transaction_count=dow_map.get(day_idx, (0.0, 0))[1],
        )
        for day_idx in range(7)
    ]

    # 7. Recent incomes (skip query when inc_count == 0)
    recent_incomes_list: list[PlaceTransactionItem] = []
    if inc_count > 0:
        recent_incomes_rows = await db.execute(
            select(
                Income.id,
                Income.amount,
                Income.date,
                Income.description,
                Category.id.label("category_id"),
                Category.name.label("category_name"),
                Category.color.label("category_color"),
                Category.icon.label("category_icon"),
                Income.subcategory_id,
                Subcategory.name.label("subcategory_name"),
                Income.account_id,
                Account.name.label("account_name"),
                Account.color.label("account_color"),
            )
            .outerjoin(Subcategory, Income.subcategory_id == Subcategory.id)
            .outerjoin(Category, Subcategory.category_id == Category.id)
            .outerjoin(Account, Income.account_id == Account.id)
            .where(and_(*place_income_conds))
            .order_by(Income.date.desc(), Income.id.desc())
            .limit(RECENT_TRANSACTIONS_LIMIT)
        )
        recent_incomes_list = [
            PlaceTransactionItem(
                id=row.id,
                type="income",
                amount=round(float(row.amount), 2),
                date=row.date,
                description=row.description,
                category_id=row.category_id,
                category_name=row.category_name,
                category_color=row.category_color,
                category_icon=row.category_icon,
                subcategory_id=row.subcategory_id,
                subcategory_name=row.subcategory_name,
                account_id=row.account_id,
                account_name=row.account_name,
                account_color=row.account_color,
            )
            for row in recent_incomes_rows.all()
        ]

    recent_transactions = recent_expenses_list + recent_incomes_list
    recent_transactions.sort(key=lambda tx: (tx.date, tx.id), reverse=True)
    recent_transactions = recent_transactions[:RECENT_TRANSACTIONS_LIMIT]

    place_item = PlaceAnalyticsItem(
        id=place.id,
        name=place.name,
        is_online=bool(place.is_online),
        domain=place.domain,
        logo_url=place.logo_url,
        owner_id=place.owner_id,
        total_spent=spent,
        previous_total_spent=previous_spent,
        spend_change_pct=_change_pct(spent, previous_spent),
        total_income=inc_amount,
        transaction_count=tx_count,
        income_count=inc_count,
        average_ticket=avg_ticket,
        min_expense=round(float(place_exp_row.min_amount), 2)
        if place_exp_row.min_amount is not None
        else None,
        max_expense=round(float(place_exp_row.max_amount), 2)
        if place_exp_row.max_amount is not None
        else None,
        share_pct=_pct(spent, total_tracked_spent),
        first_transaction_date=place_exp_row.first_date,
        last_transaction_date=place_exp_row.last_date,
        top_category=categories[0] if categories else None,
    )

    response = PlaceDetailAnalyticsResponse(
        period=period.to_schema(),
        place=place_item,
        timeline=timeline,
        categories=categories,
        accounts=accounts,
        day_of_week=day_of_week,
        recent_transactions=recent_transactions,
    )
    await store_cached(
        PLACES_CACHE_PREFIX,
        owner_id,
        "detail",
        cache_key,
        response.model_dump(mode="json"),
    )
    return response


async def get_unassigned_expenses_analytics(
    db: AsyncSession,
    user: models.User,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    account_id: int | None = None,
    limit: int = UNASSIGNED_TRANSACTIONS_DEFAULT_LIMIT,
) -> UnassignedExpensesAnalyticsResponse:
    """Detailed breakdown and list of expenses that are not linked to any place."""
    period = _resolve_period(start_date, end_date)
    await _require_account(db, user, account_id)

    owner_id = user.id
    cache_key = (
        f"{start_date or 'all'}:{end_date or 'all'}:acc:{account_id or 'all'}:lim:{limit}"
    )
    cached = await get_cached(PLACES_CACHE_PREFIX, owner_id, "unassigned", cache_key)
    if cached:
        return UnassignedExpensesAnalyticsResponse.model_validate(cached)

    all_expense_conds = _expense_filters(owner_id, start_date, end_date, account_id)
    unassigned_conds = [*all_expense_conds, Expense.place_id.is_(None)]
    unassigned_filter = Expense.place_id.is_(None)

    # Single scan for both total spend and unassigned summary aggregates
    agg_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(Expense.amount), 0.0).label("total_all_spent"),
                func.coalesce(
                    func.sum(Expense.amount).filter(unassigned_filter), 0.0
                ).label("total_spent"),
                func.count(Expense.id).filter(unassigned_filter).label("tx_count"),
                func.min(Expense.amount).filter(unassigned_filter).label("min_amount"),
                func.max(Expense.amount).filter(unassigned_filter).label("max_amount"),
                func.min(Expense.date).filter(unassigned_filter).label("first_date"),
                func.max(Expense.date).filter(unassigned_filter).label("last_date"),
            ).where(and_(*all_expense_conds))
        )
    ).one()

    total_all_spent = round(float(agg_row.total_all_spent or 0.0), 2)
    spent = round(float(agg_row.total_spent or 0.0), 2)
    tx_count = int(agg_row.tx_count or 0)
    avg_ticket = round(spent / tx_count, 2) if tx_count > 0 else 0.0

    categories: list[PlaceCategoryBreakdown] = []
    accounts: list[PlaceAccountBreakdown] = []
    transactions: list[PlaceTransactionItem] = []

    if tx_count > 0:
        cat_rows = await db.execute(
            select(
                Expense.category_id,
                Category.name.label("cat_name"),
                Category.color.label("cat_color"),
                Category.icon.label("cat_icon"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("cat_spent"),
                func.count(Expense.id).label("cat_count"),
            )
            .outerjoin(Category, Expense.category_id == Category.id)
            .where(and_(*unassigned_conds))
            .group_by(
                Expense.category_id,
                Category.name,
                Category.color,
                Category.icon,
            )
            .order_by(desc("cat_spent"), desc("cat_count"))
        )
        categories = [
            PlaceCategoryBreakdown(
                id=row.category_id,
                name=row.cat_name or UNCATEGORIZED_LABEL,
                color=row.cat_color,
                icon=row.cat_icon,
                total_spent=round(float(row.cat_spent or 0.0), 2),
                transaction_count=int(row.cat_count or 0),
                share_pct=_pct(float(row.cat_spent or 0.0), spent),
            )
            for row in cat_rows.all()
        ]

        acc_rows = await db.execute(
            select(
                Expense.account_id,
                Account.name.label("acc_name"),
                Account.color.label("acc_color"),
                func.coalesce(func.sum(Expense.amount), 0.0).label("acc_spent"),
                func.count(Expense.id).label("acc_count"),
            )
            .outerjoin(Account, Expense.account_id == Account.id)
            .where(and_(*unassigned_conds))
            .group_by(Expense.account_id, Account.name, Account.color)
            .order_by(desc("acc_spent"), desc("acc_count"))
        )
        accounts = [
            PlaceAccountBreakdown(
                id=row.account_id,
                name=row.acc_name or UNASSIGNED_ACCOUNT_LABEL,
                color=row.acc_color,
                total_spent=round(float(row.acc_spent or 0.0), 2),
                transaction_count=int(row.acc_count or 0),
                share_pct=_pct(float(row.acc_spent or 0.0), spent),
            )
            for row in acc_rows.all()
        ]

        expense_rows = await db.execute(
            select(
                Expense.id,
                Expense.amount,
                Expense.date,
                Expense.description,
                Expense.category_id,
                Category.name.label("category_name"),
                Category.color.label("category_color"),
                Category.icon.label("category_icon"),
                Expense.subcategory_id,
                Subcategory.name.label("subcategory_name"),
                Expense.account_id,
                Account.name.label("account_name"),
                Account.color.label("account_color"),
            )
            .outerjoin(Category, Expense.category_id == Category.id)
            .outerjoin(Subcategory, Expense.subcategory_id == Subcategory.id)
            .outerjoin(Account, Expense.account_id == Account.id)
            .where(and_(*unassigned_conds))
            .order_by(Expense.date.desc(), Expense.id.desc())
            .limit(limit)
        )
        transactions = [
            PlaceTransactionItem(
                id=row.id,
                type="expense",
                amount=round(float(row.amount), 2),
                date=row.date,
                description=row.description,
                category_id=row.category_id,
                category_name=row.category_name,
                category_color=row.category_color,
                category_icon=row.category_icon,
                subcategory_id=row.subcategory_id,
                subcategory_name=row.subcategory_name,
                account_id=row.account_id,
                account_name=row.account_name,
                account_color=row.account_color,
            )
            for row in expense_rows.all()
        ]

    response = UnassignedExpensesAnalyticsResponse(
        period=period.to_schema(),
        total_spent=spent,
        transaction_count=tx_count,
        average_ticket=avg_ticket,
        min_expense=round(float(agg_row.min_amount), 2)
        if agg_row.min_amount is not None
        else None,
        max_expense=round(float(agg_row.max_amount), 2)
        if agg_row.max_amount is not None
        else None,
        share_of_all_spend_pct=_pct(spent, total_all_spent),
        first_transaction_date=agg_row.first_date,
        last_transaction_date=agg_row.last_date,
        categories=categories,
        accounts=accounts,
        transactions=transactions,
    )
    await store_cached(
        PLACES_CACHE_PREFIX,
        owner_id,
        "unassigned",
        cache_key,
        response.model_dump(mode="json"),
    )
    return response
