"""Compare prompt sizes of a full and an incremental re-review on real history.

    python -m eval.replay path/to/repo --ref main --commits 4 --out results/tokens.json

Every run of N commits in a row is treated as a pull request that was pushed one
commit at a time. No model is called: token counts are the same estimate that
the service uses to fill its prompts, for all three agents, without codebase
context.
"""

import argparse
import asyncio
import json
import statistics
import subprocess
from pathlib import Path

from app.schemas.review import AgentOutput
from app.services.diff_parser import DiffParser, Hunk
from app.services.incremental import select_new_hunks
from app.services.llm import Usage
from app.services.review_graph import ReviewPipeline


class NoModel:
    async def review(self, agent, system, prompt):
        return AgentOutput(findings=[]), Usage()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--commits", type=int, default=4)
    parser.add_argument("--out")
    args = parser.parse_args()

    def git(*command: str) -> str:
        done = subprocess.run(
            ["git", "-C", args.repo, *command], check=True, capture_output=True
        )
        return done.stdout.decode("utf-8", "replace")

    def hunks(base: str, head: str) -> list[Hunk]:
        return DiffParser.parse(git("diff", "--no-ext-diff", "--no-color", f"{base}...{head}"))

    history = git("rev-list", "--first-parent", "--reverse", args.ref).split()
    pipeline = ReviewPipeline(NoModel())

    async def tokens(selected: list[Hunk]) -> int:
        return (await pipeline.run(selected, [])).estimated_prompt_tokens

    full = incremental = 0
    savings = []
    for start in range(len(history) - args.commits):
        base, *pushes = history[start : start + args.commits + 1]
        for reviewed, head in zip(pushes, pushes[1:]):
            pr = hunks(base, head)
            whole = await tokens(pr)
            if not whole:
                continue
            part = await tokens(select_new_hunks(pr, hunks(reviewed, head)))
            full += whole
            incremental += part
            savings.append(100 * (1 - part / whole))
    if not savings:
        raise SystemExit("Not enough commits")
    result = {
        "re_reviews": len(savings),
        "commits_per_pull_request": args.commits,
        "full_prompt_tokens": full,
        "incremental_prompt_tokens": incremental,
        "saved_percent": round(100 * (1 - incremental / full), 1),
        "median_saved_percent": round(statistics.median(savings), 1),
        "note": "Estimated prompt tokens; no model was called.",
    }
    print(json.dumps(result, indent=2))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
