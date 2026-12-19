import datetime
import random
from typing import Any, Optional

from faker import Faker
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models, schemas
from app.api import deps
from app.api.api_v1.endpoints.accounts import create_account, read_accounts
from app.api.api_v1.endpoints.categories import read_categories
from app.api.api_v1.endpoints.expenses import create_expenses_bulk
from app.api.api_v1.endpoints.incomes import create_incomes_bulk
from app.api.api_v1.endpoints.places import create_place, read_places
from app.api.api_v1.endpoints.transfers import create_transfer
from app.models.account import AccountType
from app.services import recurring as recurring_service
from app.utilities.wide_events import enrich_event, mark_for_logging

router = APIRouter()
fake = Faker()

async def _get_or_create_base_data_orm(request: Request, db: AsyncSession, from_user: models.User) -> dict[str, list]:
    """
    Fetches existing base data (accounts, categories, subcategories, places) for the user.
    Creates minimal default data if necessary (e.g., ensuring at least 4 accounts,
    default categories/subcategories if none usable exist, default places if none exist).
    Returns a dictionary containing lists of the ORM objects to be used.
    """
    fetched_data = {
        "accounts": [],
        "categories": [],
        "places": []
    }

    # 1. Accounts
    existing_accounts = await read_accounts(request=request, db=db, current_user=from_user)
    fetched_data["accounts"].extend(existing_accounts)

    if len(fetched_data["accounts"]) < 4:
        num_accounts_to_create = 4 - len(fetched_data["accounts"])
        acc_types_enum_map = {
            "Checking Account": AccountType.CHECKING,
            "Savings Account": AccountType.SAVINGS,
            "Cash & Wallet": AccountType.CASH,
            "Credit Card": AccountType.CREDIT_CARDS,
        }
        acc_type_names = list(acc_types_enum_map.keys())
        acc_colors = ["#168FFF", "#34C759", "#FF9500", "#AF52DE"]

        for i in range(num_accounts_to_create):
            account_type_name = acc_type_names[i % len(acc_type_names)]
            account_type_enum = acc_types_enum_map.get(account_type_name, AccountType.MISCELLANEOUS)
            initial_balance = round(random.uniform(100, 3000), 2)

            account_in = schemas.AccountCreate(
                name=f"{account_type_name} {len(fetched_data['accounts']) + 1}",
                type=account_type_enum,
                color=acc_colors[i % len(acc_colors)],
                initial_balance=initial_balance
            )

            account = await create_account(request=request, db=db, account_in=account_in, current_user=from_user)
            fetched_data["accounts"].append(account)

    # 2. Categories & Subcategories
    fetched_data["categories"] = await read_categories(request=request, db=db, current_user=from_user)
    # this must exist in the DB

    # 3. Places
    existing_places = await read_places(request=request, db=db, current_user=from_user)

    if not existing_places:
        place_names = ["Supermarket", "Online Retailer", "Local Cafe", "Gas Station", "Utility Company"]

        for name in place_names:
            place_in = schemas.PlaceCreate(name=name)
            place = await create_place(request=request, db=db, place_in=place_in, current_user=from_user)
            fetched_data["places"].append(place)
    else:
        fetched_data["places"].extend(existing_places)

    return fetched_data


