# TODO: refactor bulk to only update balance once and not for each expense
from datetime import datetime

from fastapi.encoders import jsonable_encoder
from typing import Optional

from sqlalchemy import Date, and_, asc, cast
from sqlalchemy import update as updateDb
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.expression import select

from app import crud
from app.crud.base import CRUDBase
from app.models.expense import Expense
from app.schemas.expense import ExpenseCreate, ExpenseUpdate


class CRUDExpense(CRUDBase[Expense, ExpenseCreate, ExpenseUpdate]):
    async def create_with_owner(
        self,
        db: AsyncSession,
        *,
        obj_in: ExpenseCreate,
        owner_id: int,
        recurring_id: Optional[int] = None,
    ) -> Expense:
        obj_in_data = jsonable_encoder(obj_in)

        # Convert date string to datetime object
        date_str = obj_in_data["date"]
        if date_str:
            try:
                obj_in_data["date"] = datetime.strptime(date_str, "%Y-%m-%d").date()
            except:
                obj_in_data["date"] = None

        # Update account balance
        if obj_in_data["account_id"]:
            update = await crud.account.update_by_id_and_field(
                db=db,
                owner_id=owner_id,
                id=obj_in_data["account_id"],
                column="total_expenses",
                amount=obj_in_data["amount"],
            )

            if update == None:
                obj_in_data["account_id"] = None

        if obj_in_data["category_id"]:
            category = await crud.category.get(db=db, id=obj_in_data["category_id"])

            if not category or category.owner_id != owner_id:
                obj_in_data["category_id"] = None
            else:
                await db.execute(
                    updateDb(category.__class__)
                    .where(category.__class__.id == category.id)
                    .values(total=category.total + obj_in_data["amount"])
                    .execution_options(synchronize_session="fetch")
                )
                await db.commit()

        if obj_in_data["subcategory_id"]:
            subcategory = await crud.subcategory.get(
                db=db, id=obj_in_data["subcategory_id"]
            )

            if not subcategory or subcategory.category_id != obj_in_data["category_id"] or subcategory.owner_id != owner_id:
                obj_in_data["subcategory_id"] = None
            else:
                # Update subcategory total
                await db.execute(
                    updateDb(subcategory.__class__)
                    .where(subcategory.__class__.id == subcategory.id)
                    .values(total=subcategory.total + obj_in_data["amount"])
                    .execution_options(synchronize_session="fetch")
                )
                await db.commit()

        if obj_in_data["place_id"]:
            place = await crud.place.get(db=db, id=obj_in_data["place_id"])

            if not place or place.owner_id != owner_id:
                obj_in_data["place_id"] = None

        # Update User balance and total outcomes
        await crud.user.update_balance(
            db=db, user_id=owner_id, is_Expense=True, amount=obj_in_data["amount"]
        )

        db_obj = self.model(
            **obj_in_data, owner_id=owner_id, recurring_id=recurring_id
        )
        db.add(db_obj)
        await db.commit()
        await db.refresh(db_obj)
        return db_obj

    async def create_multi_with_owner(
        self, db: AsyncSession, *, obj_list: list[ExpenseCreate], owner_id: int
    ) -> list[Expense]:
        created_expenses = []
        for obj_in in obj_list:
            expense = await self.create_with_owner(db, obj_in=obj_in, owner_id=owner_id)
            created_expenses.append(expense)
        return created_expenses

    async def remove_multi(self, db: AsyncSession, *, ids: list[int]) -> list[Expense]:
        removed_expenses = []
        for id in ids:
            expense = await self.remove(db, id=id)
            if expense:
                removed_expenses.append(expense)
        return removed_expenses

    async def get_multi_by_owner(
        self, db: AsyncSession, *, owner_id: int, skip: int = 0, limit: int = 100
    ) -> list[Expense]:
        result = await db.execute(
            select(self.model)
            .filter(Expense.owner_id == owner_id)
            .offset(skip)
            .limit(limit)
        )
        return result.scalars().all()

    async def get_multi_by_date(
        self,
        db: AsyncSession,
        *,
        owner_id: int,
        start_date: Date = None,
        end_date: str = None,
        account_id: Optional[int] = None,
    ) -> list[Expense]:
        query = select(self.model)

        conditions = [
            self.model.owner_id == owner_id,
            cast(self.model.date, Date) >= start_date,
            cast(self.model.date, Date) <= end_date,
        ]
        if account_id is not None:
            conditions.append(self.model.account_id == account_id)

        query = query.where(and_(*conditions)).order_by(asc(self.model.date))

        result = await db.execute(query)

        return result.scalars().all()


expense = CRUDExpense(Expense)
