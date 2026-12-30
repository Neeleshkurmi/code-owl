"""The few Razorpay calls that selling credits needs."""

import hashlib
import hmac

import httpx

from app.core.config import settings

API = "https://api.razorpay.com/v1"


def is_configured() -> bool:
    return bool(
        settings.razorpay_key_id
        and settings.razorpay_key_secret
        and settings.razorpay_webhook_secret
    )


def _matches(secret: str, message: bytes, signature: str | None) -> bool:
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(expected.encode(), (signature or "").encode())


def verify_payment(order_id: str, payment_id: str, signature: str) -> bool:
    return _matches(settings.razorpay_key_secret, f"{order_id}|{payment_id}".encode(), signature)


def verify_webhook(body: bytes, signature: str | None) -> bool:
    return _matches(settings.razorpay_webhook_secret, body, signature)


async def _call(method: str, path: str, **options) -> dict:
    auth = (settings.razorpay_key_id, settings.razorpay_key_secret)
    async with httpx.AsyncClient(timeout=20, auth=auth) as client:
        response = await client.request(method, f"{API}{path}", **options)
    response.raise_for_status()
    return response.json()


async def create_order(amount: int, currency: str, notes: dict) -> dict:
    return await _call(
        "POST", "/orders", json={"amount": amount, "currency": currency, "notes": notes}
    )


async def fetch_order(order_id: str) -> dict:
    return await _call("GET", f"/orders/{order_id}")