async def _create_demo_recurring(
    db: AsyncSession,
    user: models.User,
    accounts: list[models.Account],
    income_subcategories: list[models.Subcategory],
    expense_subcategories: list[models.Subcategory],
) -> int:
    """Create a few typical recurring transactions, starting tomorrow.

    Skipped when the user already has recurring transactions, so generating
    demo data again doesn't duplicate them.
    """
    existing = await db.execute(
        select(models.RecurringTransaction.id)
        .where(models.RecurringTransaction.owner_id == user.id)
        .limit(1)
    )
    if existing.first() is not None:
        return 0

    tomorrow = datetime.date.today() + datetime.timedelta(days=1)
    checking, savings = accounts[0], accounts[1]
    salary = income_subcategories[0]
    subscription, rent = expense_subcategories[0], expense_subcategories[-1]
    templates = [
        schemas.RecurringTransactionCreate(
            type="expense", amount=15.99, description="Netflix",
            frequency="monthly", start_date=tomorrow, account_id=checking.id,
            category_id=subscription.category_id, subcategory_id=subscription.id,
        ),
        schemas.RecurringTransactionCreate(
            type="expense", amount=850, description="Rent",
            frequency="monthly", month_days=[1], start_date=tomorrow,
            account_id=checking.id, category_id=rent.category_id, subcategory_id=rent.id,
        ),
        schemas.RecurringTransactionCreate(
            type="income", amount=1500, description="Salary",
            frequency="semimonthly", business_day_adjustment="previous",
            start_date=tomorrow, account_id=checking.id, subcategory_id=salary.id,
        ),
        schemas.RecurringTransactionCreate(
            type="transfer", amount=200, description="Savings",
            frequency="monthly", month_days=[-1], start_date=tomorrow,
            account_id=checking.id, to_account_id=savings.id,
        ),
    ]
    for template_in in templates:
        await recurring_service.create_recurring(db, user, template_in)
    return len(templates)


