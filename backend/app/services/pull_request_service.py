from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pull_request import PullRequest
from app.repositories.pull_request_repository import PullRequestRepository


class PullRequestService:

    def __init__(self, pull_request_repository: PullRequestRepository):
        self.pull_request_repository = pull_request_repository

    async def upsert(
        self,
        db: AsyncSession,
        repository_id: int,
        github_pr: dict,
    ) -> PullRequest:
        """Callers hold the lock on this pull request, so there is no race."""

        values = {
            "title": github_pr["title"][:500],
            "body": github_pr.get("body"),
            "html_url": github_pr["html_url"],
            "base_branch": github_pr["base"]["ref"],
            "head_branch": github_pr["head"]["ref"],
        }

        pull_request = await self.pull_request_repository.get_by_github_pr_id(
            db, github_pr["id"]
        )

        if pull_request is None:
            return await self.pull_request_repository.create(
                db,
                PullRequest(
                    github_pr_id=github_pr["id"],
                    repository_id=repository_id,
                    number=github_pr["number"],
                    **values,
                ),
            )

        for name, value in values.items():
            setattr(pull_request, name, value)
        await db.commit()

        return pull_request
