import logging
from collections import Counter

import httpx

from app.core.config import settings
from app.core.github_app import GitHubAppAuth

logger = logging.getLogger(__name__)

DIFF = "application/vnd.github.diff"
JSON = "application/vnd.github+json"
MAX_DELIVERY_ATTEMPTS = 4


class DiffTooLarge(Exception):
    """GitHub refuses to render very large diffs."""


class ArchiveTooLarge(Exception):
    pass


class GitHubClient:
    def __init__(self, github_app_auth: GitHubAppAuth):
        self.base_url = settings.github_api_url
        self.github_app_auth = github_app_auth

    async def _get_headers(self, installation_id: int, accept: str = JSON) -> dict:
        token = await self.github_app_auth.generate_installation_token(installation_id)
        return {
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def _get(
        self,
        installation_id: int,
        path: str,
        accept: str = JSON,
        params: dict | None = None,
    ) -> httpx.Response:
        headers = await self._get_headers(installation_id, accept)
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(
                f"{self.base_url}{path}", headers=headers, params=params
            )
        if accept == DIFF and response.status_code == 406:
            raise DiffTooLarge(path)
        response.raise_for_status()
        return response

    async def _get_all(self, installation_id: int, path: str) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            response = await self._get(
                installation_id, path, params={"per_page": 100, "page": page}
            )
            batch = response.json()
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    async def find_installation(self, account: str, kind: str = "users") -> dict | None:
        """The App's installation on an account, if there is one. `kind` is "users" or "orgs"."""
        headers = {
            "Authorization": f"Bearer {self.github_app_auth.generate_jwt()}",
            "Accept": JSON,
        }
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(
                f"{self.base_url}/{kind}/{account}/installation", headers=headers
            )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def list_installation_repositories(self, installation_id: int) -> list[dict]:
        items: list[dict] = []
        while True:
            response = await self._get(
                installation_id,
                "/installation/repositories",
                params={"per_page": 100, "page": len(items) // 100 + 1},
            )
            batch = response.json()["repositories"]
            items.extend(batch)
            if len(batch) < 100:
                return items

    async def get_pull_request(
        self, installation_id: int, owner: str, repo: str, number: int
    ) -> dict:
        path = f"/repos/{owner}/{repo}/pulls/{number}"
        return (await self._get(installation_id, path)).json()

    async def compare(
        self, installation_id: int, owner: str, repo: str, base: str, head: str
    ) -> dict:
        path = f"/repos/{owner}/{repo}/compare/{base}...{head}"
        return (await self._get(installation_id, path)).json()

    async def compare_diff(
        self, installation_id: int, owner: str, repo: str, base: str, head: str
    ) -> str:
        """Diff between two commits. Unlike the PR diff, it cannot change under us."""
        path = f"/repos/{owner}/{repo}/compare/{base}...{head}"
        return (await self._get(installation_id, path, accept=DIFF)).text

    async def get_pull_request_reviews(
        self, installation_id: int, owner: str, repo: str, number: int
    ) -> list[dict]:
        return await self._get_all(
            installation_id, f"/repos/{owner}/{repo}/pulls/{number}/reviews"
        )

    async def get_pull_request_review_comments(
        self, installation_id: int, owner: str, repo: str, number: int
    ) -> list[dict]:
        return await self._get_all(
            installation_id, f"/repos/{owner}/{repo}/pulls/{number}/comments"
        )

    async def create_pull_request_review(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        number: int,
        commit_sha: str,
        body: str,
        comments: list[dict],
    ) -> dict:
        headers = await self._get_headers(installation_id)
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{self.base_url}/repos/{owner}/{repo}/pulls/{number}/reviews",
                headers=headers,
                json={
                    "commit_id": commit_sha,
                    "body": body,
                    "event": "COMMENT",
                    "comments": comments,
                },
            )
        if response.is_error:
            logger.error(
                "GitHub refused the review: %s %s", response.status_code, response.text
            )
        response.raise_for_status()
        return response.json()

    async def download_archive(
        self, installation_id: int, owner: str, repo: str, sha: str
    ) -> bytes:
        limit = settings.index_max_archive_mb * 1024 * 1024
        headers = await self._get_headers(installation_id)
        data = bytearray()
        # httpx drops the Authorization header when it follows the redirect to
        # another host, so the token stays with the API.
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            async with client.stream(
                "GET",
                f"{self.base_url}/repos/{owner}/{repo}/tarball/{sha}",
                headers=headers,
            ) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ArchiveTooLarge(f"{owner}/{repo}")
        return bytes(data)

    async def failed_deliveries(self, since_iso: str) -> list[dict]:
        """Deliveries that never succeeded, one entry per delivery GUID. Gives up
        on a delivery after MAX_DELIVERY_ATTEMPTS."""
        headers = {
            "Authorization": f"Bearer {self.github_app_auth.generate_jwt()}",
            "Accept": JSON,
        }
        latest: dict[str, dict] = {}
        succeeded: set[str] = set()
        attempts: Counter[str] = Counter()
        url: str | None = f"{self.base_url}/app/hook/deliveries?per_page=100"
        async with httpx.AsyncClient(timeout=30) as client:
            while url:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                page = response.json()
                for delivery in page:
                    if delivery["delivered_at"] < since_iso:
                        continue
                    if 200 <= delivery["status_code"] < 300:
                        succeeded.add(delivery["guid"])
                    attempts[delivery["guid"]] += 1
                    latest.setdefault(delivery["guid"], delivery)
                if not page or page[-1]["delivered_at"] < since_iso:
                    break
                url = response.links.get("next", {}).get("url")
        return [
            delivery
            for guid, delivery in latest.items()
            if guid not in succeeded and attempts[guid] < MAX_DELIVERY_ATTEMPTS
        ]

    async def redeliver(self, delivery_id: int) -> None:
        headers = {
            "Authorization": f"Bearer {self.github_app_auth.generate_jwt()}",
            "Accept": JSON,
        }
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{self.base_url}/app/hook/deliveries/{delivery_id}/attempts",
                headers=headers,
            )
        response.raise_for_status()
