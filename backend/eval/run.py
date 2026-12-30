"""Review the evaluation set without posting anything.

    python -m eval.run baseline     # one reviewer, no context, no filter
    python -m eval.run rag          # the same reviewer with codebase context
    python -m eval.run agents       # three agents, context and the filter

Stops and resumes safely: finished pull requests are skipped.
"""

import argparse
import asyncio
import json
import time

from app.core.github_client import GitHubClient
from app.schemas.job import ReviewJob
from app.services.diff_parser import DiffParser
from app.services.llm import ChatLLM, cost_usd
from app.services.review_graph import ReviewPipeline
from eval.common import PRS, VARIANTS, github_headers, load_results, pr_id, results_path


class PublicGitHub(GitHubClient):
    """Reads public repositories without the GitHub App."""

    def __init__(self):
        self.base_url = "https://api.github.com"

    async def _get_headers(self, installation_id, accept="application/vnd.github+json"):
        return github_headers(accept)


async def review(pr: dict, variant: str, llm, indexer) -> dict:
    agents, _, strict = VARIANTS[variant]
    owner, _, repo = pr["repo"].partition("/")
    context = None
    index_started = time.perf_counter()
    if indexer is not None:
        job = ReviewJob(
            delivery_id="eval", received_at=0, installation_id=0,
            github_repo_id=pr["repo_id"], owner=owner, repo=repo, full_name=pr["repo"],
            repo_url=pr["url"], number=pr["number"],
        )  # fmt: skip
        context = await indexer.prepare(job, pr["base"])
        if context is None:
            # Counting this as a "with context" result would be wrong.
            raise RuntimeError("Could not index the repository")
    started = time.perf_counter()
    result = await ReviewPipeline(llm, agents, context, strict).run(
        DiffParser.parse(pr["diff"]), []
    )
    if result.failed_agents:
        raise RuntimeError(f"Model calls failed: {result.failed_agents}")
    return {
        "pr": pr_id(pr),
        "url": pr["url"],
        "changed_lines": pr["changed_lines"],
        "findings": [finding.model_dump() for finding in result.findings],
        "dropped": {f"{c}/{r}": n for (c, r), n in result.dropped.items()},
        "skipped_hunks": len(result.skipped),
        "prompt_tokens": result.usage.prompt_tokens,
        "completion_tokens": result.usage.completion_tokens,
        "cost_usd": cost_usd(result.usage),
        "index_seconds": round(started - index_started, 2),
        "review_seconds": round(time.perf_counter() - started, 2),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=VARIANTS)
    parser.add_argument("--split", choices=["test", "tune"], default="test")
    args = parser.parse_args()

    done = {row["pr"] for row in load_results(args.variant)}
    prs = [
        pr
        for pr in json.loads(PRS.read_text(encoding="utf-8"))
        if pr["split"] == args.split and pr_id(pr) not in done
    ]
    indexer = None
    if VARIANTS[args.variant][1]:
        from app.services.rag.indexer import RepositoryIndexer

        indexer = RepositoryIndexer(PublicGitHub())
    llm = ChatLLM()

    failed = 0
    for pr in prs:  # One at a time, so the timings mean something.
        try:
            row = await review(pr, args.variant, llm, indexer)
        except Exception as error:
            failed += 1
            print(f"{pr_id(pr)}: failed, run again to retry ({error})")
            continue
        with results_path(args.variant).open("a", encoding="utf-8") as out:
            out.write(json.dumps({**row, "split": args.split}) + "\n")
        print(f"{pr_id(pr)}: {len(row['findings'])} findings, {row['review_seconds']} s")
    if failed:
        raise SystemExit(f"{failed} pull requests failed")


if __name__ == "__main__":
    asyncio.run(main())
