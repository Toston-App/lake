from datetime import date
from typing import List, Optional, Union

from sqlalchemy import and_, or_, union_all, select, literal_column, null
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.models.account import Account
from app.models.category import Category
from app.models.expense import Expense
from app.models.income import Income
from app.models.place import Place
from app.models.subcategory import Subcategory
from app.models.transfer import Transfer
from app.schemas.transaction import AmountOperator, OrderDirection, TransactionType
from fastapi_pagination import Page
from fastapi_pagination.bases import AbstractParams
from fastapi_pagination.ext.sqlalchemy import paginate

async def get_multi_by_owner_with_filters(
    db: AsyncSession,
    *,
    owner_id: int,
    order: OrderDirection = OrderDirection.desc,
    search: Optional[str] = None,
    amount: Optional[float] = None,
    amount_operator: Optional[AmountOperator] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    accounts: Optional[List[int]] = None,
    categories: Optional[List[int]] = None,
    places: Optional[List[int]] = None,
    transaction_type: Optional[List[TransactionType]] = None,
    recurring: Optional[bool] = None,
    params: AbstractParams | None = None,
    load_relations: bool = True,
) -> Page[Union[Expense, Income, Transfer]]:
    # =========================================================================
    # PHASE 1: Build a UNION query to get the correct IDs for the page
    # =========================================================================

    # Define common columns for the UNION. The names are arbitrary but must be consistent.
    # We must use null() for columns that don't exist in a particular table.
    expense_subquery = (
        select(
            Expense.id.label("id"),
            literal_column("'expense'").label("type"),
            Expense.date.label("date"),
            Expense.created_at.label("created_at"),
        )
        .where(Expense.owner_id == owner_id)
    )

    income_subquery = select(
        Income.id.label("id"),
        literal_column("'income'").label("type"),
        Income.date.label("date"),
        Income.created_at.label("created_at"),
    ).where(Income.owner_id == owner_id)
    if categories:
        income_subquery = income_subquery.join(
            Subcategory, Income.subcategory_id == Subcategory.id, isouter=True
        )

    transfer_subquery = (
        select(
            Transfer.id.label("id"),
            literal_column("'transfer'").label("type"),
            Transfer.date.label("date"),
            Transfer.created_at.label("created_at"),
        )
        .where(Transfer.owner_id == owner_id)
    )

    if start_date:
        expense_subquery = expense_subquery.where(Expense.date >= start_date)
        income_subquery = income_subquery.where(Income.date >= start_date)
        transfer_subquery = transfer_subquery.where(Transfer.date >= start_date)
    if end_date:
        expense_subquery = expense_subquery.where(Expense.date <= end_date)
        income_subquery = income_subquery.where(Income.date <= end_date)
        transfer_subquery = transfer_subquery.where(Transfer.date <= end_date)

    if search:
        search_term = f"%{search}%"
        expense_subquery = expense_subquery.where(Expense.description.ilike(search_term))
        income_subquery = income_subquery.where(Income.description.ilike(search_term))
        transfer_subquery = transfer_subquery.where(Transfer.description.ilike(search_term))

    if amount and amount_operator:
        if amount_operator == AmountOperator.equal:
            expense_subquery = expense_subquery.where(Expense.amount == amount)
            income_subquery = income_subquery.where(Income.amount == amount)
            transfer_subquery = transfer_subquery.where(Transfer.amount == amount)
        elif amount_operator == AmountOperator.less:
            expense_subquery = expense_subquery.where(Expense.amount < amount)
            income_subquery = income_subquery.where(Income.amount < amount)
            transfer_subquery = transfer_subquery.where(Transfer.amount < amount)
        elif amount_operator == AmountOperator.greater:
            expense_subquery = expense_subquery.where(Expense.amount > amount)
            income_subquery = income_subquery.where(Income.amount > amount)
            transfer_subquery = transfer_subquery.where(Transfer.amount > amount)

    if accounts:
        expense_subquery = expense_subquery.where(Expense.account_id.in_(accounts))
        income_subquery = income_subquery.where(Income.account_id.in_(accounts))
        # Apply the OR condition in the WHERE clause, not the SELECT statement
        transfer_subquery = transfer_subquery.where(
            or_(Transfer.from_acc.in_(accounts), Transfer.to_acc.in_(accounts))
        )

    if places:
        expense_subquery = expense_subquery.where(Expense.place_id.in_(places))
        income_subquery = income_subquery.where(Income.place_id.in_(places))
        # Transfers don't have places, so filter them out if a place is selected
        transfer_subquery = transfer_subquery.where(literal_column("1=0")) 

    if categories:
        expense_subquery = expense_subquery.where(Expense.category_id.in_(categories))
        income_subquery = income_subquery.where(Subcategory.category_id.in_(categories))
        # Transfers don't have categories, so filter them out
        transfer_subquery = transfer_subquery.where(literal_column("1=0"))

    # True keeps only transactions generated by a recurring series, False only the rest
    if recurring is not None:
        if recurring:
            expense_subquery = expense_subquery.where(Expense.recurring_id.is_not(None))
            income_subquery = income_subquery.where(Income.recurring_id.is_not(None))
            transfer_subquery = transfer_subquery.where(Transfer.recurring_id.is_not(None))
        else:
            expense_subquery = expense_subquery.where(Expense.recurring_id.is_(None))
            income_subquery = income_subquery.where(Income.recurring_id.is_(None))
            transfer_subquery = transfer_subquery.where(Transfer.recurring_id.is_(None))

    # Combine the subqueries into a single UNION
    # The selected columns are now simpler and consistent
    subqueries = []
    if not transaction_type or TransactionType.expense in transaction_type:
        subqueries.append(expense_subquery)
    if not transaction_type or TransactionType.income in transaction_type:
        subqueries.append(income_subquery)
    if not transaction_type or TransactionType.transfer in transaction_type:
        subqueries.append(transfer_subquery)

    if not subqueries:
        return Page(items=[], total=0, page=1, size=0)

    union_query = union_all(*subqueries).cte("union_query")

    # Now, select from the UNION, sort, and paginate it
    # Order by date first, then by created_at as secondary sort for consistent ordering
    if order == OrderDirection.desc:
        order_clause = [union_query.c.date.desc(), union_query.c.created_at.desc()]
    else:
        order_clause = [union_query.c.date.asc(), union_query.c.created_at.desc()]

    paginated_ids_query = (
        select(union_query.c.id, union_query.c.type, union_query.c.date)
        .order_by(*order_clause)
    )

    async def _hydrate_transactions(paginated_results: list) -> list:
        # =========================================================================
        # PHASE 2: "Hydrate" the IDs into full SQLAlchemy objects
        # =========================================================================

        # Separate the IDs by type
        expense_ids = [r.id for r in paginated_results if r.type == 'expense']
        income_ids = [r.id for r in paginated_results if r.type == 'income']
        transfer_ids = [r.id for r in paginated_results if r.type == 'transfer']

        final_results = {}

        # Fetch all the necessary objects in targeted queries
        if expense_ids:
            stmt = select(Expense).where(Expense.id.in_(expense_ids))
            if load_relations:
                stmt = stmt.options(
                    joinedload(Expense.account),
                    joinedload(Expense.category).selectinload(Category.subcategories),
                    joinedload(Expense.subcategory),
                    joinedload(Expense.place),
                )
            expenses = (await db.execute(stmt)).scalars().all()
            for e in expenses:
                e.type = "expense"
                final_results[('expense', e.id)] = e

        if income_ids:
            stmt = select(Income).where(Income.id.in_(income_ids))
            if load_relations:
                stmt = stmt.options(
                    joinedload(Income.account),
                    joinedload(Income.subcategory).joinedload(Subcategory.category).selectinload(Category.subcategories),
                    joinedload(Income.place),
                )
            incomes = (await db.execute(stmt)).scalars().all()
            for i in incomes:
                i.type = "income"
                final_results[('income', i.id)] = i

        if transfer_ids:
            stmt = select(Transfer).where(Transfer.id.in_(transfer_ids))
            if load_relations:
                stmt = stmt.options(
                    joinedload(Transfer.account_from),
                    joinedload(Transfer.account_to),
                )
            transfers = (await db.execute(stmt)).scalars().all()
            for t in transfers:
                t.type = "transfer"
                final_results[('transfer', t.id)] = t

        # Sort the final hydrated objects based on the order from our paginated query
        return [final_results[(r.type, r.id)] for r in paginated_results]

    return await paginate(db, paginated_ids_query, params=params, transformer=_hydrate_transactions)
