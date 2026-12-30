from functools import lru_cache

from fastapi import Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.github_app import GitHubAppAuth
from app.core.github_client import GitHubClient
from app.db.database import get_db
from app.models.github_installation import GitHubInstallation
from app.models.user import User
from app.services.github_access import activated_accounts, list_installations


@lru_cache
def get_github() -> GitHubClient:
    return GitHubClient(GitHubAppAuth())


async def paid_installations(user: User, db: AsyncSession) -> list[GitHubInstallation]:
    """The user's installations whose account has added credits. 402 before the
    first top-up, so that nobody uses the app without paying."""
    installations = await list_installations(db, user)
    if not settings.billing_required:
        return installations
    accounts = {user.github_user_id, *(item.account_id for item in installations)}
    paid = await activated_accounts(db, list(accounts))
    if not paid:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED, "Add credits before you use Code Owl."
        )
    return [item for item in installations if item.account_id in paid]
