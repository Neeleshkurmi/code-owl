from sqlalchemy.ext.asyncio import AsyncSession

from app.models.review import Review
from app.models.review_findings import ReviewFinding
from app.repositories.review_repository import ReviewRepository
from app.schemas.review import Finding, ReviewResult


class ReviewService:

    def __init__(
        self,
        review_repository: ReviewRepository,
    ):
        self.review_repository = review_repository

    async def save_review(
        self,
        db: AsyncSession,
        pull_request_id: int,
        review_run_id : int,
        review_result: ReviewResult,
    ) -> Review:

        review = Review(
            pull_request_id=pull_request_id,
            review_run_id=review_run_id,
            summary=review_result.summary,
            findings=[
                ReviewFinding(**finding.model_dump())
                for finding in review_result.findings
            ],
        )

        return await self.review_repository.create(
            db,
            review,
        )

    async def load_result(
        self,
        db: AsyncSession,
        review_run_id: int,
    ) -> ReviewResult | None:
        """The result an earlier attempt saved, so a retry does not pay for the
        model again or post something different."""

        review = await self.review_repository.get_by_run_id(db, review_run_id)

        if review is None:
            return None

        return ReviewResult(
            summary=review.summary,
            findings=[
                Finding(
                    **{name: getattr(row, name) for name in Finding.model_fields}
                )
                for row in review.findings
            ],
        )
