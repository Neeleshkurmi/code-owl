"""Which installations of the Code Owl App a user may see, and their repositories."""

import logging

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.github_client import GitHubClient
from app.models.billing import CreditAccount
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository
from app.models.user import User
from app.repositories.repository_repository import RepositoryRepository

logger = logging.getLogger(__name__)


async def administered_orgs(client: httpx.AsyncClient, api: str, headers: dict) -> list[str] | None:
    """Organisations the user administers, or None if GitHub does not say.
    Members are left out: they may not have access to every repository."""
    names, page = [], 1
    while True:
        reply = await client.get(
            f"{api}/user/memberships/orgs",
            headers=headers,
            params={"state": "active", "per_page": 100, "page": page},
        )
        if not reply.is_success:
            logger.warning("Could not list organisations: %s", reply.status_code)
            return None
        batch = reply.json()
        names += [m["organization"]["login"] for m in batch if m["role"] == "admin"]
        if len(batch) < 100:
            return names
        page += 1


async def save_installation(db: AsyncSession, data: dict) -> GitHubInstallation:
    found = await db.execute(
        select(GitHubInstallation).where(GitHubInstallation.github_installation_id == data["id"])
    )
    installation = found.scalar_one_or_none()
    if installation is None:
        installation = GitHubInstallation(github_installation_id=data["id"])
        db.add(installation)
    account = data["account"]
    installation.account_id = account["id"]
    installation.account_login = account["login"]
    installation.account_type = account["type"]
    installation.is_active = not data.get("suspended_at")
    await db.flush()
    # Reinstalling the App gives the account a new installation.
    await db.execute(
        update(GitHubInstallation)
        .where(
            GitHubInstallation.account_id == account["id"],
            GitHubInstallation.id != installation.id,
        )
        .values(is_active=False)
    )
    return installation


async def link_installations(
    db: AsyncSession, github: GitHubClient, user: User, orgs: list[str] | None
) -> None:
    """Called at login. Replaces the user's links, so that someone who no longer
    administers an organisation loses access to it."""
    own = await github.find_installation(user.github_login)
    if own:
        await save_installation(db, own)
    if orgs is None:
        return
    linked = []
    for name in orgs:
        data = await github.find_installation(name, "orgs")
        if data:
            linked.append(await save_installation(db, data))
    await db.refresh(user, ["installations"])
    user.installations = linked


async def record_installation_event(db: AsyncSession, payload: dict) -> None:
    """GitHub reports when somebody installs, removes or suspends the App."""
    data = payload["installation"]
    if payload["action"] in ("deleted", "suspend"):
        await db.execute(
            update(GitHubInstallation)
            .where(GitHubInstallation.github_installation_id == data["id"])
            .values(is_active=False)
        )
    elif payload["action"] in ("created", "unsuspend"):
        installation = await save_installation(db, data)
        user = await db.scalar(
            select(User).where(User.github_user_id == payload["sender"]["id"])
        )
        # Only someone who manages an organisation can install the App on it.
        if payload["action"] == "created" and user and installation not in user.installations:
            user.installations.append(installation)
    await db.commit()


def installations_of(user: User):
    """SQL condition: active installations on the user's own account, or linked."""
    return GitHubInstallation.is_active.is_(True) & or_(
        GitHubInstallation.account_id == user.github_user_id,
        GitHubInstallation.id.in_([item.id for item in user.installations]),
    )


async def list_installations(db: AsyncSession, user: User) -> list[GitHubInstallation]:
    found = await db.execute(
        select(GitHubInstallation).where(installations_of(user)).order_by(GitHubInstallation.id)
    )
    return list(found.scalars())


async def activated_accounts(db: AsyncSession, account_ids: list[int]) -> set[int]:
    """The accounts among these that have added credits at least once."""
    found = await db.execute(
        select(CreditAccount.github_account_id).where(
            CreditAccount.github_account_id.in_(account_ids),
            CreditAccount.activated_at.is_not(None),
        )
    )
    return set(found.scalars())


async def sync_repositories(
    db: AsyncSession, github: GitHubClient, installation: GitHubInstallation
) -> None:
    """Copy the repositories the App is installed on. When GitHub does not
    answer, the last known list stays."""
    # Read first: a failed statement below would expire the row.
    installation_id, github_id = installation.id, installation.github_installation_id
    try:
        items = await github.list_installation_repositories(github_id)
    except httpx.HTTPError:
        logger.warning("Could not list repositories of installation %s", github_id, exc_info=True)
        return
    repositories = RepositoryRepository()
    for item in items:
        saved = await repositories.get_or_create(
            db, installation_id=installation_id, github_repo_id=item["id"], name=item["name"],
            full_name=item["full_name"], owner=item["owner"]["login"], url=item["html_url"],
        )  # fmt: skip
        saved.is_active = True
    await db.execute(
        update(Repository)
        .where(
            Repository.installation_id == installation_id,
            Repository.github_repo_id.not_in([item["id"] for item in items]),
        )
        .values(is_active=False)
    )
    await db.commit()
