import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_github
from app.core.config import settings
from app.core.github_client import GitHubClient
from app.db.database import get_db
from app.models.oauth_login_code import OAuthLoginCode
from app.models.user import User
from app.services.github_access import administered_orgs, link_installations

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])

bearer_scheme = HTTPBearer(auto_error=False)

JWT_ALGORITHM = "HS256"
JWT_ISSUER = "code-owl"
JWT_AUDIENCE = "code-owl-dashboard"
ACCESS_TOKEN_MINUTES = 30
LOGIN_CODE_SECONDS = 120


class ExchangeCodeRequest(BaseModel):
    code: str


def _frontend_url() -> str:
    if settings.debug:
        return settings.frontend_dev_url.rstrip("/")
    return settings.frontend_prod_url.rstrip("/")


def _make_access_token(user: User) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "iat": now,
        "exp": now + timedelta(minutes=ACCESS_TOKEN_MINUTES),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "type": "access",
    }
    return jwt.encode(
        payload,
        settings.jwt_secret_key,
        algorithm=JWT_ALGORITHM,
    )


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


@router.get("/github/login")
async def github_login():
    state = secrets.token_urlsafe(32)

    params = {
        "client_id": settings.github_oauth_app_client_id,
        "redirect_uri": settings.github_oauth_redirect_uri,
        "scope": "read:user user:email read:org",
        "state": state,
    }

    response = RedirectResponse(
        url=f"https://github.com/login/oauth/authorize?{urlencode(params)}",
        status_code=status.HTTP_302_FOUND,
    )
    response.set_cookie(
        key="github_oauth_state",
        value=state,
        max_age=600,
        httponly=True,
        secure=not settings.debug,
        samesite="lax",
        path="/api/v1/auth/github",
    )
    return response


async def send_browsers_to_dashboard(request: Request, error: HTTPException):
    """A person who opens the API in a browser, or whose GitHub login fails,
    gets the dashboard instead of JSON. Programs still get the error."""
    wants_page = request.method == "GET" and "text/html" in request.headers.get("accept", "")
    if wants_page and request.url.path == "/api/v1/auth/github/callback":
        # The dashboard's page for a failed login, with a button to try again.
        logger.warning("GitHub login failed: %s", error.detail)
        return RedirectResponse(f"{_frontend_url()}/auth/callback", status.HTTP_302_FOUND)
    if wants_page and error.status_code == status.HTTP_401_UNAUTHORIZED:
        return RedirectResponse(f"{_frontend_url()}/login", status.HTTP_302_FOUND)
    return await http_exception_handler(request, error)


