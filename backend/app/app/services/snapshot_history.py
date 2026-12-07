"""Keep stored portfolio snapshots in line with the ledger.

A snapshot records each holding's quantity and value on a past day. When a
transaction is recorded with a past date, edited or deleted, or a holding is
deleted, the days it affects are rewritten so the history reads as if the
ledger had always been this way. Without this the performance chart reads the
correction as money added or withdrawn on the day it was made.

A rewritten day keeps that day's market price: the stored value per unit when
the holding was already in the snapshot, else the asset price recorded closest
before the snapshot (at most a week old), else the split-adjusted daily close
on or before the snapshot date (at most a week old, scaled back to that day's
share basis). A day with none of these gets no position for the holding, and
its cost is left out of that day's invested total, as the snapshot worker does
for unpriced holdings.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import Date, DateTime, bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import crud, models
from app.models.asset import Currency
from app.models.investment_transaction import TransactionType
from app.models.portfolio_snapshot import PortfolioSnapshot, PortfolioSnapshotHolding
from app.services import investment_ledger as ledger

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
ONE = Decimal("1")
PRICE_MAX_AGE = timedelta(days=7)
_LAST = 2**63

if TYPE_CHECKING:
    Moment = Callable[[ledger.LedgerRow], datetime]


def _executed(entry: ledger.LedgerRow) -> datetime:
    return entry.executed_at


def _recorded(entry: ledger.LedgerRow) -> datetime:
    return entry.created_at or entry.executed_at


@dataclass(frozen=True)
class Position:
    quantity: Decimal
    cost: Decimal  # in the holding's cost currency
    split_factor: Decimal  # product of the split ratios applied so far


def positions_at(
    entries: Sequence[ledger.LedgerRow],
    moments: Sequence[datetime],
    *,
    cost_currency: Currency,
    fallback_rate: Decimal,
    when: Moment = _executed,
) -> list[Position]:
    """The position after every entry dated at or before each of `moments`.

    `moments` must be ascending. Raises LedgerError when the ledger, in that
    order, removes more units than were held.
    """
    ordered = sorted(entries, key=lambda e: (when(e), e.id or _LAST))
    quantity, cost, factor = ZERO, ZERO, ONE
    index = 0
    result = []
    for moment in moments:
        while index < len(ordered) and when(ordered[index]) <= moment:
            entry = ordered[index]
            quantity, cost = ledger.apply_to_position(
                quantity,
                cost,
                entry,
                cost_currency=cost_currency,
                usd_mxn_rate=ledger.transaction_rate(entry) or fallback_rate,
            )
            if entry.transaction_type == TransactionType.SPLIT:
                factor *= entry.quantity
            index += 1
        result.append(Position(quantity, cost, factor))
    return result


async def _snapshots(
    db: AsyncSession, owner_id: int, since: datetime | None
) -> list[PortfolioSnapshot]:
    """The owner's snapshots captured at or after `since`, locked, oldest first."""
    query = select(PortfolioSnapshot).where(PortfolioSnapshot.owner_id == owner_id)
    if since is not None:
        query = query.where(PortfolioSnapshot.captured_at >= since)
    result = await db.execute(
        query.order_by(PortfolioSnapshot.captured_at.asc())
        .options(selectinload(PortfolioSnapshot.positions))
        .with_for_update(of=PortfolioSnapshot)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


_PRICES_AT = text(
    """
    SELECT t.idx, p.price, p.currency
    FROM unnest(CAST(:moments AS timestamptz[])) WITH ORDINALITY AS t(at, idx)
    JOIN LATERAL (
        SELECT price, currency FROM assetprice
        WHERE asset_id = :asset_id
          AND fetched_at <= t.at
          AND fetched_at > t.at - CAST(:max_age AS interval)
        ORDER BY fetched_at DESC
        LIMIT 1
    ) p ON true
    """
).bindparams(bindparam("moments", type_=ARRAY(DateTime(timezone=True))))


async def _prices_at(
    db: AsyncSession, asset_id: int, moments: Sequence[datetime]
) -> dict[int, tuple[Decimal, Currency]]:
    """The asset's last recorded price before each moment, keyed by index."""
    if not moments:
        return {}
    rows = await db.execute(
        _PRICES_AT,
        {"moments": list(moments), "asset_id": asset_id, "max_age": PRICE_MAX_AGE},
    )
    return {
        int(idx) - 1: (Decimal(price), Currency(currency))
        for idx, price, currency in rows.all()
    }


_DAILY_CLOSES_AT = text(
    """
    SELECT t.idx, c.close, c.currency
    FROM unnest(CAST(:days AS date[])) WITH ORDINALITY AS t(day, idx)
    JOIN LATERAL (
        SELECT close, currency FROM asset_daily_close
        WHERE asset_id = :asset_id
          AND day <= t.day
          AND day >= t.day - CAST(:max_age_days AS integer)
        ORDER BY day DESC
        LIMIT 1
    ) c ON true
    """
).bindparams(bindparam("days", type_=ARRAY(Date)))


async def _daily_closes_at(
    db: AsyncSession, asset_id: int, days: Sequence[date]
) -> dict[int, tuple[Decimal, Currency]]:
    """The asset's last split-adjusted daily close on or before each day."""
    if not days:
        return {}
    rows = await db.execute(
        _DAILY_CLOSES_AT,
        {
            "days": list(days),
            "asset_id": asset_id,
            "max_age_days": PRICE_MAX_AGE.days,
        },
    )
    return {
        int(idx) - 1: (Decimal(close), Currency(currency))
        for idx, close, currency in rows.all()
    }


def _unit_value(
    price: Decimal, currency: Currency, usd_mxn_rate: Decimal
) -> tuple[Decimal, Decimal]:
    if currency == Currency.USD:
        return price, price * usd_mxn_rate
    return price / usd_mxn_rate, price


def _row(
    snapshot: PortfolioSnapshot, holding_id: int
) -> PortfolioSnapshotHolding | None:
    return next((p for p in snapshot.positions if p.holding_id == holding_id), None)


def _add_invested(
    snapshot: PortfolioSnapshot, currency: Currency, amount: Decimal
) -> None:
    if currency == Currency.USD:
        snapshot.total_invested_usd = max(ZERO, snapshot.total_invested_usd + amount)
    else:
        snapshot.total_invested_mxn = max(ZERO, snapshot.total_invested_mxn + amount)


@dataclass(frozen=True)
class _Target:
    holding_id: int
    asset_id: int
    cost_currency: Currency


async def _rewrite_rows(
    db: AsyncSession,
    snapshots: Sequence[PortfolioSnapshot],
    target: _Target,
    new: Sequence[Position],
    row_factors: Sequence[Decimal],
    *,
    final_split_factor: Decimal = ONE,
) -> list[Decimal | None]:
    """Set the holding's row in each snapshot to `new`; adjusts total values.

    `row_factors[i]` is the split factor the existing row's quantity reflects,
    so its value per unit converts to the new quantity's units. When no live
    `assetprice` exists for an unpriced day, falls back to `asset_daily_close`
    scaled by `final_split_factor / position.split_factor`. Returns the cost
    each snapshot now counts for the holding (None: no row).
    """
    rows = [_row(s, target.holding_id) for s in snapshots]
    unpriced = [
        i
        for i, (row, position) in enumerate(zip(rows, new, strict=True))
        if position.quantity > 0 and (row is None or row.quantity <= 0)
    ]
    prices = await _prices_at(
        db, target.asset_id, [snapshots[i].captured_at for i in unpriced]
    )
    price_by_snapshot = {unpriced[k]: v for k, v in prices.items()}
    still_unpriced = [i for i in unpriced if i not in price_by_snapshot]
    daily_closes = await _daily_closes_at(
        db, target.asset_id, [snapshots[i].snapshot_date for i in still_unpriced]
    )
    daily_close_by_snapshot = {still_unpriced[k]: v for k, v in daily_closes.items()}

    counted: list[Decimal | None] = []
    for i, (snapshot, row, position) in enumerate(
        zip(snapshots, rows, new, strict=True)
    ):
        unit: tuple[Decimal, Decimal] | None = None
        if position.quantity > 0:
            if row is not None and row.quantity > 0:
                scale = row_factors[i] / position.split_factor
                unit = (
                    row.value_usd / row.quantity * scale,
                    row.value_mxn / row.quantity * scale,
                )
            elif i in price_by_snapshot:
                price, currency = price_by_snapshot[i]
                unit = _unit_value(price, currency, snapshot.usd_mxn_rate)
            elif i in daily_close_by_snapshot:
                close, currency = daily_close_by_snapshot[i]
                scale = final_split_factor / position.split_factor
                unit = _unit_value(close * scale, currency, snapshot.usd_mxn_rate)

        old_usd = row.value_usd if row is not None else ZERO
        old_mxn = row.value_mxn if row is not None else ZERO
        if unit is None:
            new_usd = new_mxn = ZERO
            if row is not None:
                snapshot.positions.remove(row)
            counted.append(None)
        else:
            new_usd = position.quantity * unit[0]
            new_mxn = position.quantity * unit[1]
            if row is None:
                row = PortfolioSnapshotHolding(
                    holding_id=target.holding_id, asset_id=target.asset_id
                )
                snapshot.positions.append(row)
            row.quantity = position.quantity
            row.value_usd = new_usd
            row.value_mxn = new_mxn
            counted.append(position.cost)
        snapshot.holdings_count = len(snapshot.positions)
        snapshot.total_value_usd = max(
            ZERO, snapshot.total_value_usd - old_usd + new_usd
        )
        snapshot.total_value_mxn = max(
            ZERO, snapshot.total_value_mxn - old_mxn + new_mxn
        )
    return counted


async def rewrite_holding(
    db: AsyncSession,
    holding: models.Holding,
    *,
    before: Sequence[ledger.LedgerEntry],
    after: Sequence[ledger.LedgerEntry],
    fallback_rate: Decimal,
    previous_avg_cost_basis: Decimal | None = None,
    old_cost_currency: Currency | None = None,
    every_day: bool = False,
) -> int:
    """Rewrite the holding's past positions after its ledger went from `before`
    to `after`. Only days from the earliest changed entry on are touched, or
    all of them with `every_day`. Returns how many snapshots were rewritten.
    Does not commit.

    The days' invested totals change by the holding's cost difference. Where
    a day's row doesn't match `before` (history written before the ledger was
    complete), its old cost is taken as row quantity × `previous_avg_cost_basis`.
    """
    changed = set(before) ^ set(after)
    if every_day:
        since = None
    elif changed:
        since = min(e.executed_at for e in changed)
    else:
        return 0

    snapshots = await _snapshots(db, holding.owner_id, since)
    if not snapshots:
        return 0
    moments = [s.captured_at for s in snapshots]
    old_currency = old_cost_currency or holding.cost_currency
    fallback_avg_cost = (
        previous_avg_cost_basis
        if previous_avg_cost_basis is not None
        else holding.avg_cost_basis
    )
    try:
        old = positions_at(
            before,
            moments,
            cost_currency=old_currency,
            fallback_rate=fallback_rate,
        )
    except ledger.LedgerError:
        # An old ledger that doesn't add up: its rows' costs are estimated.
        old = [Position(ZERO, ZERO, ONE)] * len(moments)
    try:
        *new, final = positions_at(
            after,
            [*moments, datetime.max.replace(tzinfo=timezone.utc)],
            cost_currency=holding.cost_currency,
            fallback_rate=fallback_rate,
        )
    except ledger.LedgerError:
        # The new ledger was validated before this; never block the change.
        logger.warning("Holding %s history not rewritten", holding.id, exc_info=True)
        return 0

    had_rows = [_row(s, holding.id) for s in snapshots]
    old_costs = [
        ZERO
        if row is None
        else (
            position.cost
            if abs(position.quantity - row.quantity) <= ledger.POSITION_TOLERANCE
            else row.quantity * fallback_avg_cost
        )
        for row, position in zip(had_rows, old, strict=True)
    ]
    counted = await _rewrite_rows(
        db,
        snapshots,
        _Target(holding.id, holding.asset_id, holding.cost_currency),
        new,
        [p.split_factor for p in old],
        final_split_factor=final.split_factor,
    )
    for snapshot, old_cost, new_cost in zip(snapshots, old_costs, counted, strict=True):
        if old_currency == holding.cost_currency:
            _add_invested(
                snapshot, holding.cost_currency, (new_cost or ZERO) - old_cost
            )
        else:
            _add_invested(snapshot, old_currency, -old_cost)
            _add_invested(snapshot, holding.cost_currency, new_cost or ZERO)
    return len(snapshots)


@dataclass
class OwnerRebuild:
    owner_id: int
    snapshots: int = 0
    holdings: int = 0
    orphan_rows_removed: int = 0
    skipped_holdings: list[int] = field(default_factory=list)


async def rebuild_owner(
    db: AsyncSession, owner_id: int, *, fallback_rate: Decimal
) -> OwnerRebuild:
    """Rebuild every stored snapshot of an owner from the current ledger.

    For history written before snapshots followed ledger changes: positions of
    holdings that no longer exist are removed, every holding's quantity is
    replayed by execution date, and the invested totals are recomputed. A
    holding no ledger can explain is reported and the owner left unchanged.
    Does not commit.
    """
    report = OwnerRebuild(owner_id)
    snapshots = await _snapshots(db, owner_id, None)
    if not snapshots:
        return report
    moments = [s.captured_at for s in snapshots]
    holdings = await crud.holding.get_by_owner(db, owner_id=owner_id, limit=None)

    plans = []
    for holding in holdings:
        entries = await _backed_entries(db, holding, fallback_rate)
        if entries is None:
            report.skipped_holdings.append(holding.id)
            continue
        kwargs = {
            "cost_currency": holding.cost_currency,
            "fallback_rate": fallback_rate,
        }
        *new, final = positions_at(
            entries,
            [*moments, datetime.max.replace(tzinfo=timezone.utc)],
            **kwargs,
        )
        # Rows written by the worker followed the order transactions were
        # recorded in; rows already rebuilt follow execution order. Use the
        # split factor of whichever replay matches the stored quantity.
        try:
            recorded = positions_at(entries, moments, when=_recorded, **kwargs)
        except ledger.LedgerError:
            recorded = new
        factors = []
        for snapshot, by_execution, by_record in zip(
            snapshots, new, recorded, strict=True
        ):
            row = _row(snapshot, holding.id)
            matches_record = row is not None and (
                abs(row.quantity - by_record.quantity) <= ledger.POSITION_TOLERANCE
                and abs(row.quantity - by_execution.quantity)
                > ledger.POSITION_TOLERANCE
            )
            factors.append(
                by_record.split_factor if matches_record else by_execution.split_factor
            )
        plans.append((holding, new, factors, final.split_factor))
    if report.skipped_holdings:
        return report

    holding_ids = {h.id for h in holdings}
    for snapshot in snapshots:
        for row in [p for p in snapshot.positions if p.holding_id not in holding_ids]:
            snapshot.total_value_usd = max(
                ZERO, snapshot.total_value_usd - row.value_usd
            )
            snapshot.total_value_mxn = max(
                ZERO, snapshot.total_value_mxn - row.value_mxn
            )
            snapshot.positions.remove(row)
            report.orphan_rows_removed += 1
        snapshot.holdings_count = len(snapshot.positions)
        snapshot.total_invested_usd = ZERO
        snapshot.total_invested_mxn = ZERO

    for holding, new, factors, final_factor in plans:
        counted = await _rewrite_rows(
            db,
            snapshots,
            _Target(holding.id, holding.asset_id, holding.cost_currency),
            new,
            factors,
            final_split_factor=final_factor,
        )
        for snapshot, cost in zip(snapshots, counted, strict=True):
            _add_invested(snapshot, holding.cost_currency, cost or ZERO)
        report.holdings += 1
    report.snapshots = len(snapshots)
    return report


async def _backed_entries(
    db: AsyncSession, holding: models.Holding, fallback_rate: Decimal
) -> list[ledger.LedgerEntry] | None:
    """The holding's ledger, plus an unsaved opening for units it doesn't
    explain. None when no opening can explain the stored position."""
    transactions = await ledger.holding_transactions(db, holding)
    entries = ledger.ledger_entries(transactions)
    stored = (holding.quantity, holding.total_invested)
    try:
        replayed = ledger.replay_position(
            entries, cost_currency=holding.cost_currency, fallback_rate=fallback_rate
        )
        if ledger.same_position(replayed, stored):
            return entries
    except ledger.LedgerError:
        pass
    opening = ledger.opening_position(
        entries,
        current=stored,
        cost_currency=holding.cost_currency,
        fallback_rate=fallback_rate,
    )
    if opening is None or opening[0] <= 0:
        return None
    quantity, cost = opening
    executed_at = ledger.opening_date(holding, entries)
    return [
        *entries,
        ledger.LedgerEntry(
            id=None,
            transaction_type=TransactionType.TRANSFER_IN,
            quantity=quantity,
            price_per_unit=cost / quantity,
            total_amount=cost,
            fees=ZERO,
            currency=holding.cost_currency,
            exchange_rate_to_usd=None,
            exchange_rate_to_mxn=None,
            executed_at=executed_at,
            created_at=executed_at,
            is_opening=True,
        ),
    ]
