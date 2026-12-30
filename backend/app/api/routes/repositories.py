from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.dependencies import get_github, paid_installations
from app.api.routes.auth import get_current_user
from app.core.github_client import GitHubClient
from app.db.database import get_db
from app.models.pull_request import PullRequest
from app.models.repository import Repository
from app.models.review import Review
from app.models.review_findings import ReviewFinding
from app.models.review_run import ReviewRun
from app.models.user import User
from app.schemas.repository import (
    PullRequestResponse,
    RepositoryResponse,
    ReviewResponse,
)
from app.services.github_access import sync_repositories

router = APIRouter(prefix="/api/v1/repositories", tags=["repositories"])


async def visible_repository(
    repository_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Repository:
    installations = await paid_installations(user, db)
    repository = await db.scalar(
        select(Repository).where(
            Repository.id == repository_id,
            Repository.is_active.is_(True),
            Repository.installation_id.in_([item.id for item in installations]),
        )
    )
    if repository is None:
        raise HTTPException(404, "Repository not found")
    return repository


@router.get("", response_model=list[RepositoryResponse])
async def get_repositories(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    github: GitHubClient = Depends(get_github),
):
    """The repositories Code Owl is installed on, fresh from GitHub."""
    installations = await paid_installations(user, db)
    ids = [item.id for item in installations]
    for installation in installations:
        await sync_repositories(db, github, installation)
    found = await db.execute(
        select(Repository)
        .where(Repository.installation_id.in_(ids), Repository.is_active.is_(True))
        .order_by(Repository.full_name)
    )
    return list(found.scalars())


@router.get("/{repository_id}", response_model=RepositoryResponse)
async def get_repository(repository: Repository = Depends(visible_repository)):
    return repository


@router.get("/{repository_id}/pull-requests", response_model=list[PullRequestResponse])
async def get_pull_requests(
    repository: Repository = Depends(visible_repository),
    db: AsyncSession = Depends(get_db),
    limit: int = 50,
    offset: int = 0,
):
    """Pull requests Code Owl has seen, newest first, with the state of the last
    review and the number of findings so far."""
    status = (
        select(ReviewRun.status)
        .where(ReviewRun.pull_request_id == PullRequest.id)
        .order_by(ReviewRun.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    findings = (
        select(func.count(ReviewFinding.id))
        .join(Review, Review.id == ReviewFinding.review_id)
        .where(Review.pull_request_id == PullRequest.id)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(PullRequest, status, findings)
        .where(PullRequest.repository_id == repository.id)
        .order_by(PullRequest.number.desc())
        .limit(max(1, min(limit, 100)))
        .offset(max(0, offset))
    )
    return [
        {
            "id": pull.id, "number": pull.number, "title": pull.title, "url": pull.html_url,
            "base_branch": pull.base_branch, "head_branch": pull.head_branch,
            "last_review_status": last, "findings": count,
        }
        for pull, last, count in rows
    ]  # fmt: skip


@router.get("/{repository_id}/reviews", response_model=list[ReviewResponse])
async def get_reviews(
    repository: Repository = Depends(visible_repository),
    db: AsyncSession = Depends(get_db),
    pull_request: int | None = None,
    limit: int = 20,
    offset: int = 0,
):
    """Reviews with their findings, newest first. `pull_request` is the number
    that GitHub shows."""
    query = (
        select(Review)
        .join(Review.pull_request)
        .where(PullRequest.repository_id == repository.id)
        .options(
            selectinload(Review.findings),
            selectinload(Review.review_run),
            selectinload(Review.pull_request),
        )
        .order_by(Review.id.desc())
        .limit(max(1, min(limit, 100)))
        .offset(max(0, offset))
    )
    if pull_request is not None:
        query = query.where(PullRequest.number == pull_request)
    return [
        {
            "id": review.id,
            "pull_request": review.pull_request.number,
            "commit_sha": review.review_run.commit_sha,
            "status": review.review_run.status,
            "mode": review.review_run.mode,
            "summary": review.summary,
            "created_at": review.created_at,
            "findings": review.findings,
        }
        for review in (await db.execute(query)).scalars()
    ]
