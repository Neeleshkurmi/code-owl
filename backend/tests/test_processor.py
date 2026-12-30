import asyncio

import pytest
from sqlalchemy import select

from app.models.review_run import ReviewRun
from app.services.review_job_service import LeaseLost, ReviewJobService
from tests.fakes import FakeGitHub, FakeLLM
from tests.test_diff import git_diff
from worker.review_processor import ReviewProcessor
from worker.review_worker import Worker

BASE = [f"l{i}" for i in range(100)]
FIRST = BASE[:10] + ["x = 1  # BUG alpha"] + BASE[10:]
SECOND = FIRST[:80] + ["y = 2  # BUG beta"] + FIRST[80:]


def github(**kw):
    return FakeGitHub(
        {
            ("b0", "h1"): git_diff(BASE, FIRST),
            ("b0", "h2"): git_diff(BASE, SECOND),
            ("h1", "h2"): git_diff(FIRST, SECOND),
        },
        **kw,
    )


async def runs(db):
    return list((await db.execute(select(ReviewRun).order_by(ReviewRun.id))).scalars())


async def test_reviews_then_only_the_new_part(db, job):
    hub, llm = github(), FakeLLM()
    processor = ReviewProcessor(hub, llm)
    assert await processor.process(db, job) == "posted"
    assert hub.reviews[0]["comments"][0]["line"] == 11

    assert await processor.process(db, job) == "already_reviewed"
    assert len(llm.prompts) == 3

    hub.head = "h2"
    assert await processor.process(db, job) == "posted"
    second = hub.reviews[1]["comments"]
    assert [c["line"] for c in second] == [81]
    assert "alpha" not in llm.prompts[-1][1]
    first_run, second_run = await runs(db)
    assert (first_run.mode, second_run.mode) == ("full", "incremental")
    assert second_run.prompt_tokens == 300 and second_run.status == "COMPLETED"


async def test_force_push_reviews_everything_without_repeating_comments(db, job):
    hub = github()
    processor = ReviewProcessor(hub, FakeLLM())
    await processor.process(db, job)
    hub.head, hub.status = "h2", "diverged"
    await processor.process(db, job)
    assert (await runs(db))[1].mode == "full"
    assert [c["line"] for c in hub.reviews[1]["comments"]] == [81]


async def test_retry_after_github_timeout_does_not_post_twice(db, job):
    hub, llm = github(), FakeLLM()
    hub.fail_after_post = True
    processor = ReviewProcessor(hub, llm)
    with pytest.raises(TimeoutError):
        await processor.process(db, job)
    assert (await runs(db))[0].status == "FAILED"
    calls = len(llm.prompts)
    assert await processor.process(db, job) == "already_posted"
    assert len(hub.reviews) == 1 and len(llm.prompts) == calls
    await db.refresh((await runs(db))[0])
    assert (await runs(db))[0].status == "COMPLETED"


async def test_lost_lease_stops_the_post(db, job):
    async def lost():
        raise LeaseLost()

    hub = github()
    with pytest.raises(LeaseLost):
        await ReviewProcessor(hub, FakeLLM()).process(db, job, lost)
    assert hub.reviews == []


async def test_one_agent_down_is_reported(db, job):
    hub = github()
    await ReviewProcessor(hub, FakeLLM(fail=["security"])).process(db, job)
    assert "security check failed" in hub.reviews[0]["body"]


async def test_failed_check_catches_up_on_the_next_push(db, job):
    hub, llm = github(), FakeLLM(fail=["security"])
    processor = ReviewProcessor(hub, llm)
    await processor.process(db, job)
    assert (await runs(db))[0].status == "PARTIAL"
    assert await processor.process(db, job) == "already_reviewed"
    hub.head, llm.fail = "h2", set()
    await processor.process(db, job)
    second = (await runs(db))[1]
    assert (second.mode, second.status) == ("full", "COMPLETED")
    assert "alpha" in llm.prompts[-1][1]


async def test_model_down_fails_the_run(db, job):
    hub = github()
    llm = FakeLLM(fail=["bugs", "security", "performance"])
    with pytest.raises(Exception):
        await ReviewProcessor(hub, llm).process(db, job)
    assert (await runs(db))[0].status == "FAILED" and hub.reviews == []
    llm.fail = set()
    assert await ReviewProcessor(hub, llm).process(db, job) == "posted"


async def test_closed_and_too_large(db, job):
    hub = github()
    hub.state = "closed"
    assert await ReviewProcessor(hub, FakeLLM()).process(db, job) == "closed"
    hub.state, hub.diffs["b0", "h1"] = "open", None
    assert await ReviewProcessor(hub, FakeLLM()).process(db, job) == "too_large"


async def test_reinstalled_app(db, job):
    hub = github()
    processor = ReviewProcessor(hub, FakeLLM())
    await processor.process(db, job)
    hub.head = "h2"
    assert await processor.process(db, job.model_copy(update={"installation_id": 8})) == "posted"


async def test_worker_retries_then_dead_letters(db, redis, job):
    queue = ReviewJobService(redis)
    worker = Worker(queue, ReviewProcessor(github(), FakeLLM(fail=["bugs", "security", "performance"])))
    await queue.enqueue(job)
    running = asyncio.create_task(worker.run())
    for _ in range(100):
        await asyncio.sleep(0.1)
        if await redis.xlen(queue.DEAD):
            break
    worker.stopping.set()
    await running
    assert await redis.xlen(queue.DEAD) == 1 and await redis.xlen(queue.STREAM) == 0
