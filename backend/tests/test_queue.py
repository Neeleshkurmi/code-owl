import asyncio
import hashlib
import hmac
import json
import time

import httpx
import pytest

from app.main import app
from app.services.review_job_service import LeaseLost, ReviewJobService


def event(action="opened", number=5):
    return {
        "action": action,
        "installation": {"id": 7},
        "repository": {
            "id": 99, "name": "shop", "full_name": "acme/shop",
            "html_url": "https://github.com/acme/shop", "owner": {"login": "acme"},
        },
        "pull_request": {
            "id": 1234, "number": number, "title": "t", "html_url": "u",
            "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "f", "sha": "h1"},
        },
    }  # fmt: skip


async def send(body, delivery="d-1", secret="test-secret", name="pull_request"):
    raw = json.dumps(body).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/api/v1/webhooks/github",
            content=raw,
            headers={
                "X-Hub-Signature-256": f"sha256={signature}",
                "X-GitHub-Delivery": delivery,
                "X-GitHub-Event": name,
            },
        )


async def test_webhook_queues_a_delivery_once(redis):
    replies = await asyncio.gather(*(send(event()) for _ in range(10)))
    assert sorted(r.status_code for r in replies) == [200] * 9 + [202]
    assert await redis.xlen(ReviewJobService.STREAM) == 1


async def test_webhook_rejects_and_ignores(redis):
    assert (await send(event(), secret="wrong")).status_code == 401
    assert (await send(event(action="closed"))).json()["queued"] is False
    assert (await send({}, name="ping")).status_code == 200
    assert (await send({})).status_code == 422
    assert await redis.xlen(ReviewJobService.STREAM) == 0


@pytest.fixture
async def queue(redis):
    service = ReviewJobService(redis)
    await service.ensure_group()
    return service


async def test_oldest_first(queue, job):
    for number in range(3):
        await queue.enqueue(job.model_copy(update={"delivery_id": f"d{number}", "number": number}))
    assert [(await queue.claim(10)).job.number for _ in range(3)] == [0, 1, 2]


async def test_dead_workers_job_is_picked_up(queue, redis, job):
    await queue.enqueue(job)
    assert (await queue.claim(10)).attempt == 1
    other = ReviewJobService(redis)
    assert await other.claim(10) is None
    await asyncio.sleep(1.1)
    assert (await other.claim(10)).attempt == 2


async def test_heartbeat_keeps_the_job(queue, redis, job):
    await queue.enqueue(job)
    claimed = await queue.claim(10)
    await queue.lock(claimed)
    other = ReviewJobService(redis)
    for _ in range(4):
        await asyncio.sleep(0.5)
        await queue.renew(claimed)
        assert await other.claim(10) is None


async def test_old_owner_cannot_renew(queue, redis, job):
    await queue.enqueue(job)
    claimed = await queue.claim(10)
    await queue.lock(claimed)
    await asyncio.sleep(1.1)
    other = ReviewJobService(redis)
    taken = await other.claim(10)
    await other.lock(taken)
    with pytest.raises(LeaseLost):
        await queue.renew(claimed)
    await other.renew(taken)
    await queue.unlock(claimed)  # Must not release the new owner's lock.
    await other.renew(taken)


async def test_one_review_at_a_time_per_pull_request(queue, job):
    for name in ("a", "b"):
        await queue.enqueue(job.model_copy(update={"delivery_id": name}))
    first, second = await queue.claim(10), await queue.claim(10)
    await queue.lock(first)
    waiting = asyncio.create_task(queue.lock(second))
    await asyncio.sleep(0.3)
    assert not waiting.done()
    await queue.unlock(first)
    await asyncio.wait_for(waiting, 3)


async def test_dead_letter_allows_redelivery(queue, redis, job):
    await queue.enqueue(job)
    claimed = await queue.claim(10)
    await queue.dead_letter(claimed, "boom")
    assert await redis.xlen(queue.STREAM) == 0
    assert (await redis.xrange(queue.DEAD))[0][1]["error"] == "boom"
    assert await queue.enqueue(job)


async def test_acknowledged_job_is_gone(queue, redis, job):
    await queue.enqueue(job)
    await queue.acknowledge(await queue.claim(10))
    await asyncio.sleep(1.1)
    assert await queue.claim(10) is None
    assert not await queue.enqueue(job)
