"""Ask GitHub to resend webhooks that failed. GitHub does not do this itself."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from app.core.config import settings
from app.core.github_app import GitHubAppAuth
from app.core.github_client import GitHubClient
from app.core.logging import configure_logging

logger = logging.getLogger(__name__)


async def redeliver_failed(github: GitHubClient) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=settings.redelivery_lookback_hours)
    failed = await github.failed_deliveries(since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    for delivery in failed:
        await github.redeliver(delivery["id"])
    return len(failed)


async def main() -> None:
    configure_logging()
    github = GitHubClient(GitHubAppAuth())
    while True:
        try:
            count = await redeliver_failed(github)
            if count:
                logger.info("Asked GitHub to resend %s deliveries", count)
        except Exception:
            logger.exception("Could not check for failed deliveries")
        await asyncio.sleep(settings.redelivery_interval_seconds)


if __name__ == "__main__":
    asyncio.run(main())