@router.get("/github/callback")
async def github_callback(
    request: Request,
    response: Response,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    github: GitHubClient = Depends(get_github),
):
    frontend_url = _frontend_url()

    if error:
        return RedirectResponse(
            f"{frontend_url}/auth/callback?error=github_authorization_denied",
            status_code=status.HTTP_302_FOUND,
        )

    expected_state = request.cookies.get("github_oauth_state")
    if not state or not expected_state or not secrets.compare_digest(
        state, expected_state
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OAuth state. Restart GitHub login.",
        )

    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing authorization code.",
        )

    if not settings.github_oauth_app_client_id or not settings.github_oauth_app_client_secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GitHub OAuth is not configured.",
        )
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            # 1. Exchange OAuth code for access token
            token_response = await client.post(
                "https://github.com/login/oauth/access_token",
                headers={"Accept": "application/json"},
                json={
                    "client_id": settings.github_oauth_app_client_id,
                    "client_secret": settings.github_oauth_app_client_secret,
                    "code": code,
                    "redirect_uri": settings.github_oauth_redirect_uri,
                },
            )
            token_response.raise_for_status()
            token_data = token_response.json()

            github_access_token = token_data.get("access_token")
            if not github_access_token:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="GitHub did not return an access token.",
                )

            github_headers = {
                "Authorization": f"Bearer {github_access_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }

            # 2. Fetch GitHub profile
            profile_response = await client.get(
                "https://api.github.com/user",
                headers=github_headers,
            )
            profile_response.raise_for_status()
            profile = profile_response.json()

            # 3. Fetch email if not included in profile
            email = profile.get("email")
            if not email:
                emails_response = await client.get(
                    "https://api.github.com/user/emails",
                    headers=github_headers,
                )
                if emails_response.is_success:
                    emails = emails_response.json()
                    email = next(
                        (
                            item["email"]
                            for item in emails
                            if item.get("primary") and item.get("verified")
                        ),
                        None,
                    )

            # 4. Organisations the user administers
            orgs = await administered_orgs(
                client, "https://api.github.com", github_headers
            )

    except HTTPException:
        raise
    except httpx.HTTPError:
        logger.exception("GitHub OAuth callback failed")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to complete GitHub authorization.",
        ) from None

    github_user_id = profile.get("id")
    github_login = profile.get("login")

    if not isinstance(github_user_id, int) or not github_login:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="GitHub returned an invalid user profile.",
        )

    result = await db.execute(
        select(User).where(User.github_user_id == github_user_id)
    )
    user = result.scalar_one_or_none()

    if user is None:
        user = User(
            github_user_id=github_user_id,
            github_login=github_login,
            name=profile.get("name"),
            email=email,
            avatar_url=profile.get("avatar_url"),
        )
        db.add(user)
        await db.flush()
    else:
        user.github_login = github_login
        user.name = profile.get("name")
        user.email = email
        user.avatar_url = profile.get("avatar_url")

    # Link the installations of Code Owl on their account and organisations.
    # GET /user/installations would be shorter, but GitHub refuses it for tokens
    # of an OAuth App, so the lookup uses the GitHub App's own key.
    await db.commit()
    try:
        await link_installations(db, github, user, orgs)
        await db.commit()
    except httpx.HTTPError:
        # Login still works, with the links of last time.
        logger.exception("Could not link the installations")
        await db.rollback()
        await db.refresh(user)

    raw_login_code = secrets.token_urlsafe(32)
    login_code = OAuthLoginCode(
        code_hash=_hash_code(raw_login_code),
        user_id=user.id,
        expires_at=datetime.utcnow() + timedelta(seconds=LOGIN_CODE_SECONDS),
    )
    db.add(login_code)
    await db.commit()

    redirect = RedirectResponse(
        url=f"{frontend_url}/auth/callback?{urlencode({'code': raw_login_code})}",
        status_code=status.HTTP_302_FOUND,
    )
    redirect.delete_cookie(
        key="github_oauth_state",
        path="/api/v1/auth/github",
    )
    return redirect


@router.post("/token")
async def exchange_login_code(
    payload: ExchangeCodeRequest,
    db: AsyncSession = Depends(get_db),
):
    code_hash = _hash_code(payload.code)

    result = await db.execute(
        select(OAuthLoginCode)
        .where(
            OAuthLoginCode.code_hash == code_hash,
            OAuthLoginCode.used_at.is_(None),
            OAuthLoginCode.expires_at > datetime.utcnow(),
        )
        .with_for_update()
    )
    login_code = result.scalar_one_or_none()

    if login_code is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or already used login code.",
        )

    result = await db.execute(
        select(User).where(User.id == login_code.user_id)
    )
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists.",
        )

    login_code.used_at = datetime.utcnow()
    await db.commit()

    return {
        "access_token": _make_access_token(user),
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_MINUTES * 60,
    }


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.jwt_secret_key,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            audience=JWT_AUDIENCE,
        )
        if payload.get("type") != "access":
            raise jwt.InvalidTokenError("Wrong token type")
        user_id = int(payload["sub"])
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists.",
        )

    return user


@router.get("/me")
async def get_me(
    current_user: User = Depends(get_current_user),
):
    return {
        "id": current_user.id,
        "github_user_id": current_user.github_user_id,
        "github_login": current_user.github_login,
        "name": current_user.name,
        "email": current_user.email,
        "avatar_url": current_user.avatar_url,
    }
