import json
import os
import subprocess
import sys

import pytest

from app.db.database import connect_args

# What Vercel's build runs to find the queue subscriptions of the worker. A
# library logging during the import must not end up in front of the JSON.
SCRIPT = """
import importlib, json, logging, sys
import app.core.logging as app_logging
app_logging.configure_logging()
logging.getLogger("some.library").info("logged during import")
importlib.import_module("worker.vercel_review_worker")
from vercel.queue import get_subscriptions
json.dump([s.topic for s in get_subscriptions()], sys.stdout)
"""


def test_worker_import_leaves_stdout_to_vercel():
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        env={**os.environ, "VERCEL": "1", "VERCEL_REGION": "iad1", "VERCEL_DEPLOYMENT_ID": "dpl_test"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["code-owl-review-jobs"]
    assert "logged during import" in result.stderr


@pytest.mark.parametrize(
    "driver, options",
    [
        ("asyncpg", {"statement_cache_size": 0, "ssl": "require"}),
        ("psycopg", {"prepare_threshold": None, "sslmode": "require"}),
    ],
)
def test_both_database_drivers_get_options_they_know(driver, options):
    assert connect_args(f"postgresql+{driver}://u:p@host/db", "require") == options
