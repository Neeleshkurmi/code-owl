"""Collect every comment into one sheet to label by hand.

    python -m eval.label

Open eval/data/labels.csv and fill the "relevant" column with y or n. The rows
are shuffled and do not say which version wrote them. The same comment from two
versions appears once. Running this again keeps the labels you already have.

y: a reviewer on this project would want this comment. It is correct, about the
   change, and worth acting on.
n: wrong, trivial, a guess, or a description of what the code does.
"""

import csv
import hashlib
import random

from eval.common import LABELS, VARIANTS, load_results

FIELDS = ["id", "url", "file", "line", "code", "comment", "relevant"]


def comment_id(pr: str, finding: dict) -> str:
    key = f"{pr}\0{finding['file']}\0{finding['line']}\0{finding['message']}"
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def read_labels() -> dict[str, dict]:
    if not LABELS.exists():
        return {}
    with LABELS.open(newline="", encoding="utf-8-sig") as file:
        return {row["id"]: row for row in csv.DictReader(file)}


def safe(text: str) -> str:
    # Spreadsheets run cells that start with these as formulas.
    return "'" + text if text[:1] in "=+-@" else text


def main() -> None:
    rows = read_labels()
    added = {}
    for variant in VARIANTS:
        for result in load_results(variant):
            if result["split"] != "test":
                continue
            for finding in result["findings"]:
                key = comment_id(result["pr"], finding)
                if key not in rows:
                    added[key] = {
                        "id": key, "url": f"{result['url']}/files", "file": finding["file"],
                        "line": finding["line"], "code": safe(finding["evidence"].strip()),
                        "comment": safe(finding["message"]), "relevant": "",
                    }  # fmt: skip
    new = list(added.values())
    random.shuffle(new)
    # utf-8-sig, so Excel shows accents correctly.
    with LABELS.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, FIELDS)
        writer.writeheader()
        writer.writerows([*rows.values(), *new])
    print(f"{len(new)} new comments, {len(rows) + len(new)} in total: {LABELS}")


if __name__ == "__main__":
    main()
