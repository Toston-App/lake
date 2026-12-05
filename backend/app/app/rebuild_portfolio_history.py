"""Rebuild stored portfolio snapshots from the current investment ledger.

Run once after deploying snapshot history rewrites, to fix history written
before then: holdings deleted since, transactions recorded with past dates,
edited or deleted. Dry run by default; --apply commits.

    python -m app.rebuild_portfolio_history [--owner ID] [--apply]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict

from sqlalchemy import select

from app.db.session import async_session
from app.models.portfolio_snapshot import PortfolioSnapshot
from app.services.currency_converter import CurrencyConverter
from app.services.snapshot_history import rebuild_owner


async def _run(*, owner_id: int | None, apply: bool) -> None:
    rate = await CurrencyConverter.get_usd_to_mxn_rate()
    async with async_session() as db:
        if owner_id is None:
            owners = (
                (await db.execute(select(PortfolioSnapshot.owner_id).distinct()))
                .scalars()
                .all()
            )
        else:
            owners = [owner_id]

    for owner in sorted(owners):
        # One transaction per owner, so a failure leaves the others done.
        async with async_session() as db:
            report = await rebuild_owner(db, owner, fallback_rate=rate)
            if apply and not report.skipped_holdings:
                await db.commit()
            else:
                await db.rollback()
        print(json.dumps({**asdict(report), "applied": apply}, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", type=int, help="only this owner")
    parser.add_argument("--apply", action="store_true", help="commit the changes")
    args = parser.parse_args()
    asyncio.run(_run(owner_id=args.owner, apply=args.apply))


if __name__ == "__main__":
    main()
