from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.models.repository import Repository


class RepositoryRepository:

    async def get_by_github_repo_id(
        self,
        db: AsyncSession,
        github_repo_id: int,
    ) -> Repository | None:
        result = await db.execute(
            select(Repository).where(
                Repository.github_repo_id == github_repo_id
            )
        )

        return result.scalar_one_or_none()

    async def get_by_installation_and_github_repo_id(
        self,
        db: AsyncSession,
        installation_id: int,
        github_repo_id: int,
    ) -> Repository | None:
        result = await db.execute(
            select(Repository).where(
                Repository.installation_id == installation_id,
                Repository.github_repo_id == github_repo_id,
            )
        )

        return result.scalar_one_or_none()

    async def get_or_create(
        self,
        db: AsyncSession,
        installation_id: int,
        github_repo_id: int,
        name: str,
        full_name: str,
        owner: str,
        url: str,
    ) -> Repository:

        existing = await self.get_by_github_repo_id(db, github_repo_id)

        if existing is None:
            repository = Repository(
                github_repo_id=github_repo_id,
                installation_id=installation_id,
                name=name,
                full_name=full_name,
                owner=owner,
                url=url,
            )
            try:
                async with db.begin_nested():
                    db.add(repository)
                    await db.flush()
                await db.commit()
                return repository
            except IntegrityError:
                # Another worker created it first.
                existing = await self.get_by_github_repo_id(db, github_repo_id)
                if existing is None:
                    raise

        # Reinstalling the App gives a new installation, and repositories can be
        # renamed or moved to another owner.
        existing.installation_id = installation_id
        existing.name = name
        existing.full_name = full_name
        existing.owner = owner
        existing.url = url
        await db.commit()

        return existing
