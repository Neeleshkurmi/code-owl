import asyncio
import contextlib
import logging
import signal
import time

from redis.exceptions import RedisError

from app.core import metrics
from app.core.config import settings
from app.core.logging import configure_logging, delivery_id_var, run_id_var
from app.db.database import AsyncSessionLocal
from app.services.review_job_service import ClaimedJob, LeaseLost, ReviewJobService
from worker.review_processor import ReviewProcessor

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, queue: ReviewJobService, processor: ReviewProcessor):
        self.queue = queue
        self.processor = processor
        self.stopping = asyncio.Event()

    async def _keep_lease(self, claimed: ClaimedJob, work: asyncio.Task) -> None:
        """Renew the job while it runs, and stop the work if someone else has it."""
        while True:
            await asyncio.sleep(settings.job_heartbeat_seconds)
            try:
                await self.queue.renew(claimed)
            except LeaseLost:
                work.cancel()
                return
            except RedisError:
                logger.warning("Could not renew the job, trying again", exc_info=True)

    async def handle(self, claimed: ClaimedJob) -> None:
        delivery_id_var.set(claimed.job.delivery_id)
        run_id_var.set(None)

        # The worker died while holding this job, more than once.
        if claimed.attempt > settings.job_max_attempts:
            await self.queue.dead_letter(claimed, "Worker stopped on every attempt")
            metrics.job_failures.labels("true").inc()
            return

        if claimed.attempt == 1:
            metrics.queue_wait_seconds.observe(time.time() - claimed.job.received_at)

        await self.queue.lock(claimed)
        try:
            async with AsyncSessionLocal() as db:
                work = asyncio.create_task(
                    self.processor.process(
                        db, claimed.job, lambda: self.queue.renew(claimed)
                    )
                )
                heartbeat = asyncio.create_task(self._keep_lease(claimed, work))
                try:
                    await work
                finally:
                    heartbeat.cancel()
            await self.queue.acknowledge(claimed)
        except LeaseLost:
            logger.warning("Another worker took over this job")
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            logger.warning("Another worker took over this job")
        except Exception as error:
            final = claimed.attempt >= settings.job_max_attempts
            metrics.job_failures.labels(str(final).lower()).inc()
            logger.exception("Attempt %s failed", claimed.attempt)
            if final:
                await self.queue.dead_letter(claimed, f"{type(error).__name__}: {error}")
            # Otherwise it stays pending and is claimed again once it goes idle.
        finally:
            await self.queue.unlock(claimed)

    async def _slot(self) -> None:
        while not self.stopping.is_set():
            try:
                claimed = await self.queue.claim()
                if claimed is not None:
                    await self.handle(claimed)
            except RedisError:
                logger.exception("Redis error")
                await asyncio.sleep(2)
            except Exception:
                logger.exception("Unexpected worker error")
                await asyncio.sleep(2)

    async def _record_depth(self) -> None:
        while True:
            with contextlib.suppress(RedisError):
                await self.queue.record_depth()
            await asyncio.sleep(5)

    async def run(self) -> None:
        await self.queue.ensure_group()
        depth = asyncio.create_task(self._record_depth())
        logger.info("Worker started with %s slots", settings.worker_concurrency)
        await asyncio.gather(*(self._slot() for _ in range(settings.worker_concurrency)))
        depth.cancel()
        logger.info("Worker stopped")


async def main() -> None:
    configure_logging()
    if settings.metrics_enabled:
        metrics.start_metrics_server(settings.worker_metrics_port)
    worker = Worker(ReviewJobService(), ReviewProcessor())
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        # Finish running reviews, take no new ones. Windows has no such handler.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(name, worker.stopping.set)
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
