import asyncio
import hashlib
import hmac
import json

import httpx
import pytest
from sqlalchemy import select

from app.api.routes.auth import _make_access_token
from app.core.config import settings
from app.db.database import AsyncSessionLocal
from app.main import app
from app.models.billing import CreditAccount, CreditEntry
from app.models.github_installation import GitHubInstallation
from app.models.review_run import ReviewRun
from app.models.user import User
from app.services import razorpay
from app.services.credits import charge_review, grant
from tests.fakes import FakeLLM
from tests.test_processor import github
from worker.review_processor import ReviewProcessor


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def balance(db, account=1):
    return await db.scalar(
        select(CreditAccount.balance)
        .where(CreditAccount.github_account_id == account)
        .execution_options(populate_existing=True)
    )


async def kinds(db):
    return list(await db.scalars(select(CreditEntry.kind).order_by(CreditEntry.id).offset(2)))


async def empty(db):
    await grant(db, 1, -100)


@pytest.fixture
async def buyer(db):
    """Somebody who has never bought credits."""
    user = User(github_user_id=50, github_login="new")
    db.add(user)
    await db.commit()
    return {"Authorization": f"Bearer {_make_access_token(user)}"}


@pytest.fixture
def shop(monkeypatch):
    """Razorpay, with one order that is unpaid until paid is set."""
    state = {"status": "created", "amount_paid": 0, "orders": []}

    async def create(amount, currency, notes):
        state["orders"].append(amount)
        return {"id": f"order_{len(state['orders'])}"}

    async def fetch(order_id):
        return state

    monkeypatch.setattr(razorpay, "create_order", create)
    monkeypatch.setattr(razorpay, "fetch_order", fetch)
    return state


def sign(secret, message):
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


async def paid_webhook(http, amount=19900, secret="hook-secret", order="order_1"):
    body = json.dumps({
        "event": "order.paid",
        "payload": {
            "order": {"entity": {"id": order, "amount_paid": amount, "status": "paid"}},
            "payment": {"entity": {"id": "pay_1"}},
        },
    }).encode()  # fmt: skip
    return await http.post(
        "/api/v1/billing/webhook", content=body,
        headers={"X-Razorpay-Signature": sign(secret, body)},
    )  # fmt: skip


async def verify(http, headers, order="order_1", secret="key-secret"):
    return await http.post("/api/v1/billing/verify", headers=headers, json={
        "razorpay_order_id": order, "razorpay_payment_id": "pay_1",
        "razorpay_signature": sign(secret, f"{order}|pay_1".encode()),
    })  # fmt: skip


async def test_nothing_works_before_the_first_top_up(db, buyer, shop):
    async with client() as http:
        for path in ("", "/1", "/1/pull-requests", "/1/reviews"):
            reply = await http.get(f"/api/v1/repositories{path}", headers=buyer)
            assert reply.status_code == 402, path
        billing = (await http.get("/api/v1/billing", headers=buyer)).json()
        assert billing["accounts"][0] == {
            "github_account_id": 50, "login": "new", "balance": 0, "activated": False,
        }  # fmt: skip
        reply = await http.post("/api/v1/billing/orders", headers=buyer, json={"credits": 50})
        assert reply.status_code == 201 and reply.json()["amount"] == 19900
        # Ordered is not paid.
        assert (await http.get("/api/v1/repositories", headers=buyer)).status_code == 402
        assert (await paid_webhook(http)).status_code == 200
        assert (await http.get("/api/v1/repositories", headers=buyer)).status_code == 200


async def test_a_payment_counts_once(db, buyer, shop):
    async with client() as http:
        await http.post("/api/v1/billing/orders", headers=buyer, json={"credits": 50})
        assert (await verify(http, buyer)).json() == {"status": "pending"}
        assert await balance(db, 50) == 0
        shop.update(status="paid", amount_paid=19900)
        await asyncio.gather(*(paid_webhook(http) for _ in range(4)), verify(http, buyer))
        assert (await verify(http, buyer)).json() == {"status": "paid"}
        assert await balance(db, 50) == 50
        history = (await http.get("/api/v1/billing/history", headers=buyer)).json()
        assert [(h["kind"], h["amount"]) for h in history] == [("purchase", 50)]


