"""Decide which of the model's findings are worth posting."""

import re
from collections import Counter

from app.core.config import settings
from app.schemas.review import Finding
from app.services.diff_parser import Hunk

AI_REVIEW_MARKER = "<!-- ai-pr-review -->"

_STOP_WORDS = frozenset(
    "a an and are as at be by can could for from if in into is it its may of on or "
    "should so that the then this to when which will with would you your".split()
)


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def words(text: str) -> set[str]:
    text = text.replace(AI_REVIEW_MARKER, " ")
    # Split snake_case and camelCase, so prose and identifiers can match.
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return set(re.findall(r"[a-z0-9]+", text.lower())) - _STOP_WORDS


def overlap(a: set[str], b: set[str]) -> float:
    """Share of the smaller set found in the other."""
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def similarity(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def locate(finding: Finding, added: dict[str, dict[int, str]]) -> int | None:
    """The changed line that holds the quoted evidence, or None. Models get the
    line slightly wrong more often than they misquote the code."""
    lines = added.get(finding.file, {})
    evidence = _squash(finding.evidence.split("\n")[0]).lstrip("+")
    if len(evidence) < 3:
        return finding.line if finding.line in lines and evidence and evidence in _squash(
            lines[finding.line]
        ) else None

    def matches(text: str) -> bool:
        text = _squash(text)
        return evidence in text or (len(text) >= 8 and text in evidence)

    if finding.line in lines and matches(lines[finding.line]):
        return finding.line
    found = [number for number, text in lines.items() if matches(text)]
    return min(found, key=lambda n: abs(n - finding.line)) if found else None


def threshold(category: str) -> float:
    return getattr(settings, f"confidence_{category}", 0.6)


def is_same_issue(a: Finding, b: Finding) -> bool:
    if a.file != b.file:
        return False
    score = similarity(words(a.message), words(b.message))
    distance = abs(a.line - b.line)
    if distance == 0:
        return score >= 0.2 or a.category == b.category
    # One slow statement often spans lines and gets a comment on each of them.
    if distance <= 2 and a.category == b.category == "performance":
        return True
    return distance <= 3 and score >= 0.5


def already_commented(finding: Finding, comments: list[dict]) -> bool:
    text = words(finding.message)
    for comment in comments:
        if comment.get("path") != finding.file:
            continue
        raw = comment.get("body") or ""
        # Our own comment on this very line, whatever the words. GitHub clears
        # the line once the code changes, so a new problem there still counts.
        if (
            AI_REVIEW_MARKER in raw
            and f"· {finding.category}**" in raw
            and comment.get("line") == finding.line
        ):
            return True
        body = words(raw)
        # The line is null once a comment is outdated.
        line = comment.get("line") or comment.get("original_line")
        near = line is not None and abs(line - finding.line) <= 3
        # Very short comments ("fix this") would match anything.
        if len(body) >= 4 and overlap(text, body) >= (0.5 if near else 0.8):
            return True
    return False


def added_lines(hunks: list[Hunk]) -> dict[str, dict[int, str]]:
    result: dict[str, dict[int, str]] = {}
    for hunk in hunks:
        for line in hunk.lines:
            if line.kind == "+":
                result.setdefault(hunk.path, {})[line.new] = line.text
    return result


def filter_findings(
    findings: list[Finding],
    hunks: list[Hunk],
    comments: list[dict],
    strict: bool = True,
) -> tuple[list[Finding], Counter]:
    """Returns the findings to post and a count of dropped ones by
    (category, reason). With strict=False only the checks GitHub itself needs
    are made; the evaluation uses that as its "no filter" baseline."""
    added = added_lines(hunks)
    dropped: Counter = Counter()
    kept: list[Finding] = []

    for finding in sorted(findings, key=lambda f: -f.confidence):
        if strict:
            line = locate(finding, added)
        else:
            line = finding.line if finding.line in added.get(finding.file, {}) else None
        if line is None:
            dropped[finding.category, "not_in_diff"] += 1
            continue
        finding = finding.model_copy(update={"line": line})
        if strict and finding.confidence < threshold(finding.category):
            dropped[finding.category, "low_confidence"] += 1
        elif strict and any(is_same_issue(finding, other) for other in kept):
            dropped[finding.category, "duplicate"] += 1
        elif already_commented(finding, comments):
            dropped[finding.category, "already_commented"] += 1
        else:
            kept.append(finding)

    kept.sort(key=lambda f: (f.file, f.line))
    return kept, dropped