@router.post("/generate-demo-data", response_model=schemas.Msg, status_code=201)
async def generate_fake_user_data(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    user_id: int = Body(..., embed=True, description="ID of the user to generate data for."),
    num_transactions: int = Body(50, ge=1, le=5000, embed=True, description="Number of transactions to generate."),
    start_date_str: Optional[str] = Body(None, embed=True, description="Start date for transactions (YYYY-MM-DD). Defaults to 1 year ago."),
    end_date_str: Optional[str] = Body(None, embed=True, description="End date for transactions (YYYY-MM-DD). Defaults to today."),
    include_recurring: bool = Body(True, embed=True, description="Also create example recurring transactions starting tomorrow (skipped if the user already has recurring transactions)."),
    current_superuser: models.User = Depends(deps.get_current_active_superuser) # needed to access this endpoint
) -> Any:
    """
    Generate fake financial data (transactions) for a specified user, using existing or default accounts, categories, and places.
    Only accessible by superusers.
    """
    mark_for_logging(request)
    enrich_event(
        request,
        user={"id": current_superuser.id, "email": current_superuser.email, "is_superuser": True},
        operation={
            "type": "generate_demo_data",
            "target_user_id": user_id,
            "num_transactions": num_transactions,
        },
    )

    user = await crud.user.get(db, id=user_id)

    if not user:
        raise HTTPException(status_code=404, detail=f"User with id {user_id} not found.")

    try:
        start_date = (datetime.datetime.strptime(start_date_str, "%Y-%m-%d").date()
                      if start_date_str else datetime.date.today() - datetime.timedelta(days=365))
        end_date = (datetime.datetime.strptime(end_date_str, "%Y-%m-%d").date()
                    if end_date_str else datetime.date.today())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {e}. Use YYYY-MM-DD.")

    if start_date > end_date:
        raise HTTPException(status_code=400, detail="Start date cannot be after end date.")

    base_data_map = await _get_or_create_base_data_orm(request=request, db=db, from_user=user)
    usable_accounts: list[models.Account] = base_data_map["accounts"]
    all_categories: list[models.Category] = base_data_map["categories"]
    usable_places: list[models.Place] = base_data_map["places"]

    if not usable_accounts or len(usable_accounts) < 4:
        raise HTTPException(status_code=500, detail="Failed to ensure at least 5 accounts for transaction generation.")
    if not all_categories:
        raise HTTPException(status_code=500, detail="Failed to ensure categories for transaction generation.")

    income_subcategories = [subcat for c in all_categories if c.is_income for subcat in c.subcategories]
    expense_subcategories = [subcat for c in all_categories if not c.is_income for subcat in c.subcategories]

    if not income_subcategories:
        raise HTTPException(status_code=500, detail="No income subcategories available/created for transaction generation.")

    incomes_to_create_bulk: list[schemas.IncomeCreate] = []
    expenses_to_create_bulk: list[schemas.ExpenseCreate] = []
    transfers_created_count = 0
    transactions_attempted = 0

    for _ in range(num_transactions):
        transactions_attempted +=1
        transaction_type = random.choices(["income", "expense", "transfer"], weights=[0.3, 0.5, 0.2], k=1)[0]
        transaction_date = str(fake.date_between(start_date=start_date, end_date=end_date))
        description = fake.sentence(nb_words=random.randint(3,6)).replace(".","")
        amount = round(random.uniform(5.0, 1250.0), 2)
        made_from = "Web"

        if transaction_type == "income" and income_subcategories:
            target_account_orm = random.choice(usable_accounts)
            subcat_orm = random.choice(income_subcategories)
            place_orm = random.choice(usable_places) if usable_places and random.random() > 0.4 else None

            income_in = schemas.IncomeCreate(
                amount=amount, date=transaction_date, description=description,
                account_id=target_account_orm.id, subcategory_id=subcat_orm.id,
                place_id=place_orm.id if place_orm else None, made_from=made_from
            )
            incomes_to_create_bulk.append(income_in)

        elif transaction_type == "expense" and expense_subcategories:
            source_account_orm = random.choice(usable_accounts)
            subcat_orm = random.choice(expense_subcategories)
            place_orm = random.choice(usable_places) if usable_places and random.random() > 0.2 else None
            category_id_for_expense = getattr(subcat_orm, 'category_id_for_expense', subcat_orm.category_id)

            expense_in = schemas.ExpenseCreate(
                amount=amount, date=transaction_date, description=description,
                account_id=source_account_orm.id, category_id=category_id_for_expense,
                subcategory_id=subcat_orm.id, place_id=place_orm.id if place_orm else None,
                made_from=made_from
            )
            expenses_to_create_bulk.append(expense_in)

        elif transaction_type == "transfer" and len(usable_accounts) >= 2:
            from_acc_orm, to_acc_orm = random.sample(usable_accounts, 2)
            transfer_in = schemas.TransferCreate(
                amount=amount, date=transaction_date, description=f"Transfer to {to_acc_orm.name}",
                from_acc=from_acc_orm.id, to_acc=to_acc_orm.id
            )
            # Transfers are still created one-by-one
            await create_transfer(request=request, db=db, transfer_in=transfer_in, current_user=user)
            transfers_created_count += 1

    # --- Create Incomes and Expenses in Bulk ---
    if incomes_to_create_bulk:
        await create_incomes_bulk(request=request, db=db, incomes_in=incomes_to_create_bulk, current_user=user)
    if expenses_to_create_bulk:
        await create_expenses_bulk(request=request, db=db, expenses_in=expenses_to_create_bulk, current_user=user)

    recurring_created_count = 0
    if include_recurring and expense_subcategories:
        recurring_created_count = await _create_demo_recurring(
            db, user, usable_accounts, income_subcategories, expense_subcategories
        )

    total_generated = len(incomes_to_create_bulk) + len(expenses_to_create_bulk) + transfers_created_count

    enrich_event(
        request,
        demo_data={
            "total_generated": total_generated,
            "incomes": len(incomes_to_create_bulk),
            "expenses": len(expenses_to_create_bulk),
            "transfers": transfers_created_count,
            "recurring": recurring_created_count,
            "attempted": transactions_attempted,
        },
    )

    return schemas.Msg(msg=f"Successfully generated {total_generated} transactions ({len(incomes_to_create_bulk)} incomes, {len(expenses_to_create_bulk)} expenses, {transfers_created_count} transfers) and {recurring_created_count} recurring transactions for user {user_id}. Attempted to generate {transactions_attempted} based on num_transactions param.")