async def test_forged_and_wrong_payments(db, buyer, shop):
    async with client() as http:
        assert (
            await http.post("/api/v1/billing/orders", headers=buyer, json={"credits": 51})
        ).status_code == 422
        other = {"credits": 50, "github_account_id": 1}
        reply = await http.post("/api/v1/billing/orders", headers=buyer, json=other)
        assert reply.status_code == 404
        reply = await http.get("/api/v1/billing/history?github_account_id=1", headers=buyer)
        assert reply.status_code == 404
        await http.post("/api/v1/billing/orders", headers=buyer, json={"credits": 50})
        assert (await verify(http, buyer, secret="guess")).status_code == 400
        assert (await verify(http, buyer, order="order_9")).status_code == 404
        assert (await paid_webhook(http, secret="guess")).status_code == 401
        assert (await paid_webhook(http, amount=100)).status_code == 200
        assert (await paid_webhook(http, order="order_9")).status_code == 200
        assert await balance(db, 50) == 0


async def test_a_review_costs_one_credit(db, job):
    processor = ReviewProcessor(github(), FakeLLM())
    await processor.process(db, job)
    await processor.process(db, job)
    assert await balance(db) == 99 and await kinds(db) == ["review"]


async def test_no_credits_no_review_until_a_top_up(db, job):
    await empty(db)
    hub, llm = github(), FakeLLM()
    processor = ReviewProcessor(hub, llm)
    assert await processor.process(db, job) == "no_credits"
    assert await processor.process(db, job) == "no_credits"
    assert llm.prompts == []
    assert len(hub.reviews) == 1 and "has no credits" in hub.reviews[0]["body"]
    await grant(db, 1, 1)
    assert await processor.process(db, job) == "posted"
    assert await balance(db) == 0


async def test_failed_and_partial_reviews_are_free(db, job):
    hub, llm = github(), FakeLLM(fail=["bugs", "security", "performance"])
    processor = ReviewProcessor(hub, llm)
    with pytest.raises(Exception):
        await processor.process(db, job)
    assert await balance(db) == 100
    llm.fail = {"security"}
    await processor.process(db, job)
    assert await balance(db) == 100
    hub.diffs["b0", "h3"] = None  # Too large for GitHub to show
    hub.head = "h3"
    assert await processor.process(db, job) == "too_large"
    assert await balance(db) == 100


async def test_retry_after_posting_is_charged_once(db, job):
    hub = github()
    hub.fail_after_post = True
    processor = ReviewProcessor(hub, FakeLLM())
    with pytest.raises(TimeoutError):
        await processor.process(db, job)
    assert await processor.process(db, job) == "already_posted"
    assert await balance(db) == 99


async def test_parallel_reviews_cannot_overspend(db, job):
    await ReviewProcessor(github(), FakeLLM()).process(db, job)  # Makes a pull request
    pull = await db.scalar(select(ReviewRun.pull_request_id))
    await grant(db, 1, 3 - await balance(db))
    made = [ReviewRun(pull_request_id=pull, commit_sha=f"c{n}", status="PENDING") for n in range(10)]
    db.add_all(made)
    await db.commit()

    async def charge(run_id):
        async with AsyncSessionLocal() as session:
            return await charge_review(session, 1, await session.get(ReviewRun, run_id))

    assert sum(await asyncio.gather(*(charge(run.id) for run in made))) == 3
    assert await balance(db) == 0


async def test_organisation_admin_buys_for_the_organisation(db, buyer, shop):
    user = await db.scalar(select(User).where(User.github_user_id == 50))
    user.installations.append(
        GitHubInstallation(
            github_installation_id=9, account_id=900, account_login="org",
            account_type="Organization",
        )  # fmt: skip
    )
    await db.commit()
    async with client() as http:
        order = {"credits": 200, "github_account_id": 900}
        await http.post("/api/v1/billing/orders", headers=buyer, json=order)
        await paid_webhook(http, amount=69900)
    assert await balance(db, 900) == 200


async def test_billing_can_be_switched_off(db, job, buyer, monkeypatch):
    await empty(db)
    monkeypatch.setattr(settings, "billing_required", False)
    assert await ReviewProcessor(github(), FakeLLM()).process(db, job) == "posted"
    assert await balance(db) == 0 and await kinds(db) == ["grant"]
    async with client() as http:
        assert (await http.get("/api/v1/repositories", headers=buyer)).status_code == 200
        assert (await http.get("/api/v1/repositories")).status_code == 401
        assert (await http.get("/api/v1/billing", headers=buyer)).json()["accounts"][0]["activated"]
