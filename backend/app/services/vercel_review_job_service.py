from vercel.queue import send

from app.schemas.job import ReviewJob


class VercelReviewJobService:

    QUEUE_NAME = "code-owl-review-jobs"

    async def enqueue(self, job: ReviewJob) -> bool:
        # The queue drops a repeated key itself, so there is no "already seen"
        # answer to pass on.
        await send(
            self.QUEUE_NAME,
            job.model_dump(),
            idempotency_key=job.delivery_id,
        )
        return True
