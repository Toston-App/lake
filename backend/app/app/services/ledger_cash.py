"""Cash-balance adjustments for investment ledger mutations."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.models.asset import Currency
from app.models.investment_transaction import TransactionType
from app.services.ledger_math import LedgerError, convert_amount, transaction_rate


def cash_balance_currency(current_user: models.User) -> Currency:
    # TODO: replace country with separate locale and currency fields. Until then,
    # accept both the legacy currency values and the newer locale values.
    currency_by_country = {
        "USD": Currency.USD,
        "en-US": Currency.USD,
        "MXN": Currency.MXN,
        "es-MX": Currency.MXN,
    }
    currency = currency_by_country.get(current_user.country or "")
    if currency is None:
        raise LedgerError(
            422, "Cash balance currency must be USD or MXN", "cash_currency"
        )
    return currency


def cash_delta(
    transaction: models.InvestmentTransaction,
    *,
    balance_currency: Currency,
    usd_mxn_rate: Decimal,
) -> Decimal:
    """How much the transaction moved cash, in the balance currency.

    A buy spends its cost plus fees; anything else adds its total amount.
    """
    amount = transaction.total_amount
    if transaction.transaction_type == TransactionType.BUY:
        amount += transaction.fees
    converted = convert_amount(
        amount,
        from_currency=transaction.currency,
        to_currency=balance_currency,
        usd_mxn_rate=usd_mxn_rate,
    )
    return (
        -converted if transaction.transaction_type == TransactionType.BUY else converted
    )


def cash_effect(
    transaction: models.InvestmentTransaction,
    user: models.User,
    *,
    fallback_rate: Decimal,
) -> Decimal:
    """Cash balance delta caused by ``transaction`` (0 when cash is unaffected)."""
    if not transaction.affects_cash_balance:
        return Decimal("0")
    return cash_delta(
        transaction,
        balance_currency=cash_balance_currency(user),
        usd_mxn_rate=transaction_rate(transaction) or fallback_rate,
    )


async def apply_cash_delta(
    db: AsyncSession,
    *,
    owner_id: int,
    account_id: int,
    delta: Decimal,
) -> None:
    """Apply a cash balance delta to the account and user (locks Account → User)."""
    account = await crud.account.get_for_update_by_id(
        db, owner_id=owner_id, id=account_id
    )
    user = await crud.user.get_for_update(db, user_id=owner_id)
    if account is None or user is None:
        raise LedgerError(404, "Account or user not found", "account_not_found")

    account_balance = Decimal(str(account.current_balance or 0)) + delta
    user_balance = Decimal(str(user.balance_total or 0)) + delta
    if not account_balance.is_finite() or not user_balance.is_finite():
        raise LedgerError(422, "Cash balance would be invalid", "invalid_balance")

    account.current_balance = float(account_balance)
    user.balance_total = float(user_balance)
    db.add(account)
    db.add(user)
    await db.flush()
