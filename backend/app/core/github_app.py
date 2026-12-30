from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import jwt

from app.core.config import settings


class GitHubAppAuth:
    def __init__(self):
        self.app_id = settings.github_app_id
        self.base_url = settings.github_api_url
        formatted_key = settings.github_app_private_key.replace(r"\n", "\n")
        self.private_key = formatted_key.encode()
        self._tokens: dict[int, tuple[str, datetime]] = {}

    def generate_jwt(self) -> str:
        now = datetime.now(timezone.utc)

        payload = {
            "iat": int((now - timedelta(seconds=60)).timestamp()),
            "exp": int((now + timedelta(minutes=9)).timestamp()),
            "iss": str(self.app_id),
        }

        return jwt.encode(
            payload,
            self.private_key,
            algorithm="RS256",
        )

    async def generate_installation_token(
        self,
        installation_id: int,
    ) -> str:
        # Tokens last an hour. Reuse one until five minutes before it expires.
        cached = self._tokens.get(installation_id)
        if cached and cached[1] > datetime.now(timezone.utc) + timedelta(minutes=5):
            return cached[0]

        app_jwt = self.generate_jwt()

        url = (
            f"{self.base_url}/app/installations/"
            f"{installation_id}/access_tokens"
        )

        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                url,
                headers=headers,
            )

        response.raise_for_status()

        data = response.json()

        if data.get("expires_at"):
            self._tokens[installation_id] = (
                data["token"],
                datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")),
            )

        return data["token"]

    async def get_installation(
        self,
        installation_id: int,
    ) -> dict:
        app_jwt = self.generate_jwt()

        url = (
            f"{self.base_url}/app/installations/"
            f"{installation_id}"
        )

        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                url,
                headers=headers,
            )

        response.raise_for_status()

        return response.json()