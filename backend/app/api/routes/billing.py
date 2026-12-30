import json
import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import get_current_user
from app.core.config import settings
from app.db.database import get_db
from app.models.billing import CreditAccount, CreditEntry, PaymentOrder
from app.models.user import User
from app.services import razorpay
from app.services.credits import lock_account, settle_order
from app.services.github_access import list_installations

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/billing", tags=["billing"])
# Razorpay calls this one. It proves itself with a signature, not a login.
webhook_router = APIRouter(prefix="/api/v1/billing", tags=["billing"])


class NewOrder(BaseModel):
    credits: int
    # GitHub account that gets the credits: the user, or an organisation.
    github_account_id: int | None = None


class Payment(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


async def _accounts(user: User, db: AsyncSession) -> dict[int, str]:
    """GitHub accounts this user may pay for, by ID."""
    installations = await list_installations(db, user)
    return {user.github_user_id: user.github_login} | {
        item.account_id: item.account_login for item in installations
    }


async def _own_account(user: User, db: AsyncSession, github_account_id: int | None) -> int:
    chosen = user.github_user_id if github_account_id is None else github_account_id
    if chosen not in await _accounts(user, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found")
    return chosen


@router.get("")
async def get_billing(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    names = await _accounts(user, db)
    found = await db.execute(
        select(CreditAccount).where(CreditAccount.github_account_id.in_(names))
    )
    saved = {item.github_account_id: item for item in found.scalars()}
    return {
        "accounts": [
            {
                "github_account_id": number,
                "login": name,
                "balance": saved[number].balance if number in saved else 0,
                "activated": not settings.billing_required
                or (number in saved and saved[number].activated_at is not None),
            }
            for number, name in names.items()
        ],
        "billing_required": settings.billing_required,
        "credits_per_review": settings.credits_per_review,
        "currency": settings.billing_currency,
        "packs": [
            {"credits": credits, "amount": amount} for credits, amount in settings.packs.items()
        ],
        "payments_enabled": razorpay.is_configured(),
    }


@router.get("/history")
async def get_history(
    github_account_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    number = await _own_account(user, db, github_account_id)
    found = await db.execute(
        select(CreditEntry)
        .join(CreditAccount, CreditAccount.id == CreditEntry.account_id)
        .where(CreditAccount.github_account_id == number)
        .order_by(CreditEntry.id.desc())
        .limit(max(1, min(limit, 100)))
        .offset(max(0, offset))
    )
    return [
        {
            "id": entry.id,
            "kind": entry.kind,
            "amount": entry.amount,
            "balance_after": entry.balance_after,
            "review_run_id": entry.review_run_id,
            "created_at": entry.created_at,
        }
        for entry in found.scalars()
    ]


@router.post("/orders", status_code=status.HTTP_201_CREATED)
async def create_order(
    order: NewOrder,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Start a payment. The answer holds what Razorpay's checkout needs."""
    if not razorpay.is_configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Payments are not set up yet")
    # The price comes from here, never from the browser.
    amount = settings.packs.get(order.credits)
    if amount is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown credit pack")
    number = await _own_account(user, db, order.github_account_id)
    account = await lock_account(db, number)
    account_id, user_id = account.id, user.id
    await db.commit()  # Not locked while Razorpay answers.
    try:
        created = await razorpay.create_order(
            amount, settings.billing_currency, {"credits": str(order.credits)}
        )
    except httpx.HTTPError:
        logger.exception("Razorpay did not create the order")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Payment provider unavailable") from None
    db.add(
        PaymentOrder(
            provider_order_id=created["id"], account_id=account_id, user_id=user_id,
            credits=order.credits, amount=amount, currency=settings.billing_currency,
        )  # fmt: skip
    )
    await db.commit()
    return {
        "order_id": created["id"],
        "key_id": settings.razorpay_key_id,
        "amount": amount,
        "currency": settings.billing_currency,
        "credits": order.credits,
    }


@router.post("/verify")
async def verify_payment(
    payment: Payment,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Called by the page after checkout. "pending" means that Razorpay has not
    captured the money yet; its webhook adds the credits when it has."""
    order_id = payment.razorpay_order_id
    if not razorpay.verify_payment(
        order_id, payment.razorpay_payment_id, payment.razorpay_signature
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid payment signature")
    mine = await db.scalar(
        select(PaymentOrder.id).where(
            PaymentOrder.provider_order_id == order_id, PaymentOrder.user_id == user.id
        )
    )
    if mine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    try:
        state = await razorpay.fetch_order(order_id)
    except httpx.HTTPError:
        logger.warning("Could not check the order with Razorpay", exc_info=True)
        return {"status": "pending"}
    if state["status"] != "paid":
        return {"status": "pending"}
    order = await settle_order(db, order_id, state["amount_paid"], payment.razorpay_payment_id)
    return {"status": order.status}


@webhook_router.post("/webhook")
async def razorpay_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    body = await request.body()
    if not razorpay.verify_webhook(body, request.headers.get("X-Razorpay-Signature")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook signature")
    event = json.loads(body)
    if event.get("event") == "order.paid":
        order = event["payload"]["order"]["entity"]
        payment = event["payload"]["payment"]["entity"]
        if await settle_order(db, order["id"], order["amount_paid"], payment["id"]) is None:
            logger.warning("Paid order %s is not known here", order["id"])
    return {"received": True}
