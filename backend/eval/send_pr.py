"""Send a pull request to a running service the way GitHub does.

    python -m eval.send_pr owner/repo 12 --url http://localhost:8000

Reads the pull request with the GitHub App's own key, signs the webhook and
posts it. For testing on a computer that GitHub cannot reach.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import uuid

import httpx

from app.core.config import settings
from app.core.github_app import GitHubAppAuth


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("number", type=int)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--action", default="opened")
    args = parser.parse_args()

    auth = GitHubAppAuth()
    api = f"{settings.github_api_url}/repos/{args.repo}"
    async with httpx.AsyncClient(timeout=30) as client:

        async def get(url: str, token: str) -> dict:
            reply = await client.get(url, headers={"Authorization": f"Bearer {token}"})
            reply.raise_for_status()
            return reply.json()

        installation = await get(f"{api}/installation", auth.generate_jwt())
        token = await auth.generate_installation_token(installation["id"])
        pull = await get(f"{api}/pulls/{args.number}", token)
        body = json.dumps(
            {
                "action": args.action,
                "number": args.number,
                "pull_request": pull,
                "repository": pull["base"]["repo"],
                "installation": {"id": installation["id"]},
            }
        ).encode()
        secret = settings.github_webhook_secret.encode()
        reply = await client.post(
            f"{args.url}/api/v1/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": str(uuid.uuid4()),
                "X-Hub-Signature-256": "sha256="
                + hmac.new(secret, body, hashlib.sha256).hexdigest(),
            },
        )
        print(reply.status_code, reply.text, "head", pull["head"]["sha"])


if __name__ == "__main__":
    asyncio.run(main())
