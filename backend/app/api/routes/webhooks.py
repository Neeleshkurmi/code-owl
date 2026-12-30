import json
import logging
import time

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.core import metrics
from app.core.github import verify_github_signature
from app.core.logging import configure_logging, delivery_id_var
from app.db.database import AsyncSessionLocal
from app.schemas.github import GitHubPullRequestEvent
from app.schemas.job import ReviewJob
from app.services.github_access import record_installation_event
from app.services.review_queue import get_review_job_service

configure_logging()
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/webhooks",
    tags=["webhooks"],
)

review_job_service = get_review_job_service()

SUPPORTED_ACTIONS = {"opened", "reopened", "synchronize"}


@router.post("/github")
async def github_webhook(request: Request, response: Response):
    """Check, record and queue. Anything that waits on GitHub, Postgres or the
    model belongs in the worker."""
    started = time.perf_counter()
    outcome = "error"
    try:
        outcome, body = await _accept(request)
        if outcome == "queued":
            response.status_code = status.HTTP_202_ACCEPTED
        return body
    except HTTPException as error:
        outcome = "rejected" if error.status_code < 500 else "error"
        raise
    finally:
        metrics.webhook_seconds.labels(outcome).observe(time.perf_counter() - started)


async def _accept(request: Request) -> tuple[str, dict]:
    received_at = time.time()
    payload = await request.body()

    if not verify_github_signature(payload, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook signature")

    delivery_id = request.headers.get("X-GitHub-Delivery")
    if not delivery_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing X-GitHub-Delivery")
    delivery_id_var.set(delivery_id)

    event_name = request.headers.get("X-GitHub-Event")
    if event_name == "installation":
        # Rare, and safe to repeat, so it needs no queue.
        async with AsyncSessionLocal() as db:
            await record_installation_event(db, json.loads(payload))
        return "installation", {"received": True, "queued": False}

    if event_name != "pull_request":
        return "ignored", {"received": True, "queued": False, "reason": "Unsupported event"}

    try:
        event = GitHubPullRequestEvent.model_validate_json(payload)
    except ValidationError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unexpected payload") from None

    if event.action not in SUPPORTED_ACTIONS:
        return "ignored", {"received": True, "queued": False, "reason": "Unsupported action"}

    job = ReviewJob(
        delivery_id=delivery_id,
        received_at=received_at,
        installation_id=event.installation.id,
        github_repo_id=event.repository.id,
        owner=event.repository.owner.login,
        repo=event.repository.name,
        full_name=event.repository.full_name,
        repo_url=event.repository.html_url,
        number=event.pull_request.number,
    )

    try:
        queued = await review_job_service.enqueue(job)
    except RedisError:
        # GitHub records a failed delivery, which the redelivery job picks up.
        logger.exception("Could not queue the delivery")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Queue unavailable") from None

    if not queued:
        logger.info("Duplicate delivery ignored")
        return "duplicate", {"received": True, "queued": False, "reason": "Duplicate delivery"}

    logger.info("Queued %s#%s", job.full_name, job.number)
    return "queued", {"received": True, "queued": True}
