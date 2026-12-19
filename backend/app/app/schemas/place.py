from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


def _validate_logo_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 512:
        raise ValueError("logo_url must be at most 512 characters")
    if not cleaned.lower().startswith("https://"):
        raise ValueError("logo_url must use the https:// scheme")
    return cleaned


# Shared properties
class PlaceBase(BaseModel):
    name: str | None = None
    is_online: bool | None = None
    domain: str | None = Field(default=None, max_length=255)
    logo_url: str | None = Field(default=None, max_length=512)

    @field_validator("logo_url")
    @classmethod
    def validate_logo_url(cls, value: str | None) -> str | None:
        return _validate_logo_url(value)


# Properties to receive on place creation
class PlaceCreate(PlaceBase):
    name: str
    import_id: int | None = None


# Properties to receive on place update
class PlaceUpdate(PlaceBase):
    updated_at: datetime | None = None


# Properties shared by models stored in DB
class PlaceInDBBase(PlaceBase):
    id: int
    owner_id: int
    import_id: int | None = None

    class Config:
        from_attributes = True


# Properties to return to client
class Place(PlaceInDBBase):
    pass


# Properties stored in DB
class PlaceInDB(PlaceInDBBase):
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DeletionResponse(BaseModel):
    message: str


PlaceClassificationSource = Literal["url", "known_brand", "heuristic", "ai", "unknown"]
PlaceClassificationStatus = Literal["detected", "unknown"]


class PlaceClassifyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    use_ai: bool = True


class PlaceClassificationResult(BaseModel):
    name: str
    status: PlaceClassificationStatus
    is_online: bool | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    domain: str | None = None
    logo_url: str | None = None
    source: PlaceClassificationSource
    reason: str | None = None


class PlaceClassifyAllRequest(BaseModel):
    apply_confident: bool = False
    use_ai: bool = True


class PlaceBulkClassificationItem(BaseModel):
    place_id: int
    name: str
    current_is_online: bool
    current_domain: str | None = None
    current_logo_url: str | None = None
    status: PlaceClassificationStatus
    suggested_is_online: bool | None = None
    suggested_domain: str | None = None
    suggested_logo_url: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    source: PlaceClassificationSource
    reason: str | None = None
    is_online_changed: bool = False
    logo_changed: bool = False
    applied: bool = False


class PlaceClassificationAccess(BaseModel):
    can_scan: bool
    unlimited: bool
    scans_remaining: int | None = None
    last_scan_at: datetime | None = None
    next_available_at: datetime | None = None


class PlaceClassifyAllResponse(BaseModel):
    total: int
    detected_count: int
    unknown_count: int
    changes_count: int
    logos_found_count: int
    applied_count: int
    scans_remaining: int | None = None
    last_scan_at: datetime | None = None
    next_available_at: datetime | None = None
    items: list[PlaceBulkClassificationItem]


class PlaceBulkUpdateItem(BaseModel):
    id: int
    is_online: bool | None = None
    domain: str | None = Field(default=None, max_length=255)
    logo_url: str | None = Field(default=None, max_length=512)

    @field_validator("logo_url")
    @classmethod
    def validate_logo_url(cls, value: str | None) -> str | None:
        return _validate_logo_url(value)


class PlaceBulkUpdateRequest(BaseModel):
    updates: list[PlaceBulkUpdateItem] = Field(..., max_length=500)


class PlaceBulkUpdateResponse(BaseModel):
    updated_count: int
    places: list[Place]


class PlaceCategoryBreakdown(BaseModel):
    id: int | None = None
    name: str
    color: str | None = None
    icon: str | None = None
    total_spent: float
    transaction_count: int
    share_pct: float


class PlaceAccountBreakdown(BaseModel):
    id: int | None = None
    name: str
    color: str | None = None
    total_spent: float
    transaction_count: int
    share_pct: float


class PlaceHighlight(BaseModel):
    id: int
    name: str
    is_online: bool
    domain: str | None = None
    logo_url: str | None = None
    total_spent: float
    transaction_count: int
    average_ticket: float
    share_pct: float


class PlaceChannelStats(BaseModel):
    total_spent: float
    transaction_count: int
    average_ticket: float
    share_pct: float
    place_count: int
    active_place_count: int


class PlaceChannelSplit(BaseModel):
    online: PlaceChannelStats
    physical: PlaceChannelStats


class PlaceTimelinePoint(BaseModel):
    bucket: date
    online: float
    physical: float
    total: float
    transaction_count: int


class PlaceDetailTimelinePoint(BaseModel):
    bucket: date
    total_spent: float
    transaction_count: int


class PlaceDayOfWeekPoint(BaseModel):
    weekday: int  # 0 = Monday ... 6 = Sunday
    total_spent: float
    transaction_count: int


class PlaceTransactionItem(BaseModel):
    id: int
    type: Literal["expense", "income"]
    amount: float
    date: date
    description: str | None = None
    category_id: int | None = None
    category_name: str | None = None
    category_color: str | None = None
    category_icon: str | None = None
    subcategory_id: int | None = None
    subcategory_name: str | None = None
    account_id: int | None = None
    account_name: str | None = None
    account_color: str | None = None


class PlaceAnalyticsItem(BaseModel):
    id: int
    name: str
    is_online: bool
    domain: str | None = None
    logo_url: str | None = None
    owner_id: int
    total_spent: float
    previous_total_spent: float | None = None
    spend_change_pct: float | None = None
    total_income: float
    transaction_count: int
    income_count: int
    average_ticket: float
    min_expense: float | None = None
    max_expense: float | None = None
    share_pct: float
    first_transaction_date: date | None = None
    last_transaction_date: date | None = None
    top_category: PlaceCategoryBreakdown | None = None


class PlaceAnalyticsPeriod(BaseModel):
    start_date: date | None = None
    end_date: date | None = None
    previous_start_date: date | None = None
    previous_end_date: date | None = None
    granularity: Literal["day", "month"]


class PlaceAnalyticsSummary(BaseModel):
    total_spent: float
    previous_total_spent: float | None = None
    spend_change_pct: float | None = None
    total_income: float
    total_transactions: int
    average_ticket: float
    total_places: int
    active_places: int
    online_places_count: int
    physical_places_count: int
    unassigned_spent: float
    unassigned_transactions: int
    tracked_spend_pct: float
    top_3_concentration_pct: float
    top_place_by_spend: PlaceHighlight | None = None
    most_frequent_place: PlaceHighlight | None = None


class PlacesAnalyticsResponse(BaseModel):
    period: PlaceAnalyticsPeriod
    summary: PlaceAnalyticsSummary
    channel_split: PlaceChannelSplit
    timeline: list[PlaceTimelinePoint]
    places: list[PlaceAnalyticsItem]


class PlaceDetailAnalyticsResponse(BaseModel):
    period: PlaceAnalyticsPeriod
    place: PlaceAnalyticsItem
    timeline: list[PlaceDetailTimelinePoint]
    categories: list[PlaceCategoryBreakdown]
    accounts: list[PlaceAccountBreakdown]
    day_of_week: list[PlaceDayOfWeekPoint]
    recent_transactions: list[PlaceTransactionItem]


class UnassignedExpensesAnalyticsResponse(BaseModel):
    period: PlaceAnalyticsPeriod
    total_spent: float
    transaction_count: int
    average_ticket: float
    min_expense: float | None = None
    max_expense: float | None = None
    share_of_all_spend_pct: float
    first_transaction_date: date | None = None
    last_transaction_date: date | None = None
    categories: list[PlaceCategoryBreakdown]
    accounts: list[PlaceAccountBreakdown]
    transactions: list[PlaceTransactionItem]
