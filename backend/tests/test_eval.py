import csv
import json

import pytest

from app.services.diff_parser import DiffParser
from eval import common, label, report
from eval.bench import sample_diff


def finding(message, line=1):
    return {"file": "a.py", "line": line, "evidence": "=x", "message": message}


def row(findings):
    return {
        "pr": "o/r#1", "url": "u", "split": "test", "changed_lines": 500, "findings": findings,
        "prompt_tokens": 10, "cost_usd": 0, "review_seconds": 5,
    }  # fmt: skip


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "DATA", tmp_path)
    monkeypatch.setattr(label, "LABELS", tmp_path / "labels.csv")
    monkeypatch.setattr(report, "KNOWN_BUGS", tmp_path / "bugs.json")
    for name, findings in {
        "rag": [finding("good"), finding("bad"), finding("worse")],
        "agents": [finding("good"), finding("bad")],
    }.items():
        (tmp_path / f"results-{name}.jsonl").write_text(json.dumps(row(findings)) + "\n")
    return tmp_path


def test_label_then_report(data, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["report"])
    label.main()
    with pytest.raises(SystemExit, match="3 comments have no"):
        report.main()

    rows = list(label.read_labels().values())
    assert len(rows) == 3 and rows[0]["code"] == "'=x"
    for item in rows:
        item["relevant"] = "y" if item["comment"] == "good" else "N"
    with (data / "labels.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, label.FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    label.main()  # Keeps the labels.
    capsys.readouterr()
    report.main()
    result = json.loads(capsys.readouterr().out)
    assert result["rag"]["relevant_percent"] == 33.3
    assert result["agents"]["relevant_percent"] == 50.0
    assert result["false_positives_cut_percent"] == 50.0


def test_bench_diff_size():
    changed = DiffParser.get_changed_lines(sample_diff(500))
    assert 480 <= sum(map(len, changed.values())) <= 500
