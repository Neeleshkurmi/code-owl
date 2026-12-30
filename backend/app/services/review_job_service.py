import asyncio
import os
import socket
import time
import uuid
from dataclasses import dataclass

from redis.exceptions import ResponseError

from app.core import metrics
from app.core.config import settings
from app.core.redis import redis_client
from app.schemas.job import ReviewJob

# Recording the delivery and queueing the job is one step: a crash cannot leave
# a delivery marked as seen with no job behind it.
_ENQUEUE = """
if redis.call('SET', KEYS[1], '1', 'NX', 'EX', ARGV[1]) then
  redis.call('XADD', KEYS[2], '*', 'job', ARGV[2])
  return 1
end
return 0
"""

# Renew only what we still own. A plain XCLAIM would take the job back from a
# worker that has already picked it up.
_RENEW = """
local pending = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #pending == 0 or pending[1][2] ~= ARGV[2] then return 0 end
if redis.call('GET', KEYS[2]) ~= ARGV[2] .. ARGV[3] then return 0 end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
redis.call('EXPIRE', KEYS[2], ARGV[4])
return 1
"""

_UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


class LeaseLost(Exception):
    """Another worker owns this job now."""


@dataclass
class ClaimedJob:
    message_id: str
    job: ReviewJob
    attempt: int


class ReviewJobService:
    STREAM = "codeowl:jobs"
    DEAD = "codeowl:jobs:dead"
    GROUP = "reviewers"

    def __init__(self, redis=redis_client):
        self.redis = redis
        self.consumer = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"

    @staticmethod
    def _delivery_key(delivery_id: str) -> str:
        return f"codeowl:delivery:{delivery_id}"

    @staticmethod
    def _lock_key(job: ReviewJob) -> str:
        return f"codeowl:lock:{job.github_repo_id}:{job.number}"

    async def enqueue(self, job: ReviewJob) -> bool:
        """False when this delivery was already accepted."""
        added = await self.redis.eval(
            _ENQUEUE,
            2,
            self._delivery_key(job.delivery_id),
            self.STREAM,
            settings.delivery_id_ttl_seconds,
            job.model_dump_json(),
        )
        return bool(added)

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(self.STREAM, self.GROUP, id="0", mkstream=True)
        except ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    async def claim(self, block_ms: int = 2000) -> ClaimedJob | None:
        """An abandoned job if there is one, otherwise the oldest new job."""
        reply = await self.redis.xautoclaim(
            self.STREAM,
            self.GROUP,
            self.consumer,
            min_idle_time=settings.job_claim_idle_seconds * 1000,
            start_id="0-0",
            count=1,
        )
        if reply[1]:
            message_id, fields = reply[1][0]
            pending = await self.redis.xpending_range(
                self.STREAM, self.GROUP, message_id, message_id, 1
            )
            attempt = pending[0]["times_delivered"] if pending else 1
            return self._claimed(message_id, fields, attempt)

        streams = await self.redis.xreadgroup(
            self.GROUP, self.consumer, {self.STREAM: ">"}, count=1, block=block_ms
        )
        if not streams:
            return None
        entries = streams.values() if isinstance(streams, dict) else [s[1] for s in streams]
        entries = next(iter(entries))
        # RESP3 wraps the entries of each stream in one more list.
        message_id, fields = entries[0] if len(entries[0]) == 2 else entries[0][0]
        return self._claimed(message_id, fields, 1)

    @staticmethod
    def _claimed(message_id: str, fields: dict, attempt: int) -> ClaimedJob:
        return ClaimedJob(
            message_id, ReviewJob.model_validate_json(fields["job"]), attempt
        )

    async def lock(self, claimed: ClaimedJob) -> None:
        """One review at a time per pull request."""
        while not await self.redis.set(
            self._lock_key(claimed.job),
            self.consumer + claimed.message_id,
            nx=True,
            ex=settings.job_claim_idle_seconds,
        ):
            # Keep the job ours while we wait.
            await self.redis.xclaim(
                self.STREAM, self.GROUP, self.consumer, 0, [claimed.message_id], justid=True
            )
            await asyncio.sleep(1)

    async def unlock(self, claimed: ClaimedJob) -> None:
        await self.redis.eval(
            _UNLOCK, 1, self._lock_key(claimed.job), self.consumer + claimed.message_id
        )

    async def renew(self, claimed: ClaimedJob) -> None:
        owned = await self.redis.eval(
            _RENEW,
            2,
            self.STREAM,
            self._lock_key(claimed.job),
            self.GROUP,
            self.consumer,
            claimed.message_id,
            settings.job_claim_idle_seconds,
        )
        if not owned:
            raise LeaseLost(claimed.message_id)

    async def acknowledge(self, claimed: ClaimedJob) -> None:
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.xack(self.STREAM, self.GROUP, claimed.message_id)
            pipe.xdel(self.STREAM, claimed.message_id)
            await pipe.execute()

    async def dead_letter(self, claimed: ClaimedJob, error: str) -> None:
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.xadd(
                self.DEAD,
                {"job": claimed.job.model_dump_json(), "error": error[:2000]},
                maxlen=1000,
            )
            pipe.xack(self.STREAM, self.GROUP, claimed.message_id)
            pipe.xdel(self.STREAM, claimed.message_id)
            # Lets someone redeliver it from GitHub once the cause is fixed.
            pipe.delete(self._delivery_key(claimed.job.delivery_id))
            await pipe.execute()

    async def record_depth(self) -> None:
        metrics.queue_depth.set(await self.redis.xlen(self.STREAM))
        metrics.dead_letter_depth.set(await self.redis.xlen(self.DEAD))
        oldest = await self.redis.xrange(self.STREAM, count=1)
        age = time.time() - int(oldest[0][0].split("-")[0]) / 1000 if oldest else 0
        metrics.queue_oldest_seconds.set(max(age, 0))
