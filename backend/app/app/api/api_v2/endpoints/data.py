import asyncio
import calendar
from datetime import date as Date
from datetime import datetime, timedelta
from typing import Any

from dateutil.relativedelta import relativedelta
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import asc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models, schemas
from app.models.account import Account
from app.models.expense import Expense
from app.models.income import Income
from app.models.transfer import Transfer
from app.api import deps
from app.process_data.process import (
    account_charts,
    account_diff,
    accounts_total,
    categories_charts,
    get_df,
    transaction_charts,
)
from app.services.periods import DateFilterType
from app.utilities.wide_events import enrich_event, timed

router = APIRouter()


@router.get("/getAll", response_model=list[schemas.Data])
async def read_all_expenses(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    skip: int = 0,
    limit: int = 100,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Retrieve expenses.
    """
    enrich_event(
        request,
        user={"id": current_user.id, "email": current_user.email},
        query={"type": "list_all_data", "skip": skip, "limit": limit},
    )

    with timed() as t:
        if crud.user.is_superuser(current_user):
            expenses = await crud.expense.get_multi(db, skip=skip, limit=limit)
        else:
            expenses = await crud.expense.get_multi_by_owner(
                db=db, owner_id=current_user.id, skip=skip, limit=limit
            )

    enrich_event(request, database={"operation": "list_all_data", "duration_ms": t.ms, "results_count": len(expenses)})
    return expenses


def _account_row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    if hasattr(d.get("type"), "value"):
        d["type"] = d["type"].value
    for key in ("total_investments_usd", "total_investments_mxn"):
        val = d.get(key)
        d[key] = float(val) if val is not None else 0.0
    return d


async def all_querys(
    db: AsyncSession, start_date: Date, end_date: Date, owner_id: int
):
    """Fetch dashboard period rows via SQLAlchemy Core mappings (skips ORM hydration)."""
    incomes_res = await db.execute(
        select(*Income.__table__.columns)
        .where(
            Income.owner_id == owner_id,
            Income.date >= start_date,
            Income.date <= end_date,
        )
        .order_by(asc(Income.date))
    )
    expenses_res = await db.execute(
        select(*Expense.__table__.columns)
        .where(
            Expense.owner_id == owner_id,
            Expense.date >= start_date,
            Expense.date <= end_date,
        )
        .order_by(asc(Expense.date))
    )
    transfers_res = await db.execute(
        select(*Transfer.__table__.columns)
        .where(
            Transfer.owner_id == owner_id,
            Transfer.date >= start_date,
            Transfer.date <= end_date,
        )
        .order_by(asc(Transfer.date))
    )
    accounts_res = await db.execute(
        select(*Account.__table__.columns)
        .where(Account.owner_id == owner_id)
        .order_by(Account.name, Account.id)
        .limit(100)
    )
    return (
        [dict(r) for r in incomes_res.mappings().all()],
        [dict(r) for r in expenses_res.mappings().all()],
        [dict(r) for r in transfers_res.mappings().all()],
        [_account_row_to_dict(r) for r in accounts_res.mappings().all()],
    )


@router.get("/{date_filter_type}/{date}", response_model=Any)
async def get_all_data(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    date_filter_type: DateFilterType = DateFilterType.date,
    date: str = None,
    current_user: models.User = Depends(deps.get_current_active_user),
) -> Any:
    """
    Massive data retrieval for the dashboard.
    """
    enrich_event(
        request,
        user={
            "id": current_user.id,
            "email": current_user.email,
            "country": current_user.country,
            "balance_total": round(float(current_user.balance_total), 2),
        },
        query={
            "type": "dashboard_data",
            "date_filter_type": date_filter_type.value,
            "date_param": date,
        },
    )

    start_date: Date | None = None
    end_date: Date | None = None
    results = None

    if date_filter_type == DateFilterType.date:
        try:
            start_date = datetime.strptime(date, "%Y-%m-%d").date()
            end_date = start_date

            with timed() as t:
                results = await all_querys(db, start_date, end_date, owner_id=current_user.id)
            enrich_event(request, database={"query_duration_ms": t.ms, "query_type": "single_day"})
        except ValueError:
            raise HTTPException(
                status_code=400, detail="Date must be a date in the format YYYY-MM-DD"
            )

    elif date_filter_type == DateFilterType.week:
        try:
            start_date = datetime.strptime(date, "%Y-%m-%d").date()
            end_date = start_date + timedelta(days=6)

            with timed() as t:
                results = await all_querys(db, start_date, end_date, owner_id=current_user.id)
            enrich_event(request, database={"query_duration_ms": t.ms, "query_type": "week"})
        except ValueError:
            raise HTTPException(
                status_code=400, detail="Date must be a date in the format YYYY-MM-DD"
            )

    elif date_filter_type == DateFilterType.month:
        try:
            start_date = datetime.strptime(date, "%Y-%m").date()
            _, num_days = calendar.monthrange(start_date.year, start_date.month)
            end_date = start_date + timedelta(days=num_days - 1)

            with timed() as t:
                results = await all_querys(db, start_date, end_date, owner_id=current_user.id)
            enrich_event(request, database={"query_duration_ms": t.ms, "query_type": "month"})
        except ValueError:
            raise HTTPException(
                status_code=400, detail="Date must be in the format YYYY-MM"
            )

    elif date_filter_type == DateFilterType.quarter:
        try:
            year_str, quarter_str = date.split("-")
            quarterNum = int(quarter_str.replace("Q", ""))
            year = int(year_str)

            if quarterNum < 1 or quarterNum > 4:
                raise ValueError("Quarter must be between 1 and 4")

            start_month = (quarterNum - 1) * 3 + 1
            end_month = quarterNum * 3
            start_date = Date(year, start_month, 1)
            _, end_day = calendar.monthrange(year, end_month)
            end_date = Date(year, end_month, end_day)

            with timed() as t:
                results = await all_querys(db, start_date, end_date, owner_id=current_user.id)
            enrich_event(request, database={"query_duration_ms": t.ms, "query_type": "quarter", "quarter": quarterNum})

        except (ValueError, IndexError):
            raise HTTPException(
                status_code=400, detail="Date must be in the format YYYY-QX"
            )

    elif date_filter_type == DateFilterType.year:
        try:
            year = int(date)
            start_date = Date(year, 1, 1)
            end_date = Date(year, 12, 31)

            with timed() as t:
                results = await all_querys(db, start_date, end_date, owner_id=current_user.id)
            enrich_event(request, database={"query_duration_ms": t.ms, "query_type": "year", "year": year})
        except (ValueError, IndexError):
            raise HTTPException(
                status_code=400, detail="Date must be in the format YYYY"
            )

    elif date_filter_type == DateFilterType.range:
        try:
            start_date_str, end_date_str = date.split(":")
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()

            with timed() as t:
                results = await all_querys(
                    db, start_date, end_date, owner_id=current_user.id
                )
            enrich_event(request, database={"query_duration_ms": t.ms, "query_type": "custom_range", "range_days": (end_date - start_date).days})
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Date range must be in the format YYYY-MM-DD:YYYY-MM-DD",
            )

        if start_date > end_date:
            raise HTTPException(
                status_code=400, detail="Start date must be before end date"
            )

    if not results:
        return []

    (
        incomes_actual,
        expenses_actual,
        transfers,
        accounts,
    ) = results

    if incomes_actual == [] and expenses_actual == []:
        enrich_event(
            request,
            response={
                "has_data": False,
                "accounts_count": len(accounts),
                "transfers_count": len(transfers),
            },
        )

        return {
            "country": current_user.country,
            "accounts": accounts,
            "balance": {
                "total": round(current_user.balance_total, 2),
                "income": round(current_user.balance_income, 2),
                "outcome": round(current_user.balance_outcome, 2),
            },
            "incomes": [],
            "expenses": [],
            "transfers": transfers,
            "charts": {
                "transactions": [],
                "categories": [],
                "accounts_growth": [],
                "accounts": [],
            },
        }

    total_income = sum(float(i["amount"] or 0) for i in incomes_actual)
    total_expenses = sum(float(e["amount"] or 0) for e in expenses_actual)

    enrich_event(
        request,
        response={
            "has_data": True,
            "incomes_count": len(incomes_actual),
            "expenses_count": len(expenses_actual),
            "transfers_count": len(transfers),
            "accounts_count": len(accounts),
            "total_income": round(total_income, 2),
            "total_expenses": round(total_expenses, 2),
            "net": round(total_income - total_expenses, 2),
        },
        date_range={
            "start": str(start_date),
            "end": str(end_date),
            "days": (end_date - start_date).days + 1,
        },
    )

    return {
        "country": current_user.country,
        "accounts": accounts,
        "balance": {
            "total": round(current_user.balance_total, 2),
            "income": round(current_user.balance_income, 2),
            "outcome": round(current_user.balance_outcome, 2),
        },
        "incomes": incomes_actual,
        "expenses": expenses_actual,
        "transfers": transfers,
    }


# @router.post("/", response_model=schemas.Expense)
# async def create_expense(
#         *,
#         db: AsyncSession = Depends(deps.async_get_db),
#         expense_in: schemas.ExpenseCreate,
#         current_user: models.User = Depends(deps.get_current_active_user),
# ) -> Any:
#     """
#     Create new expense.
#     """
#     expense = await crud.expense.create_with_owner(
#         db=db, obj_in=expense_in, owner_id=current_user.id
#     )
#     return expense


# @router.get("/{id}", response_model=schemas.Expense)
# async def read_expense(
#         *,
#         db: AsyncSession = Depends(deps.async_get_db),
#         id: int,
#         current_user: models.User = Depends(deps.get_current_active_user),
# ) -> Any:
#     """
#     Get expense by ID.
#     """
#     expense = await crud.expense.get(db=db, id=id)
#     if not expense:
#         raise HTTPException(status_code=404, detail="Expense not found")
#     if not crud.user.is_superuser(current_user) and (expense.owner_id != current_user.id):
#         raise HTTPException(status_code=400, detail="Not enough permissions")
#     return expense


# @router.put("/{id}", response_model=schemas.Expense)
# async def update_expense(
#         *,
#         db: AsyncSession = Depends(deps.async_get_db),
#         id: int,
#         expense_in: schemas.ExpenseUpdate,
#         current_user: models.User = Depends(deps.get_current_active_user),
# ) -> Any:
#     """
#     Update an expense.
#     """
#     expense = await read_expense(db=db, id=id, current_user=current_user)

#     # TODO: Check there are changes

#     # Update the account total expenses
#     if expense_in.account_id and expense.account_id:
#         amount = expense_in.amount or expense.amount

#         # amount is negative because it's an expense, and we want to subtract instead of add
#         await crud.account.update_by_id_and_field(db=db, id=expense.account_id, column='total_expenses', amount=-amount)

#     if expense_in.place_id:
#         place = await crud.place.get(db=db, id=expense_in.place_id)
#         if not place:
#             expense_in.place_id = expense.place_id

#     if expense_in.category_id:
#         category = await crud.category.get(db=db, id=expense_in.category_id)
#         if not category:
#             expense_in.category_id = expense.category_id

#     if expense_in.subcategory_id:
#         subcategory = await crud.subcategory.get(db=db, id=expense_in.subcategory_id)
#         if not subcategory:
#             expense_in.subcategory_id = expense.subcategory_id

#     expense = await crud.expense.update(db=db, db_obj=expense, obj_in=expense_in)

#     if expense_in.account_id:
#         await crud.account.update_by_id_and_field(db=db, id=expense_in.account_id, column='total_expenses', amount=expense.amount)

#     # Update the outcomes from the user's balance
#     await crud.user.update_balance(db=db, user_id=current_user.id, is_Expense=True, amount=-expense.amount)

#     return expense


# @router.delete("/{id}", response_model=schemas.DeletionResponse)
# async def delete_expense(
#         *,
#         db: AsyncSession = Depends(deps.async_get_db),
#         id: int,
#         current_user: models.User = Depends(deps.get_current_active_user),
# ) -> Any:
#     """
#     Delete an expense.
#     """
#     expense = await read_expense(db=db, id=id, current_user=current_user)
#     expense = await crud.expense.remove(db=db, id=id)

#     # Remove the expense from the user's balance
#     await crud.user.update_balance(db=db, user_id=current_user.id, is_Expense=True, amount=-expense.amount)

#     if expense.account_id:
#         # amount is negative because it's an expense, and we want to subtract instead of add
#         await crud.account.update_by_id_and_field(db=db, id=expense.account_id, column='total_expenses', amount=-expense.amount)


#     return schemas.DeletionResponse(message=f"Item {id} deleted")
#     return expense
