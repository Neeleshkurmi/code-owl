"""Prepaid credits. Every change locks the account row, so parallel reviews
cannot spend the same credit and a payment cannot be counted twice."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import CreditAccount, CreditEntry, PaymentOrder
from app.models.review_run import ReviewRun


async def lock_account(db: AsyncSession, github_account_id: int) -> CreditAccount:
    """The account, created if it is new, locked until the next commit."""
    await db.execute(
        insert(CreditAccount)
        .values(github_account_id=github_account_id, balance=0)
        .on_conflict_do_nothing()
    )
    found = await db.execute(
        select(CreditAccount)
        .where(CreditAccount.github_account_id == github_account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return found.scalar_one()


def _change(db: AsyncSession, account: CreditAccount, amount: int, kind: str, **refers) -> None:
    account.balance += amount
    db.add(
        CreditEntry(
            account_id=account.id, amount=amount, balance_after=account.balance,
            kind=kind, **refers,
        )  # fmt: skip
    )


async def grant(db: AsyncSession, github_account_id: int, credits: int) -> int:
    """Add credits without a payment, or take some back with a minus."""
    account = await lock_account(db, github_account_id)
    if account.balance + credits < 0:
        raise ValueError(f"The account has only {account.balance} credits")
    _change(db, account, credits, "grant")
    if credits > 0:
        account.activated_at = account.activated_at or datetime.utcnow()
    await db.commit()
    return account.balance


async def charge_review(db: AsyncSession, github_account_id: int, run: ReviewRun) -> bool:
    """Take the price of one review before the work starts. False when the
    account cannot pay. A run that is already paid is not charged again."""
    if not settings.billing_required:
        return True
    account = await lock_account(db, github_account_id)
    await db.refresh(run)
    price = settings.credits_per_review
    paid = run.credits_charged > 0
    if not paid and account.activated_at is not None and account.balance >= price:
        _change(db, account, -price, "review", review_run_id=run.id)
        run.credits_charged = price
        paid = True
    await db.commit()
    return paid


async def refund_review(db: AsyncSession, github_account_id: int, run: ReviewRun) -> None:
    account = await lock_account(db, github_account_id)
    await db.refresh(run)
    if run.credits_charged:
        _change(db, account, run.credits_charged, "refund", review_run_id=run.id)
        run.credits_charged = 0
    await db.commit()


async def settle_order(
    db: AsyncSession, provider_order_id: str, amount_paid: int, payment_id: str | None
) -> PaymentOrder | None:
    """Add the credits of a paid order, once. The browser and the payment
    provider both report a payment, in any order and possibly several times."""
    order = (
        await db.execute(
            select(PaymentOrder)
            .where(PaymentOrder.provider_order_id == provider_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None or order.status == "paid" or amount_paid < order.amount:
        await db.commit()
        return order

    owner = await db.get(CreditAccount, order.account_id)
    account = await lock_account(db, owner.github_account_id)
    _change(db, account, order.credits, "purchase", payment_order_id=order.id)
    account.activated_at = account.activated_at or datetime.utcnow()
    order.status, order.paid_at = "paid", datetime.utcnow()
    order.provider_payment_id = payment_id
    await db.commit()
    return order
