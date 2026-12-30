from vercel.queue import subscribe

from app.core.logging import configure_logging, delivery_id_var
from app.db.database import AsyncSessionLocal
from app.schemas.job import ReviewJob
from worker.review_processor import ReviewProcessor

configure_logging()
processor = ReviewProcessor()


@subscribe(
    topic="code-owl-review-jobs",
    consumer_group="code-owl-review-worker",
    retry_after=60,
    max_attempts=3,
)
async def process_review_job(message: ReviewJob) -> None:

    delivery_id_var.set(message.delivery_id)

    async with AsyncSessionLocal() as db:

        await processor.process(db, message)
