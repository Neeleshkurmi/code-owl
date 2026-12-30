import os

# Set before the app is imported: settings are read once.
os.environ.update(
    APP_NAME="Code Owl test",
    DEBUG="false",
    DATABASE_URL=os.environ.get(
        "TEST_DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/codeowl_test"
    ),
    ALEMBIC_DATABASE_URL="postgresql+psycopg://unused",
    DATABASE_SSL="disable",
    DB_POOL_SIZE="5",
    GITHUB_WEBHOOK_SECRET="test-secret",
    GITHUB_API_URL="http://github.test",
    GITHUB_APP_ID="1",
    GITHUB_APP_PRIVATE_KEY="unused",
    OPENAI_API_KEY="unused",
    OPENAI_BASE_URL="http://model.test",
    REDIS_URL=os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15"),
    GITHUB_OAUTH_APP_CLIENT_ID="unused",
    GITHUB_OAUTH_APP_CLIENT_SECRET="unused",
    JWT_SECRET_KEY="a-test-key-that-is-long-enough-for-hs256",
    FRONTEND_PROD_URL="http://localhost",
    FRONTEND_DEV_URL="http://localhost",
    GITHUB_OAUTH_REDIRECT_URI="http://localhost",
    REVIEW_QUEUE_BACKEND="redis",
    RAG_ENABLED="false",
    LLM_BACKEND="openai",
    JOB_CLAIM_IDLE_SECONDS="1",
    JOB_HEARTBEAT_SECONDS="1",
    METRICS_ENABLED="true",
    METRICS_TOKEN="metrics-secret",
    RAZORPAY_KEY_ID="rzp_test",
    RAZORPAY_KEY_SECRET="key-secret",
    RAZORPAY_WEBHOOK_SECRET="hook-secret",
    CREDIT_PACKS="50:19900,200:69900",
)

import pytest  # noqa: E402

from app.core.redis import redis_client  # noqa: E402
from app.db.database import AsyncSessionLocal, Base, engine  # noqa: E402
from app.models import oauth_login_code, user  # noqa: E402, F401
from app.schemas.job import ReviewJob  # noqa: E402
from app.services.credits import grant  # noqa: E402


@pytest.fixture
async def redis():
    await redis_client.flushdb()
    yield redis_client
    await redis_client.flushdb()


@pytest.fixture
async def db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as session:
        for account in (1, 2):
            await grant(session, account, 100)
        yield session


@pytest.fixture
def job():
    return ReviewJob(
        delivery_id="d-1",
        received_at=0,
        installation_id=7,
        github_repo_id=99,
        owner="acme",
        repo="shop",
        full_name="acme/shop",
        repo_url="https://github.com/acme/shop",
        number=5,
    )
