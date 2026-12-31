import json
import logging
import sys
from contextvars import ContextVar

delivery_id_var: ContextVar[str | None] = ContextVar("delivery_id", default=None)
run_id_var: ContextVar[int | None] = ContextVar("run_id", default=None)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "delivery_id": delivery_id_var.get(),
            "run_id": run_id_var.get(),
        }
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps({k: v for k, v in entry.items() if v is not None})


def configure_logging() -> None:
    root = logging.getLogger()
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    # Not stdout: Vercel's build imports the worker and parses its stdout as JSON,
    # so one log line there fails the deploy.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    # httpx logs full URLs, which can hold signed download tokens.
    logging.getLogger("httpx").setLevel(logging.WARNING)
