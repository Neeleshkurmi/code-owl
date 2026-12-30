"""Pick merged pull requests from public repositories.

    python -m eval.collect owner/repo owner/repo ... --test 50 --tune 10

Set GITHUB_TOKEN to avoid GitHub's low limit for anonymous requests.
"""

import argparse
import json
import random

import httpx

from app.services.diff_parser import DiffParser
from app.services.rag.chunker import is_indexable
from eval.common import DATA, PRS, github_headers

API = "https://api.github.com"


def candidates(client: httpx.Client, repo: str, limit: int, sizes: tuple[int, int]) -> list[dict]:
    found = []
    for page in range(1, 6):
        reply = client.get(
            f"{API}/repos/{repo}/pulls",
            params={"state": "closed", "sort": "updated", "direction": "desc",
                    "per_page": 100, "page": page},
            headers=github_headers(),
        )  # fmt: skip
        reply.raise_for_status()
        for pr in reply.json():
            if not pr["merged_at"] or (pr["user"] or {}).get("type") == "Bot":
                continue
            base, head = pr["base"]["sha"], pr["head"]["sha"]
            diff = client.get(
                f"{API}/repos/{repo}/compare/{base}...{head}",
                headers=github_headers("application/vnd.github.diff"),
            )
            if not diff.is_success:
                continue
            changed = sum(
                len(lines)
                for path, lines in DiffParser.get_changed_lines(diff.text).items()
                if is_indexable(path)
            )
            if sizes[0] <= changed <= sizes[1]:
                found.append({
                    "repo": repo, "repo_id": pr["base"]["repo"]["id"], "number": pr["number"],
                    "url": pr["html_url"], "base": base, "head": head,
                    "changed_lines": changed, "diff": diff.text,
                })  # fmt: skip
                print(f"{repo}#{pr['number']}: {changed} lines")
            if len(found) == limit:
                return found
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("repos", nargs="+")
    parser.add_argument("--test", type=int, default=50)
    parser.add_argument("--tune", type=int, default=10)
    parser.add_argument("--min-lines", type=int, default=20)
    parser.add_argument("--max-lines", type=int, default=800)
    args = parser.parse_args()
    if PRS.exists():
        raise SystemExit(f"{PRS} exists. Delete it to choose a new set.")

    needed = args.test + args.tune
    each = -(-needed // len(args.repos)) + 2
    with httpx.Client(timeout=60) as client:
        prs = [
            pr
            for repo in args.repos
            for pr in candidates(client, repo, each, (args.min_lines, args.max_lines))
        ]
    if len(prs) < needed:
        raise SystemExit(f"Found only {len(prs)} of {needed}. Add more repositories.")
    random.Random(0).shuffle(prs)
    for index, pr in enumerate(prs[:needed]):
        pr["split"] = "test" if index < args.test else "tune"
    DATA.mkdir(exist_ok=True)
    PRS.write_text(json.dumps(prs[:needed], indent=1), encoding="utf-8")
    print(f"Saved {args.test} test and {args.tune} tune pull requests to {PRS}")


if __name__ == "__main__":
    main()
