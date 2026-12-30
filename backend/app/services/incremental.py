"""Pick the parts of a pull request that new commits changed."""

from dataclasses import replace

from app.services.diff_parser import Hunk

CONTEXT_LINES = 10


def trim(hunk: Hunk, wanted: set[int], context: int = CONTEXT_LINES) -> list[Hunk]:
    """Cut a hunk down to the wanted new-file lines plus some context. A new
    file is a single hunk, so without this every push would resend all of it.
    Added lines that were reviewed before become plain context."""
    keep: set[int] = set()
    position = next((line.new for line in hunk.lines if line.new is not None), 0)
    for index, line in enumerate(hunk.lines):
        if line.new is not None:
            position = line.new
            hit = line.new in wanted
            position += 1
        else:
            hit = position in wanted
        if hit:
            keep.update(range(index - context, index + context + 1))

    pieces: list[Hunk] = []
    previous = None
    for index, line in enumerate(hunk.lines):
        if index not in keep:
            continue
        if previous is None or index != previous + 1:
            pieces.append(Hunk(path=hunk.path, section=hunk.section))
        if line.kind == "+" and line.new not in wanted:
            line = replace(line, kind=" ")
        pieces[-1].lines.append(line)
        previous = index
    return pieces


def select_new_hunks(pr_hunks: list[Hunk], delta_hunks: list[Hunk]) -> list[Hunk]:
    """Hunks of the PR diff that the delta (last reviewed commit to head) also
    touches. Both diffs end at the same commit, so new-file line numbers match.
    Lines merged in from the base branch are in the delta but not in the PR
    diff, so they drop out."""
    delta: dict[str, set[int]] = {}
    for hunk in delta_hunks:
        delta.setdefault(hunk.path, set()).update(hunk.touched)

    selected: list[Hunk] = []
    for hunk in pr_hunks:
        wanted = hunk.touched & delta.get(hunk.path, set())
        if wanted:
            selected.extend(trim(hunk, wanted))
    return selected
