from redis.asyncio import BlockingConnectionPool, Redis

from app.core.config import settings


# A burst of webhooks waits a moment for a connection. The default pool raises
# an error instead once it is full.
redis_client = Redis.from_pool(
    BlockingConnectionPool.from_url(
        settings.redis_url,
        decode_responses = True,
        max_connections = 50,
        timeout = 5,
    )
)
