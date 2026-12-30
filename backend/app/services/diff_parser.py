import re
from dataclasses import dataclass, field

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


@dataclass(frozen=True)
class DiffLine:
    kind: str  # "+", "-" or " "
    old: int | None
    new: int | None
    text: str


@dataclass
class Hunk:
    path: str
    section: str
    lines: list[DiffLine] = field(default_factory=list)

    @property
    def added(self) -> set[int]:
        return {line.new for line in self.lines if line.kind == "+"}

    @property
    def touched(self) -> set[int]:
        """New-file positions this hunk changes. A pure deletion is recorded at
        the line that now stands where the removed text was."""
        result, position = set(), None
        for line in self.lines:
            if line.kind == "+":
                result.add(line.new)
                position = line.new + 1
            elif line.kind == " ":
                position = line.new + 1
            else:
                result.add(position if position is not None else self._first_new())
        return result

    def _first_new(self) -> int:
        return next((line.new for line in self.lines if line.new is not None), 0)

    @property
    def old_touched(self) -> set[int]:
        """Old-file lines removed, or next to an insertion."""
        result, previous = set(), None
        for line in self.lines:
            if line.kind == "-":
                result.add(line.old)
            elif line.kind == "+" and previous is not None:
                result.add(previous)
            if line.old is not None:
                previous = line.old
        return result

    def render(self) -> str:
        """Every line carries its new-file number, so the model copies it
        instead of counting from the hunk header."""
        out = [f"--- {self.path}" + (f"  ({self.section})" if self.section else "")]
        for line in self.lines:
            number = f"{line.new:>5}" if line.new is not None else "     "
            out.append(f"{number} {line.kind} {line.text}")
        return "\n".join(out)


class DiffParser:
    @staticmethod
    def parse(diff: str) -> list[Hunk]:
        hunks: list[Hunk] = []
        path: str | None = None
        hunk: Hunk | None = None
        old_left = new_left = old_no = new_no = 0

        # Not splitlines(): that also splits on form feeds and other characters
        # that can sit inside a source line.
        for line in diff.split("\n"):
            if hunk is not None and (old_left > 0 or new_left > 0):
                kind, text = line[:1] or " ", line[1:].rstrip("\r")
                if kind == "+":
                    hunk.lines.append(DiffLine("+", None, new_no, text))
                    new_no, new_left = new_no + 1, new_left - 1
                elif kind == "-":
                    hunk.lines.append(DiffLine("-", old_no, None, text))
                    old_no, old_left = old_no + 1, old_left - 1
                elif kind == " ":
                    hunk.lines.append(DiffLine(" ", old_no, new_no, text))
                    old_no, old_left = old_no + 1, old_left - 1
                    new_no, new_left = new_no + 1, new_left - 1
                # Anything else is "\ No newline at end of file".
                continue

            match = HUNK_HEADER.match(line)
            if match and path is not None:
                old_no, new_no = int(match[1]), int(match[3])
                old_left = int(match[2]) if match[2] is not None else 1
                new_left = int(match[4]) if match[4] is not None else 1
                hunk = Hunk(path=path, section=match[5].strip())
                hunks.append(hunk)
            elif line.startswith("diff --git "):
                path = hunk = None
            elif line.startswith("+++ "):
                target = line[4:].rstrip("\t\r")
                if target.startswith('"') and target.endswith('"'):
                    target = DiffParser._unquote(target[1:-1])
                # A deleted file has no new side to comment on.
                path = target[2:] if target.startswith("b/") else None
        return hunks

    @staticmethod
    def _unquote(text: str) -> str:
        raw = re.sub(
            rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), text.encode()
        )
        return raw.replace(b'\\"', b'"').replace(b"\\\\", b"\\").decode("utf-8", "replace")

    @staticmethod
    def get_changed_lines(diff: str) -> dict[str, set[int]]:
        changed: dict[str, set[int]] = {}
        for hunk in DiffParser.parse(diff):
            changed.setdefault(hunk.path, set()).update(hunk.added)
        return changed
