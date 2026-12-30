from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_github
from app.api.routes.auth import get_current_user
from app.core.config import settings
from app.core.github_client import GitHubClient
from app.db.database import get_db
from app.models.user import User
from app.services.github_access import list_installations, save_installation

router = APIRouter(prefix="/api/v1/installations", tags=["installations"])


@router.get("")
async def get_installations(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    github: GitHubClient = Depends(get_github),
):
    """Where the user installed Code Owl. Open before the first top-up, because
    the page needs it to offer credits for an organisation."""
    found = await list_installations(db, user)
    if not any(item.account_id == user.github_user_id for item in found):
        # They may have installed the App after logging in.
        own = await github.find_installation(user.github_login)
        if own:
            await save_installation(db, own)
            await db.commit()
            found = await list_installations(db, user)
    slug = settings.github_app_slug
    return {
        "installations": [
            {
                "id": item.id,
                "github_account_id": item.account_id,
                "account_login": item.account_login,
                "account_type": item.account_type,
            }
            for item in found
        ],
        "install_url": f"https://github.com/apps/{slug}/installations/new" if slug else None,
    }
