import json
import os
from pathlib import Path

DATA = Path(__file__).parent / "data"
PRS = DATA / "prs.json"
LABELS = DATA / "labels.csv"
KNOWN_BUGS = DATA / "known_bugs.json"

VARIANTS = {
    # agents, codebase context, filter
    "baseline": (("general",), False, False),
    "rag": (("general",), True, False),
    "agents": (("bugs", "security", "performance"), True, True),
}


def results_path(variant: str) -> Path:
    return DATA / f"results-{variant}.jsonl"


def load_results(variant: str) -> list[dict]:
    path = results_path(variant)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def pr_id(pr: dict) -> str:
    return f"{pr['repo']}#{pr['number']}"


def github_headers(accept: str = "application/vnd.github+json") -> dict:
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return headers
