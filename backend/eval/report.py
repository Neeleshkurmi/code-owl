"""Score the versions from the labels.

    python -m eval.report --out results/evaluation.json

To check that the filter does not throw away real bugs, list known ones in
eval/data/known_bugs.json: [{"pr": "owner/repo#1", "file": "a.py", "line": 10}]
"""

import argparse
import json
import math
from pathlib import Path

from eval.common import KNOWN_BUGS, VARIANTS, load_results
from eval.label import comment_id, read_labels


def interval(good: int, total: int) -> list[float]:
    """95% Wilson interval, in percent."""
    if not total:
        return [0.0, 100.0]
    z, p = 1.96, good / total
    middle = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return [round(100 * (middle - spread) / scale, 1), round(100 * (middle + spread) / scale, 1)]


def percentile(values: list[float], share: float) -> float | None:
    values = sorted(values)
    return values[max(math.ceil(share * len(values)) - 1, 0)] if values else None


def score(rows: list[dict], labels: dict[str, bool], bugs: list[dict]) -> dict:
    marks = [labels[comment_id(r["pr"], f)] for r in rows for f in r["findings"]]
    good = sum(marks)
    found = sum(
        any(
            row["pr"] == bug["pr"] and f["file"] == bug["file"] and abs(f["line"] - bug["line"]) <= 5
            for row in rows
            for f in row["findings"]
        )
        for bug in bugs
    )
    near_500 = [r["review_seconds"] for r in rows if 400 <= r["changed_lines"] <= 600]
    return {
        "pull_requests": len(rows),
        "comments": len(marks),
        "relevant_percent": round(100 * good / len(marks), 1) if marks else None,
        "relevant_95_percent_interval": interval(good, len(marks)),
        "false_positives_per_pr": round((len(marks) - good) / len(rows), 2),
        "known_bugs_found": f"{found}/{len(bugs)}" if bugs else None,
        "prompt_tokens_per_pr": round(sum(r["prompt_tokens"] for r in rows) / len(rows)),
        "cost_usd_per_pr": round(sum(r["cost_usd"] for r in rows) / len(rows), 5),
        "review_seconds_p95": percentile([r["review_seconds"] for r in rows], 0.95),
        "review_seconds_p95_near_500_lines": percentile(near_500, 0.95),
        "reviews_near_500_lines": len(near_500),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out")
    args = parser.parse_args()

    results = {
        name: [row for row in load_results(name) if row["split"] == "test"] for name in VARIANTS
    }
    results = {name: rows for name, rows in results.items() if rows}
    if not results:
        raise SystemExit("No results yet. Run eval.run first.")
    if len({frozenset(row["pr"] for row in rows) for rows in results.values()}) > 1:
        raise SystemExit("The versions reviewed different pull requests. Finish every eval.run.")

    labels = {
        key: row["relevant"].strip().lower() in ("y", "yes")
        for key, row in read_labels().items()
        if row["relevant"].strip().lower() in ("y", "yes", "n", "no")
    }
    missing = {
        comment_id(r["pr"], f) for rows in results.values() for r in rows for f in r["findings"]
    } - labels.keys()
    if missing:
        raise SystemExit(f"{len(missing)} comments have no y/n label. Run eval.label and fill them in.")

    bugs = json.loads(KNOWN_BUGS.read_text(encoding="utf-8")) if KNOWN_BUGS.exists() else []
    report = {name: score(rows, labels, bugs) for name, rows in results.items()}
    if "rag" in report and "agents" in report and report["rag"]["false_positives_per_pr"]:
        before, after = (report[n]["false_positives_per_pr"] for n in ("rag", "agents"))
        report["false_positives_cut_percent"] = round(100 * (1 - after / before), 1)
    print(json.dumps(report, indent=2))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
