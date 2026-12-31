from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str
    debug: bool
    database_url: str
    github_webhook_secret: str
    github_api_url: str = "https://api.github.com"
    github_app_id: int
    github_app_private_key: str
    openai_api_key: str
    openai_base_url: str
    redis_url: str
    review_queue_backend: str = "redis"
    alembic_database_url: str
    github_oauth_app_client_id: str
    github_oauth_app_client_secret: str
    jwt_secret_key: str
    frontend_prod_url: str
    frontend_dev_url: str
    github_oauth_redirect_uri: str

    # Database. The defaults suit a serverless host behind a pooler; a
    # long-running worker needs a larger pool.
    database_ssl: str = "require"
    db_pool_size: int = 1
    db_max_overflow: int = 0

    # Queue
    delivery_id_ttl_seconds: int = 7 * 24 * 3600
    worker_concurrency: int = 4
    job_claim_idle_seconds: int = 60
    job_heartbeat_seconds: int = 15
    job_max_attempts: int = 3
    redelivery_interval_seconds: int = 600
    redelivery_lookback_hours: int = 24

    # Model. "openai" is any OpenAI-compatible endpoint.
    llm_backend: str = "openai"
    llm_model: str = "gpt-oss-120b"
    llm_timeout_seconds: float = 120
    llm_max_parallel: int = 6
    ollama_base_url: str = "http://localhost:11434"
    ollama_num_ctx: int = 8192
    max_output_tokens: int = 1500  # Ollama
    hosted_max_output_tokens: int = 4000  # Includes the model's reasoning

    # Review
    review_agents: str = "bugs,security,performance"
    prompt_token_budget: int = 6000
    context_token_budget: int = 1800
    max_batches: int = 6
    confidence_bugs: float = 0.6
    confidence_security: float = 0.6
    confidence_performance: float = 0.7

    # Codebase context. Off by default because it needs ChromaDB.
    rag_enabled: bool = False
    chroma_host: str = "localhost"
    chroma_port: int = 8000
    embedding_backend: str = "ollama"  # "ollama" or "onnx"
    embedding_model: str = "nomic-embed-text"
    index_max_files: int = 3000
    index_max_archive_mb: int = 100

    # Billing. Packs are "credits:price" in the smallest unit, paise for INR.
    # False lets everyone in and reviews for free. For trying things out.
    billing_required: bool = True
    credits_per_review: int = Field(default=1, ge=1)
    credit_packs: str = "50:19900,200:69900"
    billing_currency: str = "INR"
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""
    # The name in github.com/apps/<slug>, for the "install" link.
    github_app_slug: str = ""

    # Metrics and cost
    metrics_enabled: bool = False
    metrics_token: str = ""
    worker_metrics_port: int = 9100
    gpu_usd_per_hour: float = 0.0
    prompt_usd_per_million: float = 0.0
    completion_usd_per_million: float = 0.0

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent / "../../.env",
        extra="ignore",
    )

    @property
    def packs(self) -> dict[int, int]:
        pairs = (pack.split(":") for pack in self.credit_packs.split(",") if pack.strip())
        return {int(credits): int(amount) for credits, amount in pairs}


settings = Settings()
