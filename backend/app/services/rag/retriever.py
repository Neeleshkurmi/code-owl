import asyncio
import re
import time

from app.core import metrics
from app.services.diff_parser import Hunk
from app.services.prompts import estimate_tokens
from app.services.rag.store import CodeStore, StoredChunk

_CALL = re.compile(r"([A-Za-z_$][\w$]*)\s*\(")
_DEFINES = re.compile(
    r"\b(?:def|class|function|interface)\s+([A-Za-z_$][\w$]*)"
    r"|\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[\w$]+\s*=>)"
)
_KEYWORDS = frozenset(
    "if for while switch catch return function def class await yield not and or in "
    "is elif except with print super len str int list dict set tuple range".split()
)

PER_SYMBOL = 3
# A name defined in this many places ("get", "run") says nothing about which
# one is meant.
AMBIGUOUS = 4
MAX_SYMBOLS = 25
MAX_CHUNK_LINES = 60


def defined_names(hunks: list[Hunk]) -> list[str]:
    names = [
        first or second
        for hunk in hunks
        for line in hunk.lines
        if line.kind != " "
        for first, second in _DEFINES.findall(line.text)
    ]
    return list(dict.fromkeys(names))


def called_names(hunks: list[Hunk]) -> list[str]:
    names = [
        name
        for hunk in hunks
        for line in hunk.lines
        if line.kind == "+"
        for name in _CALL.findall(line.text)
        if name not in _KEYWORDS
    ]
    return list(dict.fromkeys(names))


class CodebaseContext:
    def __init__(self, store: CodeStore, repo_id: int):
        self.store = store
        self.repo_id = repo_id

    async def context_for(self, hunks: list[Hunk], budget: int) -> str:
        started = time.perf_counter()
        sections = await asyncio.to_thread(self.find, hunks)
        metrics.rag_seconds.labels("retrieve").observe(time.perf_counter() - started)
        return self._render(sections, budget)

    def find(self, hunks: list[Hunk]) -> list[tuple[str, StoredChunk]]:
        """Most useful first. Exact name matches come before similar code."""
        by_path: dict[str, set[int]] = {}
        for hunk in hunks:
            by_path.setdefault(hunk.path, set()).update(hunk.old_touched)

        edited: list[StoredChunk] = []
        for path, lines in by_path.items():
            edited.extend(self.store.at_lines(self.repo_id, path, lines))
        seen = {chunk.key for chunk in edited}
        found: list[tuple[str, StoredChunk]] = []

        def add(label: str, chunks: list[StoredChunk]) -> None:
            for chunk in chunks:
                if chunk.key not in seen:
                    seen.add(chunk.key)
                    found.append((label, chunk))

        changed = defined_names(hunks)
        # A changed class is not enough reason to list every user of the class
        # when one method changed, so methods and functions go first.
        changed += [c.name.rsplit(".", 1)[-1] for c in sorted(edited, key=lambda c: c.end - c.start)]
        new_names = set(changed)

        callers, definitions = [], []
        for name in list(dict.fromkeys(changed))[:MAX_SYMBOLS]:
            callers.append((name, self.store.callers(self.repo_id, name, PER_SYMBOL)))
        for name in called_names(hunks)[:MAX_SYMBOLS]:
            if name in new_names:
                continue
            chunks = self.store.definitions(self.repo_id, name, AMBIGUOUS)
            if len(chunks) < AMBIGUOUS:
                definitions.append((name, chunks))

        # Alternate, so neither kind can use up the whole budget.
        for index in range(max(len(callers), len(definitions))):
            if index < len(callers):
                name, chunks = callers[index]
                add(f"calls {name}", chunks)
            if index < len(definitions):
                name, chunks = definitions[index]
                add(f"definition of {name}", chunks)

        added = "\n".join(l.text for h in hunks for l in h.lines if l.kind == "+")
        if added.strip():
            add("similar code", self.store.similar(self.repo_id, added, 3))
        return found

    @staticmethod
    def _render(sections: list[tuple[str, StoredChunk]], budget: int) -> str:
        out: list[str] = []
        used = 0
        for label, chunk in sections:
            lines = chunk.text.split("\n")
            if len(lines) > MAX_CHUNK_LINES:
                lines = [*lines[:MAX_CHUNK_LINES], "..."]
            text = f"# {chunk.path}:{chunk.start} ({label})\n" + "\n".join(lines)
            cost = estimate_tokens(text) + 1
            if used + cost > budget:
                continue  # A shorter one further down may still fit.
            out.append(text)
            used += cost
        return "\n\n".join(out)
