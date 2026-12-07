import datetime as dt
from datetime import datetime
from enum import Enum

from pydantic import BaseModel

from app.models.asset import AssetClass, AssetType, Currency


# Portfolio Summary
class PortfolioSummary(BaseModel):
    """Overall portfolio summary with total values and performance."""

    total_value_usd: float
    total_value_mxn: float

    # Total invested by original currency
    total_invested_usd: float  # Sum of investments made in USD
    total_invested_mxn: float  # Sum of investments made in MXN

    # Combined total invested (converted to both currencies)
    total_invested_combined_usd: float  # All investments converted to USD
    total_invested_combined_mxn: float  # All investments converted to MXN

    # Overall performance
    total_gain_loss: float
    total_gain_loss_pct: float

    # Day change
    day_change: float | None = None
    day_change_pct: float | None = None

    # Counts
    total_holdings: int
    total_assets: int

    # Last updated
    last_updated: datetime


# Allocation breakdown item
class AllocationItem(BaseModel):
    """Single item in an allocation breakdown."""

    name: str
    value: str  # The enum value or identifier
    color: str | None = "#168FFF"  # Default color if not provided
    total_value_usd: float
    total_value_mxn: float
    percentage: float
    holdings_count: int


# Allocation by Asset Class
class AllocationByClass(BaseModel):
    """Portfolio allocation broken down by asset class."""

    total_value_usd: float
    total_value_mxn: float
    allocations: list[AllocationItem]

    # Breakdown
    equities: AllocationItem | None = None
    fixed_income: AllocationItem | None = None
    crypto: AllocationItem | None = None
    funds: AllocationItem | None = None


# Allocation by Currency
class AllocationByCurrency(BaseModel):
    """Portfolio allocation broken down by currency exposure."""

    total_value_usd: float
    total_value_mxn: float
    allocations: list[AllocationItem]

    # Breakdown
    usd_exposure: AllocationItem | None = None
    mxn_exposure: AllocationItem | None = None


# Allocation by Market
class AllocationByMarket(BaseModel):
    """Portfolio allocation broken down by market."""

    total_value_usd: float
    total_value_mxn: float
    allocations: list[AllocationItem]


# Allocation by Asset Type
class AllocationByType(BaseModel):
    """Portfolio allocation broken down by specific asset type."""

    total_value_usd: float
    total_value_mxn: float
    allocations: list[AllocationItem]


# Allocation by Country
class AllocationByCountry(BaseModel):
    """Portfolio allocation broken down by country."""

    total_value_usd: float
    total_value_mxn: float
    allocations: list[AllocationItem]


# Allocation by Account
class AllocationByAccount(BaseModel):
    """Portfolio allocation broken down by account."""

    total_value_usd: float
    total_value_mxn: float
    allocations: list[AllocationItem]


# Performance over time
class PerformancePeriod(str, Enum):
    ONE_WEEK = "1W"
    ONE_MONTH = "1M"
    THREE_MONTHS = "3M"
    SIX_MONTHS = "6M"
    YEAR_TO_DATE = "YTD"
    ONE_YEAR = "1Y"
    ALL = "ALL"


class PerformanceDataPoint(BaseModel):
    """Portfolio valuation on one day, in the response currency."""

    date: dt.date
    value: float
    invested: float
    gain_loss: float
    gain_loss_pct: float
    # Valued from price history before the portfolio's first stored snapshot;
    # drawn on the chart but not counted in the period's returns.
    estimated: bool = False


class PortfolioPerformance(BaseModel):
    """Value series and time-weighted, contribution-neutral return for a period."""

    period: PerformancePeriod
    currency: Currency
    start_date: dt.date
    end_date: dt.date
    start_value: float
    end_value: float
    net_contributions: float
    absolute_return: float
    # Time-weighted: how the holdings performed, ignoring when money was added.
    percentage_return: float
    # Modified Dietz: absolute_return over the capital at work; same sign as it.
    money_weighted_return: float
    # Active holdings omitted from estimated points (no price history, e.g. crypto/CETES).
    estimated_excluded_holdings: int = 0
    data_points: list[PerformanceDataPoint]


# Top holdings
class TopHolding(BaseModel):
    """Holding summary for top holdings list."""

    symbol: str
    name: str
    asset_class: AssetClass
    asset_type: AssetType
    quantity: float
    current_value_usd: float
    current_value_mxn: float
    percentage_of_portfolio: float
    gain_loss: float
    gain_loss_pct: float


class TopHoldingsResponse(BaseModel):
    """Response with top holdings by value."""

    holdings: list[TopHolding]
    total_shown: int
    total_holdings: int
