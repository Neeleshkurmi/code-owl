from app.schemas.review import AgentFinding, Finding
from app.services.diff_parser import DiffParser
from app.services.findings import filter_findings
from app.services.github_review_service import comment_body
from app.services.prompts import Batch, estimate_tokens, make_batches, user_prompt

DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,5 @@
 def total(items):
+    count = len(items)
+    average = sum(items) / count
+    return average
     pass
"""
HUNKS = DiffParser.parse(DIFF)


def finding(**changes):
    values = dict(
        file="a.py", line=3, evidence="average = sum(items) / count", severity="high",
        message="Division by zero when items is empty", confidence=0.9, category="bugs",
    )  # fmt: skip
    return Finding(**{**values, **changes})


def run(*findings, comments=(), strict=True):
    kept, dropped = filter_findings(list(findings), HUNKS, list(comments), strict)
    return kept, {reason for _, reason in dropped}


def test_keeps_a_good_finding():
    assert run(finding())[0] == [finding()]


def test_moves_a_finding_to_the_quoted_line():
    assert run(finding(line=5))[0][0].line == 3


def test_drops_invented_code_files_and_lines():
    assert run(finding(evidence="os.system(cmd)")) == ([], {"not_in_diff"})
    assert run(finding(file="b.py")) == ([], {"not_in_diff"})
    assert run(finding(line=1, evidence="def total(items):")) == ([], {"not_in_diff"})
    assert run(finding(line=99), strict=False) == ([], {"not_in_diff"})


def test_confidence():
    assert run(finding(confidence=0.3)) == ([], {"low_confidence"})
    assert run(finding(confidence=0.3), strict=False)[0]


def test_two_agents_same_issue():
    other = finding(
        category="performance", confidence=0.8, line=4, evidence="return average",
        message="Empty items gives a division by zero",
    )  # fmt: skip
    kept, reasons = run(finding(), other)
    assert [f.category for f in kept] == ["bugs"] and reasons == {"duplicate"}


def test_one_slow_query_on_two_lines():
    first = finding(category="performance", message="Per-order SELECT adds a round trip")
    second = finding(category="performance", line=2, evidence="count = len(items)",
                     message="Fetching one row per iteration repeats latency", confidence=0.8)  # fmt: skip
    assert run(first, second) == ([first], {"duplicate"})


def test_two_different_issues_stay():
    other = finding(line=2, evidence="count = len(items)", message="Fails for a generator argument")
    assert len(run(finding(), other)[0]) == 2


def test_human_comment_already_says_it():
    human = {"path": "a.py", "line": 3, "body": "This divides by zero if items is empty, division bug"}
    assert run(finding(), comments=[human]) == ([], {"already_commented"})
    assert run(finding(), comments=[{**human, "body": "nit: naming"}])[0]
    assert run(finding(), comments=[{**human, "path": "b.py"}])[0]


def test_own_comment_on_the_same_line_in_other_words():
    body = comment_body(finding(message="Crashes without any input"))
    own = {"path": "a.py", "line": 3, "body": body}
    assert run(finding(), comments=[own]) == ([], {"already_commented"})
    # The code changed since, or another kind of problem: worth posting.
    assert run(finding(), comments=[{**own, "line": None, "original_line": 3}])[0]
    assert run(finding(category="security"), comments=[own])[0]


def test_percent_confidence():
    values = finding().model_dump(exclude={"category"})
    assert AgentFinding(**{**values, "confidence": 85}).confidence == 0.85


def big_diff(files, lines):
    return DiffParser.parse("".join(
        f"diff --git a/f{f}.py b/f{f}.py\n--- /dev/null\n+++ b/f{f}.py\n@@ -0,0 +1,{lines} @@\n"
        + "".join(f"+    value_{i} = compute({i})\n" for i in range(lines))
        for f in range(files)
    ))


def test_batches_respect_the_budget_and_lose_nothing():
    hunks = big_diff(4, 300)
    batches, skipped = make_batches(hunks, 2000, 100)
    assert not skipped
    assert all(estimate_tokens(user_prompt(b, "")) <= 2100 for b in batches)
    sent = [(h.path, l.new) for b in batches for h in b.hunks for l in h.lines]
    assert sent == [(h.path, l.new) for h in hunks for l in h.lines]


def test_what_does_not_fit_is_reported():
    batches, skipped = make_batches(big_diff(4, 300), 2000, 2)
    assert len(batches) == 2 and skipped
    minified = DiffParser.parse(
        "diff --git a/m.js b/m.js\n--- /dev/null\n+++ b/m.js\n@@ -0,0 +1 @@\n+" + "x" * 50000 + "\n"
    )
    assert make_batches(minified, 2000, 2)[0] == [] and make_batches(minified, 2000, 2)[1]


def test_prompt_shows_file_line_numbers():
    assert "    3 +     average" in user_prompt(Batch(HUNKS), "")