@router.post("/delete-user-financial-data", response_model=schemas.Msg, status_code=200)
async def delete_user_financial_data(
    request: Request,
    db: AsyncSession = Depends(deps.async_get_db),
    user_id: int = Body(..., embed=True, description="ID of the user whose financial data is to be deleted."),
    current_superuser: models.User = Depends(deps.get_current_active_superuser)
) -> Any:
    """
    Delete all financial data (recurring transactions and detection state, accounts, places, incomes,
    expenses, transfers) for a specified user.
    Only accessible by superusers.
    """
    mark_for_logging(request)
    enrich_event(
        request,
        user={"id": current_superuser.id, "email": current_superuser.email, "is_superuser": True},
        operation={"type": "delete_user_financial_data", "target_user_id": user_id},
    )

    user_to_clear = await crud.user.get(db, id=user_id)

    if not user_to_clear:
        raise HTTPException(status_code=404, detail=f"User with id {user_id} not found.")

    # delete_recurring (first, so the worker stops generating for this user):
    await db.execute(
        delete(models.RecurringTransaction).where(
            models.RecurringTransaction.owner_id == user_id
        )
    )
    # delete_recurring_detection (scan usage, merchant aliases, dismissals;
    # each references only the user):
    for detection_model in (
        models.RecurringDetectionUsage,
        models.RecurringMerchantAlias,
        models.RecurringSuggestionDismissal,
    ):
        await db.execute(
            delete(detection_model).where(detection_model.owner_id == user_id)
        )

    # delete_transfers:
    user_accounts_stmt = select(models.Account.id).where(models.Account.owner_id == user_id)
    user_account_ids_result = await db.execute(user_accounts_stmt)
    user_account_ids = [acc_id[0] for acc_id in user_account_ids_result.fetchall()]

    if user_account_ids:
        delete_transfers_stmt = delete(models.Transfer).where(
            or_(
                models.Transfer.from_acc.in_(user_account_ids),
                models.Transfer.to_acc.in_(user_account_ids)
            )
        )
        transfer_delete_result = await db.execute(delete_transfers_stmt)
        deleted_transfers_count = transfer_delete_result.rowcount
    else:
        deleted_transfers_count = 0


    # delete_incomes:
    delete_incomes_stmt = delete(models.Income).where(models.Income.owner_id == user_id)
    income_delete_result = await db.execute(delete_incomes_stmt)
    deleted_incomes_count = income_delete_result.rowcount

    # delete_expenses:
    delete_expenses_stmt = delete(models.Expense).where(models.Expense.owner_id == user_id)
    expense_delete_result = await db.execute(delete_expenses_stmt)
    deleted_expenses_count = expense_delete_result.rowcount

    # delete_accounts:
    delete_accounts_stmt = delete(models.Account).where(models.Account.owner_id == user_id)
    account_delete_result = await db.execute(delete_accounts_stmt)
    deleted_accounts_count = account_delete_result.rowcount

    # delete_places:
    delete_places_stmt = delete(models.Place).where(models.Place.owner_id == user_id)
    place_delete_result = await db.execute(delete_places_stmt)
    deleted_places_count = place_delete_result.rowcount

    await db.execute(
        delete(models.PlaceClassificationUsage).where(
            models.PlaceClassificationUsage.owner_id == user_id
        )
    )

    # Update user balances
    user_to_clear.balance_total = 0.0
    user_to_clear.balance_income = 0.0
    user_to_clear.balance_outcome = 0.0
    db.add(user_to_clear) # Add the user object to the session to mark it for update

    # Update category totals
    update_categories_stmt = (
        update(models.Category)
        .where(models.Category.owner_id == user_id)
        .values(total=0.0)
    )
    await db.execute(update_categories_stmt)

    # Update subcategory totals
    update_subcategories_stmt = (
        update(models.Subcategory)
        .where(models.Subcategory.owner_id == user_id)
        .values(total=0.0)
    )
    await db.execute(update_subcategories_stmt)

    deleted_counts = {
        "transfers": deleted_transfers_count,
        "incomes": deleted_incomes_count,
        "expenses": deleted_expenses_count,
        "accounts": deleted_accounts_count,
        "places": deleted_places_count
    }

    await db.commit()
    from app.utilities.redis import invalidate_user_cache

    await invalidate_user_cache(user_id)

    enrich_event(
        request,
        deletion_results=deleted_counts,
    )

    return schemas.Msg(
        msg=(f"Successfully deleted financial data for user {user_id}. "
             f"Deleted: {deleted_counts['accounts']} accounts, "
             f"{deleted_counts['incomes']} incomes, "
             f"{deleted_counts['expenses']} expenses, "
             f"{deleted_counts['transfers']} transfers.")
    )
