import difflib
import random

from app.services.diff_parser import DiffParser
from app.services.incremental import select_new_hunks


def git_diff(old: list[str], new: list[str], path="a.py", n=3) -> str:
    body = "\n".join(difflib.unified_diff(old, new, f"a/{path}", f"b/{path}", lineterm="", n=n))
    return f"diff --git a/{path} b/{path}\n{body}\n" if body else ""


def test_no_newline_marker_is_not_a_line():
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n"
        " a\n-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n"
    )
    assert DiffParser.get_changed_lines(diff) == {"x.py": {2}}


def test_code_that_looks_like_diff_headers():
    diff = (
        "diff --git a/x.sql b/x.sql\n--- a/x.sql\n+++ b/x.sql\n@@ -1,2 +1,2 @@\n"
        "--- old comment\n+++ b/fake\n keep\n"
        "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
        "diff --git a/y.py b/y.py\n--- a/y.py\n+++ b/y.py\n@@ -0,0 +1 @@\n+y\n"
    )
    assert DiffParser.get_changed_lines(diff) == {"x.sql": {1}, "y.py": {1}}


def test_quoted_path():
    diff = (
        'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n--- /dev/null\n'
        '+++ "b/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+x\n'
    )
    assert DiffParser.get_changed_lines(diff) == {"café.py": {1}}


def test_line_numbers_match_the_file():
    rng = random.Random(1)
    for _ in range(200):
        old = [f"line {rng.randrange(20)}" for _ in range(rng.randrange(1, 40))]
        new = [x for x in old if rng.random() > 0.2]
        for _ in range(rng.randrange(5)):
            new.insert(rng.randrange(len(new) + 1), f"new {rng.random()}")
        for hunk in DiffParser.parse(git_diff(old, new)):
            for line in hunk.lines:
                if line.new is not None:
                    assert new[line.new - 1] == line.text
                if line.old is not None:
                    assert old[line.old - 1] == line.text


def test_incremental_covers_exactly_the_new_lines():
    """Whatever the edits, lines that are new since the last review and still
    differ from the base are selected."""
    rng = random.Random(2)
    for case in range(300):
        base = [f"base {i}" for i in range(rng.randrange(5, 80))]

        def edit(lines, tag):
            lines = [x for x in lines if rng.random() > 0.05]
            for i in range(rng.randrange(1, 5)):
                lines.insert(rng.randrange(len(lines) + 1), f"{tag} {case} {i}")
            return lines

        reviewed = edit(base, "first")
        head = edit(reviewed, "second")
        pr = DiffParser.parse(git_diff(base, head))
        delta = DiffParser.parse(git_diff(reviewed, head))
        shown = {l.text for h in select_new_hunks(pr, delta) for l in h.lines if l.kind == "+"}
        assert {x for x in head if x.startswith("second")} <= shown


def test_changes_merged_from_base_are_left_out():
    base_new = ["merged"] + [f"l{i}" for i in range(50)]
    reviewed = [f"l{i}" for i in range(50)] + ["mine"]
    head = base_new + ["mine", "mine too"]
    pr = DiffParser.parse(git_diff(base_new, head))
    delta = DiffParser.parse(git_diff(reviewed, head))
    chosen = select_new_hunks(pr, delta)
    assert "merged" not in {l.text for h in chosen for l in h.lines}
    assert "mine too" in {l.text for h in chosen for l in h.lines}


def test_new_file_is_trimmed():
    head = [f"l{i}" for i in range(500)]
    reviewed = head[:250] + head[251:]
    pr = DiffParser.parse(git_diff([], head))
    delta = DiffParser.parse(git_diff(reviewed, head))
    chosen = select_new_hunks(pr, delta)
    assert sum(len(h.lines) for h in chosen) == 21


def test_reviewed_lines_come_back_as_context_only():
    old = [f"l{i}" for i in range(30)]
    new = old + ["fresh"]
    hunks = select_new_hunks(
        DiffParser.parse(git_diff([], new)), DiffParser.parse(git_diff(old, new))
    )
    assert [h.added for h in hunks] == [{31}]
    assert "   30   l29" in hunks[0].render() and "   31 + fresh" in hunks[0].render()
