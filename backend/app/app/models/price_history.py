from datetime import date
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    UniqueConstraint,
)

from app.db.base_class import Base
from app.models.asset import Currency


class AssetDailyClose(Base):
    """One trading day's closing price of an asset, split-adjusted.

    Synced from the price provider by the portfolio snapshot worker; used to
    estimate portfolio history before the first stored snapshot.
    """

    __tablename__ = "asset_daily_close"
    __table_args__ = (
        UniqueConstraint("asset_id", "day", name="uq_asset_daily_close_asset_day"),
        CheckConstraint(
            "close > 0 AND close <= 1e15", name="ck_asset_daily_close_range"
        ),
    )

    id: int = Column(Integer, primary_key=True, index=True)
    asset_id: int = Column(
        Integer,
        ForeignKey("asset.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    day: date = Column(Date, nullable=False)
    close: Decimal = Column(Numeric(38, 8), nullable=False)
    currency: Currency = Column(Enum(Currency), nullable=False)


class UsdMxnDailyRate(Base):
    """One trading day's closing USD to MXN rate."""

    __tablename__ = "usd_mxn_daily_rate"
    __table_args__ = (
        CheckConstraint("rate > 0 AND rate <= 1e6", name="ck_usd_mxn_daily_rate_range"),
    )

    id: int = Column(Integer, primary_key=True, index=True)
    day: date = Column(Date, nullable=False, unique=True)
    rate: Decimal = Column(Numeric(20, 12), nullable=False)
