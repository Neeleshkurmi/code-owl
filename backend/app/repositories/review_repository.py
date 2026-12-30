from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.review import Review
from app.models.review_findings import ReviewFinding


class ReviewRepository:

    async def create(
        self,
        db: AsyncSession,
        review: Review,
    ) -> Review:

        db.add(review)

        await db.commit()
        await db.refresh(review)

        return review

    async def get_by_run_id(
        self,
        db: AsyncSession,
        review_run_id: int,
    ) -> Review | None:

        result = await db.execute(
            select(Review)
            .where(Review.review_run_id == review_run_id)
            .options(selectinload(Review.findings))
            .limit(1)
        )

        return result.scalar_one_or_none()

    async def create_finding(
        self,
        db: AsyncSession,
        finding: ReviewFinding,
    ) -> ReviewFinding:

        db.add(finding)

        await db.commit()
        await db.refresh(finding)

        return finding