import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from app.core.config import settings

_REVIEW_BUCKETS = (1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300, 600)

webhook_seconds = Histogram(
    "codeowl_webhook_seconds",
    "Time to answer a webhook",
    ["outcome"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
queue_wait_seconds = Histogram(
    "codeowl_queue_wait_seconds",
    "Time from webhook received to work started (first attempt)",
    buckets=_REVIEW_BUCKETS,
)
queue_depth = Gauge("codeowl_queue_depth", "Jobs queued or in progress")
queue_oldest_seconds = Gauge("codeowl_queue_oldest_seconds", "Age of the oldest job")
dead_letter_depth = Gauge("codeowl_dead_letter_depth", "Jobs that ran out of attempts")
job_failures = Counter("codeowl_job_failures", "Failed job attempts", ["final"])

review_seconds = Histogram(
    "codeowl_review_seconds",
    "Time from webhook received to review posted",
    ["mode", "size"],
    buckets=_REVIEW_BUCKETS,
)
reviews = Counter("codeowl_reviews", "Finished review runs", ["outcome", "mode"])
llm_seconds = Histogram(
    "codeowl_llm_seconds", "Model call time", ["agent"], buckets=_REVIEW_BUCKETS
)
llm_tokens = Counter("codeowl_llm_tokens", "Model tokens", ["agent", "kind"])
llm_failures = Counter("codeowl_llm_failures", "Failed model calls", ["agent"])
findings = Counter("codeowl_findings", "Findings by result", ["category", "result"])
cost_usd = Histogram(
    "codeowl_review_cost_usd",
    "Model cost of one review run",
    buckets=(0.0001, 0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1),
)
rag_seconds = Histogram(
    "codeowl_rag_seconds", "Codebase context time", ["step"], buckets=_REVIEW_BUCKETS
)
rag_failures = Counter("codeowl_rag_failures", "Reviews that ran without context")


def size_bucket(changed_lines: int) -> str:
    for limit in (100, 500, 1000):
        if changed_lines <= limit:
            return f"<={limit}"
    return ">1000"


def is_authorized(header: str | None) -> bool:
    """Prometheus sends "Bearer <METRICS_TOKEN>". No token set means no access."""
    expected = f"Bearer {settings.metrics_token}"
    return bool(settings.metrics_token) and secrets.compare_digest(
        (header or "").encode(), expected.encode()
    )


class _MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        allowed = is_authorized(self.headers.get("Authorization"))
        body = generate_latest() if allowed else b""
        self.send_response(200 if allowed else 401)
        self.send_header("Content-Type", CONTENT_TYPE_LATEST)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_metrics_server(port: int) -> ThreadingHTTPServer:
    """The worker has no web app, so it serves its metrics from a thread."""
    server = ThreadingHTTPServer(("0.0.0.0", port), _MetricsHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server
