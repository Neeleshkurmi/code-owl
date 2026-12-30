"""Add credits to a GitHub account without a payment.

    python -m app.grant_credits <github login> 50     a minus takes credits back
"""

import argparse
import asyncio

import httpx

from app.core.config import settings
from app.db.database import AsyncSessionLocal
from app.services.credits import grant


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("login")
    parser.add_argument("credits", type=int)
    args = parser.parse_args()
    async with httpx.AsyncClient(timeout=20) as client:
        reply = await client.get(f"{settings.github_api_url}/users/{args.login}")
        reply.raise_for_status()
    async with AsyncSessionLocal() as db:
        balance = await grant(db, reply.json()["id"], args.credits)
    print(f"{args.login} now has {balance} credits")


if __name__ == "__main__":
    asyncio.run(main())
