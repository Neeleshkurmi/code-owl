"""Split source files into functions and classes with tree-sitter."""

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

_LANGUAGES = {
    ".py": ("python", tree_sitter_python.language),
    ".js": ("javascript", tree_sitter_javascript.language),
    ".jsx": ("javascript", tree_sitter_javascript.language),
    ".mjs": ("javascript", tree_sitter_javascript.language),
    ".cjs": ("javascript", tree_sitter_javascript.language),
    ".ts": ("typescript", tree_sitter_typescript.language_typescript),
    ".tsx": ("tsx", tree_sitter_typescript.language_tsx),
}
# Indexed in fixed-size pieces: similarity search only, no callers.
_PLAIN = {
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".c", ".h", ".cc",
    ".cpp", ".hpp", ".swift", ".scala", ".sql", ".sh", ".vue", ".svelte",
}  # fmt: skip
_SKIP_DIRS = {
    "node_modules", "vendor", "dist", "build", "venv", ".venv", "third_party",
    "__pycache__", ".git", ".next", "site-packages",
}  # fmt: skip

_FUNCTIONS = {
    "function_definition", "function_declaration", "method_definition",
    "generator_function_declaration",
}  # fmt: skip
_CLASSES = {
    "class_definition", "class_declaration", "abstract_class_declaration",
    "interface_declaration",
}  # fmt: skip
_CALLS = {"call", "call_expression", "new_expression"}

MAX_FILE_BYTES = 300_000
PLAIN_LINES = 60


@dataclass(frozen=True)
class Chunk:
    path: str
    name: str  # "Cart.total", or "" for code outside any function
    kind: str  # "function", "class", "module" or "text"
    start: int
    end: int
    text: str
    calls: tuple[str, ...]

    @property
    def symbol(self) -> str:
        return self.name.rsplit(".", 1)[-1]

    @property
    def digest(self) -> str:
        # Line numbers are left out: code that only moved keeps its embedding.
        return hashlib.sha256(f"{self.name}\0{self.text}".encode()).hexdigest()


def is_indexable(path: str) -> bool:
    parts = PurePosixPath(path)
    return (
        (parts.suffix in _LANGUAGES or parts.suffix in _PLAIN)
        and not _SKIP_DIRS.intersection(parts.parts)
        and not parts.name.endswith((".min.js", ".d.ts"))
    )


@lru_cache
def _language(suffix: str) -> Language:
    return Language(_LANGUAGES[suffix][1]())


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _definition(node: Node) -> tuple[str, str] | None:
    """(kind, name) when this node defines something."""
    if node.type in _FUNCTIONS:
        return "function", _text(node.child_by_field_name("name"))
    if node.type in _CLASSES:
        return "class", _text(node.child_by_field_name("name"))
    if node.type in ("variable_declarator", "public_field_definition", "field_definition"):
        value = node.child_by_field_name("value")
        if value is not None and value.type in ("arrow_function", "function_expression"):
            name = node.child_by_field_name("name") or node.child_by_field_name("property")
            return "function", _text(name)
    return None


def _called_name(node: Node) -> str:
    target = node.child_by_field_name("function") or node.child_by_field_name("constructor")
    if target is None:
        return ""
    if target.type in ("attribute", "member_expression"):
        target = target.child_by_field_name("attribute") or target.child_by_field_name(
            "property"
        )
    name = _text(target)
    return name if re.fullmatch(r"[\w$]+", name) else ""


def _plain_chunks(path: str, source: str) -> list[Chunk]:
    lines = source.split("\n")
    chunks = []
    for start in range(0, len(lines), PLAIN_LINES):
        text = "\n".join(lines[start : start + PLAIN_LINES])
        if text.strip():
            end = min(start + PLAIN_LINES, len(lines))
            chunks.append(Chunk(path, "", "text", start + 1, end, text, ()))
    return chunks


def chunk_file(path: str, data: bytes) -> list[Chunk]:
    if len(data) > MAX_FILE_BYTES or b"\0" in data[:1024]:
        return []
    source = data.decode("utf-8", "replace")
    suffix = PurePosixPath(path).suffix
    if suffix not in _LANGUAGES:
        return _plain_chunks(path, source)

    encoded = source.encode()
    root = Parser(_language(suffix)).parse(encoded).root_node
    lines = source.split("\n")

    chunks: list[Chunk] = []
    module_calls: list[str] = []
    module_lines = set(range(len(lines)))

    # A stack, not recursion: generated code can nest thousands of levels deep.
    # Each entry carries the names around the node and the calls list to fill.
    stack: list[tuple[Node, tuple[str, ...], list[str]]] = [(root, (), module_calls)]
    pending: list[tuple[Node, str, str, list[str]]] = []
    while stack:
        node, scope, calls = stack.pop()
        defined = _definition(node)
        if defined and defined[1]:
            kind, name = defined
            scope = (*scope, name)
            calls = []
            pending.append((node, kind, ".".join(scope), calls))
            module_lines.difference_update(
                range(node.start_point.row, node.end_point.row + 1)
            )
        elif node.type in _CALLS:
            name = _called_name(node)
            if name:
                calls.append(name)
        for child in reversed(node.children):
            stack.append((child, scope, calls))

    for node, kind, name, calls in pending:
        first, last = node.start_point.row, node.end_point.row
        shown = range(first, last + 1)
        if kind == "class":
            # Methods are chunks of their own, so a class keeps only the rest.
            inside: set[int] = set()
            for other, *_ in pending:
                row, end = other.start_point.row, other.end_point.row
                if other is not node and row > first and end <= last:
                    inside.update(range(row, end + 1))
            shown = [row for row in shown if row not in inside]
        text = "\n".join(lines[row] for row in shown)
        chunks.append(
            Chunk(path, name, kind, first + 1, last + 1, text, tuple(dict.fromkeys(calls)))
        )

    if module_calls:
        text = "\n".join(lines[row] for row in sorted(module_lines) if lines[row].strip())
        chunks.append(
            Chunk(path, "", "module", 1, len(lines), text, tuple(dict.fromkeys(module_calls)))
        )
    return chunks
