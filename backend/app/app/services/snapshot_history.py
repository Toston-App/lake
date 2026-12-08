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
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import DateTime, bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import crud, models
from app.models.asset import Currency
from app.models.investment_transaction import TransactionType
from app.models.portfolio_snapshot import PortfolioSnapshot, PortfolioSnapshotHolding
from app.services import price_history
from app.services.ledger_math import (
    POSITION_TOLERANCE,
    HoldingBefore,
    LedgerEntry,
    LedgerError,
    LedgerRow,
    apply_to_position,
    backed_ledger_entries,
    transaction_rate,
)

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
ONE = Decimal("1")
PRICE_MAX_AGE = timedelta(days=7)
_LAST = 2**63

Moment = Callable[[LedgerRow], datetime]


def _executed(entry: LedgerRow) -> datetime:
    return entry.executed_at


def _recorded(entry: LedgerRow) -> datetime:
    return entry.created_at or entry.executed_at


@dataclass(frozen=True)
class Position:
    quantity: Decimal
    cost: Decimal  # in the holding's cost currency
    split_factor: Decimal  # product of the split ratios applied so far


@dataclass(frozen=True)
class ReplayResult:
    positions: list[Position]
    final_split_factor: Decimal


def positions_at(
    entries: Sequence[LedgerRow],
    moments: Sequence[datetime],
    *,
    cost_currency: Currency,
    fallback_rate: Decimal,
    when: Moment = _executed,
) -> ReplayResult:
    """The position after every entry dated at or before each of ``moments``,
    plus the final split factor after replaying the full ledger.

    ``moments`` must be ascending. Raises ``LedgerError`` when the ledger, in
    that order, removes more units than were held.
    """
    ordered = sorted(entries, key=lambda e: (when(e), e.id or _LAST))
    quantity, cost, factor = ZERO, ZERO, ONE
    index = 0
    result: list[Position] = []

    def _step(entry: LedgerRow) -> None:
        nonlocal quantity, cost, factor
        quantity, cost = apply_to_position(
            quantity,
            cost,
            entry,
            cost_currency=cost_currency,
            usd_mxn_rate=transaction_rate(entry) or fallback_rate,
        )
        if entry.transaction_type == TransactionType.SPLIT:
            factor *= entry.quantity

    for moment in moments:
        while index < len(ordered) and when(ordered[index]) <= moment:
            _step(ordered[index])
            index += 1
        result.append(Position(quantity, cost, factor))

    while index < len(ordered):
        _step(ordered[index])
        index += 1

    return ReplayResult(positions=result, final_split_factor=factor)


async def _snapshots(
    db: AsyncSession, owner_id: int, since: datetime | None
) -> list[PortfolioSnapshot]:
    """The owner's snapshots captured at or after ``since``, locked, oldest first."""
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


async def _rewrite_rows(
    db: AsyncSession,
    snapshots: Sequence[PortfolioSnapshot],
    target: _Target,
    new: Sequence[Position],
    row_factors: Sequence[Decimal],
    *,
    final_split_factor: Decimal = ONE,
) -> list[Decimal | None]:
    """Set the holding's row in each snapshot to ``new``; adjusts total values.

    ``row_factors[i]`` is the split factor the existing row's quantity reflects,
    so its value per unit converts to the new quantity's units. When no live
    ``assetprice`` exists for an unpriced day, falls back to ``asset_daily_close``
    scaled by ``final_split_factor / position.split_factor``. Returns the cost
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
    daily_closes = await price_history.daily_closes_on(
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
    before: HoldingBefore,
    after: Sequence[LedgerEntry],
    fallback_rate: Decimal,
    every_day: bool = False,
) -> int:
    """Rewrite the holding's past positions after its ledger went from ``before``
    to ``after``. Only days from the earliest changed entry on are touched, or
    all of them with ``every_day`` or a cost-currency change. Returns how many
    snapshots were rewritten. Does not commit.

    The days' invested totals change by the holding's cost difference. Where
    a day's row doesn't match ``before.entries`` (history written before the
    ledger was complete), its old cost is taken as row quantity ×
    ``before.avg_cost_basis``.
    """
    currency_changed = before.cost_currency != holding.cost_currency
    changed = set(before.entries) ^ set(after)
    if every_day or currency_changed:
        since = None
    elif changed:
        since = min(e.executed_at for e in changed)
    else:
        return 0

    snapshots = await _snapshots(db, holding.owner_id, since)
    if not snapshots:
        return 0
    moments = [s.captured_at for s in snapshots]
    try:
        old = positions_at(
            before.entries,
            moments,
            cost_currency=before.cost_currency,
            fallback_rate=fallback_rate,
        ).positions
    except LedgerError:
        # An old ledger that doesn't add up: its rows' costs are estimated.
        old = [Position(ZERO, ZERO, ONE)] * len(moments)
    try:
        replayed = positions_at(
            after,
            moments,
            cost_currency=holding.cost_currency,
            fallback_rate=fallback_rate,
        )
    except LedgerError:
        # The new ledger was validated before this; never block the change.
        logger.warning("Holding %s history not rewritten", holding.id, exc_info=True)
        return 0

    had_rows = [_row(s, holding.id) for s in snapshots]
    old_costs = [
        ZERO
        if row is None
        else (
            position.cost
            if abs(position.quantity - row.quantity) <= POSITION_TOLERANCE
            else row.quantity * before.avg_cost_basis
        )
        for row, position in zip(had_rows, old, strict=True)
    ]
    counted = await _rewrite_rows(
        db,
        snapshots,
        _Target(holding.id, holding.asset_id),
        replayed.positions,
        [p.split_factor for p in old],
        final_split_factor=replayed.final_split_factor,
    )
    for snapshot, old_cost, new_cost in zip(snapshots, old_costs, counted, strict=True):
        if before.cost_currency == holding.cost_currency:
            _add_invested(
                snapshot, holding.cost_currency, (new_cost or ZERO) - old_cost
            )
        else:
            _add_invested(snapshot, before.cost_currency, -old_cost)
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
        replayed = positions_at(entries, moments, **kwargs)
        new = replayed.positions
        # Rows written by the worker followed the order transactions were
        # recorded in; rows already rebuilt follow execution order. Use the
        # split factor of whichever replay matches the stored quantity.
        try:
            recorded = positions_at(
                entries, moments, when=_recorded, **kwargs
            ).positions
        except LedgerError:
            recorded = new
        factors = []
        for snapshot, by_execution, by_record in zip(
            snapshots, new, recorded, strict=True
        ):
            row = _row(snapshot, holding.id)
            matches_record = row is not None and (
                abs(row.quantity - by_record.quantity) <= POSITION_TOLERANCE
                and abs(row.quantity - by_execution.quantity) > POSITION_TOLERANCE
            )
            factors.append(
                by_record.split_factor if matches_record else by_execution.split_factor
            )
        plans.append((holding, new, factors, replayed.final_split_factor))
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
            _Target(holding.id, holding.asset_id),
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
) -> list[LedgerEntry] | None:
    """The holding's ledger, plus an unsaved opening for units it doesn't
    explain. None when no opening can explain the stored position."""
    transactions = await crud.investment_transaction.get_all_by_holding(
        db, holding_id=holding.id, owner_id=holding.owner_id
    )
    return backed_ledger_entries(holding, transactions, fallback_rate=fallback_rate)
