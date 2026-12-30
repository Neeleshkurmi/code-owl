"""Send many pull requests at once, each delivered several times, kill a worker
part-way, and check that every pull request got exactly one review.

Needs Redis and Postgres. It empties the given Redis database and recreates the
tables in the given Postgres database, so point it at throwaway ones:

    python -m loadtest.run --postgres postgresql+asyncpg://user:pass@localhost/codeowl_load \
        --redis redis://localhost:6379/14 --out results/loadtest.json

GitHub and the model are fakes: this measures the service, not review quality.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import platform
import random
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[1]
API, FAKE, SECRET = "http://127.0.0.1:8611", "http://127.0.0.1:8612", "load-test"


def environment(args) -> dict:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    return os.environ | {
        "APP_NAME": "load test", "DEBUG": "false", "DATABASE_URL": args.postgres,
        "ALEMBIC_DATABASE_URL": args.postgres.replace("+asyncpg", "+psycopg"),
        "DATABASE_SSL": "disable", "DB_POOL_SIZE": "10", "REDIS_URL": args.redis,
        "GITHUB_WEBHOOK_SECRET": SECRET, "GITHUB_API_URL": FAKE, "GITHUB_APP_ID": "1",
        "GITHUB_APP_PRIVATE_KEY": key.decode(), "OPENAI_API_KEY": "fake",
        "OPENAI_BASE_URL": f"{FAKE}/v1", "LLM_BACKEND": "openai", "RAG_ENABLED": "false",
        "REVIEW_QUEUE_BACKEND": "redis", "METRICS_ENABLED": "false", "JWT_SECRET_KEY": "x",
        "GITHUB_OAUTH_APP_CLIENT_ID": "x", "GITHUB_OAUTH_APP_CLIENT_SECRET": "x",
        "GITHUB_OAUTH_REDIRECT_URI": "x", "FRONTEND_PROD_URL": "http://x",
        "FRONTEND_DEV_URL": "http://x", "WORKER_CONCURRENCY": str(args.concurrency),
        "LLM_MAX_PARALLEL": "50", "JOB_CLAIM_IDLE_SECONDS": "6",
        "JOB_HEARTBEAT_SECONDS": "2",
    }  # fmt: skip


def reset(args) -> None:
    import redis
    from sqlalchemy import create_engine, text

    for url in (args.postgres, args.redis):
        if "load" not in url and not url.endswith("/14"):
            sys.exit(f"Refusing to wipe {url.rsplit('/', 1)[-1]!r}: use a *load* database, or Redis /14")
    redis.Redis.from_url(args.redis).flushdb()
    engine = create_engine(args.postgres.replace("+asyncpg", "+psycopg"))
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))


def give_credits(args) -> None:
    """The fake installation belongs to account 1. Exactly one credit a review:
    a pull request that is charged twice would leave another without a review."""
    from sqlalchemy import create_engine, text

    engine = create_engine(args.postgres.replace("+asyncpg", "+psycopg"))
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO credit_accounts (github_account_id, balance, activated_at, created_at)"
                " VALUES (1, :credits, now(), now())"
            ),
            {"credits": args.prs},
        )


async def wait_for(url: str) -> None:
    async with httpx.AsyncClient() as client:
        for _ in range(100):
            try:
                await client.get(url)
                return  # Any answer will do: /health wants a login.
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.2)
    raise TimeoutError(url)


def delivery(number: int) -> tuple[bytes, dict]:
    body = json.dumps({
        "action": "opened", "installation": {"id": 7},
        "repository": {
            "id": 99, "name": "shop", "full_name": "acme/shop",
            "html_url": "https://github.test/acme/shop", "owner": {"login": "acme"},
        },
        "pull_request": {
            "id": 10_000 + number, "number": number, "title": "x", "html_url": "x",
            "base": {"ref": "main", "sha": "base"}, "head": {"ref": "f", "sha": "x"},
        },
    }).encode()  # fmt: skip
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {
        "X-Hub-Signature-256": f"sha256={signature}",
        "X-GitHub-Delivery": str(uuid.uuid4()),
        "X-GitHub-Event": "pull_request",
    }


async def main(args) -> dict:
    reset(args)
    env = environment(args)
    logs = Path(tempfile.mkdtemp(prefix="codeowl-load-"))
    processes: list[subprocess.Popen] = []

    def start(name: str, *command: str) -> subprocess.Popen:
        log = open(logs / f"{name}.log", "w")
        process = subprocess.Popen(
            [sys.executable, "-m", *command], cwd=ROOT, env=env, stdout=log, stderr=log
        )
        processes.append(process)
        return process

    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT, env=env, check=True, capture_output=True,
        )  # fmt: skip
        give_credits(args)
        start("fake", "uvicorn", "loadtest.fake_services:app", "--port", "8612", "--log-level", "warning")
        start("api", "uvicorn", "app.main:app", "--port", "8611", "--log-level", "warning")
        workers = [start(f"worker{i}", "worker.review_worker") for i in range(args.workers)]
        await asyncio.gather(wait_for(f"{API}/health"), wait_for(f"{FAKE}/state"))

        deliveries = [delivery(n) for n in range(1, args.prs + 1)] * args.repeats
        random.shuffle(deliveries)
        limits = httpx.Limits(max_connections=len(deliveries))
        async with httpx.AsyncClient(limits=limits, timeout=30) as client:

            async def send(body, headers):
                started = time.perf_counter()
                response = await client.post(
                    f"{API}/api/v1/webhooks/github", content=body, headers=headers
                )
                return time.perf_counter() - started, response.status_code

            started = time.time()
            answers = await asyncio.gather(*(send(*d) for d in deliveries))

            killed_at = None
            while time.time() - started < args.timeout:
                state = (await client.get(f"{FAKE}/state")).json()
                # Kill with no warning while it holds unfinished reviews.
                if killed_at is None and len(state) >= args.prs // 5:
                    workers[0].send_signal(signal.SIGKILL)
                    killed_at = len(state)
                if len(state) == args.prs:
                    break
                await asyncio.sleep(0.2)
            finished = time.time() - started
            # Long enough for an abandoned job to be claimed and posted again.
            await asyncio.sleep(10)
            state = (await client.get(f"{FAKE}/state")).json()
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=30)

    times = sorted(seconds for seconds, _ in answers)
    codes = [code for _, code in answers]
    return {
        "pull_requests": args.prs,
        "deliveries_sent_at_once": len(deliveries),
        "accepted": codes.count(202),
        "duplicates_ignored": codes.count(200),
        "errors": sum(code >= 300 for code in codes),
        "webhook_ms": {
            "p50": round(statistics.median(times) * 1000),
            "p99": round(times[int(len(times) * 0.99) - 1] * 1000),
            "max": round(times[-1] * 1000),
        },
        "worker_killed_after_reviews": killed_at,
        "reviews_posted": sum(state.values()),
        "pull_requests_reviewed": len(state),
        "pull_requests_reviewed_twice": sum(count > 1 for count in state.values()),
        "seconds_until_all_reviewed": round(finished, 1),
        "setup": {
            "workers": args.workers,
            "reviews_per_worker": args.concurrency,
            "machine": f"{os.cpu_count()} CPUs, {platform.system()}",
            "github_and_model": "fake: 0.05-0.3 s per GitHub call, 0.5-2 s per model call",
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--postgres", required=True)
    parser.add_argument("--redis", required=True)
    parser.add_argument("--prs", type=int, default=50)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--out")
    options = parser.parse_args()
    result = asyncio.run(main(options))
    print(json.dumps(result, indent=2))
    if options.out:
        Path(options.out).parent.mkdir(parents=True, exist_ok=True)
        Path(options.out).write_text(json.dumps(result, indent=2) + "\n")
    bad = result["errors"] or result["pull_requests_reviewed_twice"] or result["pull_requests_reviewed"] != options.prs
    sys.exit(1 if bad or result["webhook_ms"]["p99"] >= 1000 else 0)
