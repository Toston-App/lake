from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr

from app.schemas.place import PlaceClassificationAccess
from app.schemas.recurring_transaction import RecurringDetectionAccess


# Shared properties
class UserBase(BaseModel):
    uuid: Optional[str] = None
    email: Optional[EmailStr] = None
    is_active: Optional[bool] = True
    is_superuser: bool = False
    name: Optional[str] = None
    phone: Optional[str] = None
    # Country code in Currency format - https://simplelocalize.io/data/locales/
    country: Optional[str] = None
    balance_total: Optional[float] = 0.0
    balance_income: Optional[float] = 0.0
    balance_outcome: Optional[float] = 0.0
    # Default account for WhatsApp transactions
    default_account_id: Optional[int] = None


# Properties to receive via API on creation
class UserCreate(UserBase):
    email: EmailStr
    password: str


class UserCreateUuid(BaseModel):
    uuid: str


# Properties to receive via API on update
class UserUpdate(UserBase):
    password: Optional[str] = None
    updated_at: Optional[datetime] = None


class UserInDBBase(UserBase):
    id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# Additional properties to return via API
class User(UserInDBBase):
    pass


class UserGetMe(BaseModel):
    id: Optional[int] = None
    email: Optional[EmailStr] = None
    country: Optional[str] = None
    # Subscription tier slug ("free" | "tier1" | "tier2").
    # Populated by the /users/me endpoint from the (cached) entitlement.
    subscription_tier: Optional[str] = None
    # Recurring-detection scans left: 1/0 for free users, null when unlimited.
    recurring_detection: Optional[RecurringDetectionAccess] = None
    # Bulk place-classification access (1 scan every 60 days on free, unlimited on paid).
    place_classification: Optional[PlaceClassificationAccess] = None


# Additional properties stored in DB
class UserInDB(UserInDBBase):
    hashed_password: str
