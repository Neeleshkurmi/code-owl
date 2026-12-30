"""Time a 500-line diff on your model. Run this first when choosing one.

    python -m eval.bench --runs 10
"""

import argparse
import asyncio
import time
from pathlib import Path

from app.services.diff_parser import DiffParser
from app.services.llm import ChatLLM
from app.services.review_graph import ReviewPipeline
from eval.report import percentile

APP = Path(__file__).resolve().parents[1] / "app"


def sample_diff(lines: int) -> str:
    """This project's own code, presented as newly added files."""
    out: list[str] = []
    left = lines
    for path in sorted(APP.rglob("*.py")):
        code = path.read_text(encoding="utf-8").splitlines()[:left]
        if len(code) < 20:
            continue
        name = path.relative_to(APP.parent).as_posix()
        out += [
            f"diff --git a/{name} b/{name}", "--- /dev/null", f"+++ b/{name}",
            f"@@ -0,0 +1,{len(code)} @@", *(f"+{line}" for line in code),
        ]  # fmt: skip
        left -= len(code)
        if left < 20:
            break
    return "\n".join(out) + "\n"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lines", type=int, default=500)
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()
    hunks = DiffParser.parse(sample_diff(args.lines))
    pipeline = ReviewPipeline(ChatLLM())
    times = []
    for number in range(args.runs):
        started = time.perf_counter()
        result = await pipeline.run(hunks, [])
        times.append(time.perf_counter() - started)
        print(
            f"run {number + 1}: {times[-1]:.1f} s, {result.usage.prompt_tokens} prompt tokens, "
            f"{result.usage.completion_tokens} output tokens, failed: {result.failed_agents or 'none'}"
        )
    print(f"\nmedian {percentile(times, 0.5):.1f} s, p95 {percentile(times, 0.95):.1f} s")


if __name__ == "__main__":
    asyncio.run(main())
