"""Category, subcategory, and place services shared by API and chat."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import crud, models, schemas
from app.services import place_classifier as place_classifier_service
from app.services import recurring as recurring_service
from app.services.errors import DomainError, NotFoundError, PermissionDeniedError


async def list_categories(
    db: AsyncSession, user: models.User, *, skip: int = 0, limit: int = 100
):
    if crud.user.is_superuser(user):
        return await crud.category.get_multi(db, skip=skip, limit=limit)
    return await crud.category.get_multi_by_owner(
        db=db, owner_id=user.id, skip=skip, limit=limit
    )


async def get_category(db: AsyncSession, user: models.User, category_id: int):
    result = await db.execute(
        select(models.Category)
        .options(selectinload(models.Category.subcategories))
        .filter(models.Category.id == category_id)
    )
    category = result.scalar_one_or_none()
    if not category:
        raise NotFoundError("Category not found")
    if not crud.user.is_superuser(user) and category.owner_id != user.id:
        raise PermissionDeniedError("Not enough permissions")
    return category


async def create_category(
    db: AsyncSession, user: models.User, category_in: schemas.CategoryCreate
):
    return await crud.category.create_with_owner(
        db=db, obj_in=category_in, owner_id=user.id
    )


async def update_category(
    db: AsyncSession,
    user: models.User,
    category_id: int,
    category_in: schemas.CategoryUpdate,
):
    category = await get_category(db, user, category_id)
    category_in.updated_at = datetime.now(timezone.utc)
    await crud.category.update(db=db, db_obj=category, obj_in=category_in)
    # CRUDBase.update() commits and refreshes the scalar fields, which expires
    # relationships. Re-fetch with get_category() so response serialization
    # never attempts the Category.subcategories lazy="raise_on_sql" loader.
    return await get_category(db, user, category_id)


async def delete_category(db: AsyncSession, user: models.User, category_id: int):
    category = await get_category(db, user, category_id)
    if category.is_income:
        raise DomainError("This item cannot be deleted")
    # Deleting a category also deletes its subcategories.
    subcategory_ids = await db.scalars(
        select(models.Subcategory.id).where(
            models.Subcategory.category_id == category_id
        )
    )
    await recurring_service.pause_for_deleted(db, "category", [category_id])
    await recurring_service.pause_for_deleted(db, "subcategory", list(subcategory_ids))
    await crud.category.remove(db=db, id=category_id)


async def list_subcategories(
    db: AsyncSession, user: models.User, *, skip: int = 0, limit: int = 100
):
    if crud.user.is_superuser(user):
        return await crud.subcategory.get_multi(db, skip=skip, limit=limit)
    return await crud.subcategory.get_multi_by_owner(
        db=db, owner_id=user.id, skip=skip, limit=limit
    )


async def get_subcategory(db: AsyncSession, user: models.User, subcategory_id: int):
    subcategory = await crud.subcategory.get(db=db, id=subcategory_id)
    if not subcategory:
        raise NotFoundError("Subcategory not found")
    if not crud.user.is_superuser(user) and subcategory.owner_id != user.id:
        raise PermissionDeniedError("Not enough permissions")
    return subcategory


async def create_subcategory(
    db: AsyncSession, user: models.User, subcategory_in: schemas.SubcategoryCreate
):
    category = await crud.category.get(db=db, id=subcategory_in.category_id)
    if not category or (
        not crud.user.is_superuser(user) and category.owner_id != user.id
    ):
        raise NotFoundError("Parent category not found")
    return await crud.subcategory.create_with_owner(
        db=db, obj_in=subcategory_in, owner_id=user.id
    )


async def update_subcategory(
    db: AsyncSession,
    user: models.User,
    subcategory_id: int,
    subcategory_in: schemas.SubcategoryUpdate,
):
    subcategory = await get_subcategory(db, user, subcategory_id)
    subcategory_in.updated_at = datetime.now(timezone.utc)
    return await crud.subcategory.update(
        db=db, db_obj=subcategory, obj_in=subcategory_in
    )


async def delete_subcategory(db: AsyncSession, user: models.User, subcategory_id: int):
    await get_subcategory(db, user, subcategory_id)
    await recurring_service.pause_for_deleted(db, "subcategory", [subcategory_id])
    await crud.subcategory.remove(db=db, id=subcategory_id)


async def list_places(
    db: AsyncSession, user: models.User, *, skip: int = 0, limit: int = 100
):
    if crud.user.is_superuser(user):
        return await crud.place.get_multi(db, skip=skip, limit=limit)
    return await crud.place.get_multi_by_owner(
        db=db, owner_id=user.id, skip=skip, limit=limit
    )


async def get_place(db: AsyncSession, user: models.User, place_id: int):
    place = await crud.place.get(db=db, id=place_id)
    if not place:
        raise NotFoundError("Place not found")
    if not crud.user.is_superuser(user) and place.owner_id != user.id:
        raise PermissionDeniedError("Not enough permissions")
    return place


async def create_place(
    db: AsyncSession, user: models.User, place_in: schemas.PlaceCreate
):
    payload = place_in.model_copy()

    if payload.domain is not None:
        payload.domain = place_classifier_service.normalize_domain(payload.domain)

    if payload.is_online is None:
        classification = await place_classifier_service.classify_place_name(
            payload.name, use_ai=True
        )
        payload.is_online = (
            classification.is_online
            if classification.status == "detected"
            and classification.is_online is not None
            else False
        )
        if not payload.domain and classification.domain:
            payload.domain = classification.domain
        if not payload.logo_url and classification.logo_url:
            payload.logo_url = classification.logo_url
    elif not payload.domain and not payload.logo_url:
        # User explicitly chose online/physical; still enrich brand domain/logo cheaply
        classification = await place_classifier_service.classify_place_name(
            payload.name, use_ai=False
        )
        if classification.domain:
            payload.domain = classification.domain
        if classification.logo_url:
            payload.logo_url = classification.logo_url

    if payload.domain and not payload.logo_url:
        payload.logo_url = place_classifier_service.build_favicon_url(payload.domain)

    return await crud.place.create_with_owner(db=db, obj_in=payload, owner_id=user.id)


async def update_place(
    db: AsyncSession,
    user: models.User,
    place_id: int,
    place_in: schemas.PlaceUpdate,
):
    place = await get_place(db, user, place_id)
    update_data = place_in.model_dump(exclude_unset=True)
    update_data["updated_at"] = datetime.now(timezone.utc)

    if "domain" in update_data:
        normalized_domain = place_classifier_service.normalize_domain(
            update_data["domain"]
        )
        update_data["domain"] = normalized_domain
        if "logo_url" not in update_data:
            update_data["logo_url"] = place_classifier_service.build_favicon_url(
                normalized_domain
            )
    elif "logo_url" in update_data and update_data["logo_url"] is not None:
        update_data["logo_url"] = update_data["logo_url"].strip() or None

    return await crud.place.update(db=db, db_obj=place, obj_in=update_data)


async def delete_place(db: AsyncSession, user: models.User, place_id: int):
    await get_place(db, user, place_id)
    await recurring_service.pause_for_deleted(db, "place", [place_id])
    await crud.place.remove(db=db, id=place_id)
