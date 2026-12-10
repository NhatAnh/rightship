"""Repository context: what a diff-only review cannot see.

Two layers:

1. `build_context_pack` (deterministic). Before any model runs, gather the
   full post-change contents of every changed file, the call sites of every
   symbol the diff touches, and tests that mention those symbols. This is
   the minimum: even an agent that never calls a tool reviews with this.

2. `RepoTools` (agent-driven). Read-only, sandboxed tools the reviewer and
   verifier can call to follow leads the pack did not anticipate.

Plus `check_repo_matches_diff`: if the checkout is not the PR head, every
line number is suspect, so we detect that instead of trusting it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .diff import ParsedDiff

MAX_FILE_BYTES = 200_000
MAX_SEARCH_HITS = 40
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".mypy_cache"}

DEF_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)")


class SandboxError(Exception):
    pass


class RepoTools:
    """Read-only view of a repo checkout. Paths outside the root are refused."""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise SandboxError(f"repo root {self.root} is not a directory")

    def _resolve(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise SandboxError(f"path '{rel}' is outside the repository")
        return p

    def exists(self, rel: str) -> bool:
        try:
            return self._resolve(rel).is_file()
        except SandboxError:
            return False

    def lines(self, rel: str) -> list[str]:
        p = self._resolve(rel)
        if not p.is_file():
            raise SandboxError(f"no such file: {rel}")
        if p.stat().st_size > MAX_FILE_BYTES:
            raise SandboxError(f"{rel} is larger than {MAX_FILE_BYTES} bytes")
        return p.read_text(encoding="utf-8", errors="replace").splitlines()

    def _iter_files(self, under: str = ".") -> Any:
        base = self._resolve(under)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if p.stat().st_size <= MAX_FILE_BYTES:
                    yield p

    # ---- tools exposed to agents --------------------------------------

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        lines = self.lines(path)
        start = max(1, start_line)
        end = min(len(lines), end_line or len(lines))
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
        return f"{path} (lines {start}-{end} of {len(lines)})\n{body}"

    def search(self, pattern: str, path: str = ".") -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            raise SandboxError(f"bad regex: {e}") from e
        hits: list[str] = []
        for p in self._iter_files(path):
            try:
                text = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{p.relative_to(self.root)}:{n}: {line.strip()}")
                    if len(hits) >= MAX_SEARCH_HITS:
                        return "\n".join(hits) + f"\n... truncated at {MAX_SEARCH_HITS} hits"
        return "\n".join(hits) or "no matches"

    def list_dir(self, path: str = ".") -> str:
        p = self._resolve(path)
        if not p.is_dir():
            raise SandboxError(f"not a directory: {path}")
        entries = sorted(e.name + ("/" if e.is_dir() else "") for e in p.iterdir() if e.name not in SKIP_DIRS)
        return "\n".join(entries) or "(empty)"

    def call(self, name: str, args: dict[str, Any]) -> str:
        if name == "read_file":
            return self.read_file(str(args["path"]), int(args.get("start_line", 1)), args.get("end_line"))
        if name == "search":
            return self.search(str(args["pattern"]), str(args.get("path", ".")))
        if name == "list_dir":
            return self.list_dir(str(args.get("path", ".")))
        raise SandboxError(f"unknown tool {name}")


TOOL_SPECS = [
    {
        "name": "read_file",
        "description": "Read a file from the PR-head checkout, with line numbers. Use it to see code around a change, callers, or tests.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repo root."},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search",
        "description": "Regex search over the repo; returns path:line: text. Use it to find callers, other implementations, config and tests.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python regular expression."},
                "path": {"type": "string", "description": "Directory to search under. Default: repo root."},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_dir",
        "description": "List a directory of the repo.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": [],
            "additionalProperties": False,
        },
    },
]


@dataclass
class ContextPack:
    mode: str  # "repo" or "diff_only"
    annotated_diff: str
    changed_files: dict[str, str] = field(default_factory=dict)
    touched_symbols: list[str] = field(default_factory=list)
    usages: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def coverage(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "changed_files_loaded": sorted(self.changed_files),
            "touched_symbols": self.touched_symbols,
            "symbols_with_usages": sorted(k for k, v in self.usages.items() if v != "no matches"),
            "warnings": self.warnings,
        }

    def render(self) -> str:
        parts = ["<diff>", self.annotated_diff, "</diff>"]
        if self.mode == "diff_only":
            parts.append(
                "<context_note>No repository checkout was supplied. You see only the diff. "
                "Say so in a finding's rationale where the answer depends on code you cannot see.</context_note>"
            )
            return "\n".join(parts)
        for path, body in self.changed_files.items():
            parts += [f'<file path="{path}" state="after-change">', body, "</file>"]
        for sym, hits in self.usages.items():
            parts += [f'<usages symbol="{sym}">', hits, "</usages>"]
        return "\n".join(parts)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def touched_symbols(diff: ParsedDiff, tools: RepoTools | None) -> list[str]:
    """Functions/classes whose bodies the diff changes.

    Found from the checked-out file (the nearest def/class above each changed
    line with a smaller indent), not from hunk headers, which git fills in
    heuristically. Without a checkout, fall back to defs on added lines.
    """
    found: list[str] = []

    def add(name: str | None) -> None:
        if name and name not in found:
            found.append(name)

    for f in diff.files:
        added = f.added_lines()
        src = tools.lines(f.path) if tools and tools.exists(f.path) else None
        for n in sorted(added):
            if src is None or n > len(src):
                m = DEF_RE.match(added[n])
                add(m.group(1) if m else None)
                continue
            m = DEF_RE.match(src[n - 1])
            if m:
                add(m.group(1))
                continue
            indent = _indent(src[n - 1]) if src[n - 1].strip() else 10**6
            for i in range(n - 2, -1, -1):
                m = DEF_RE.match(src[i])
                if m and _indent(src[i]) < indent:
                    add(m.group(1))
                    break
    return found


def check_repo_matches_diff(diff: ParsedDiff, tools: RepoTools) -> list[str]:
    problems = []
    for f in diff.files:
        if f.new_path is None:
            continue
        if not tools.exists(f.path):
            problems.append(f"{f.path}: changed in diff but missing from checkout")
            continue
        src = tools.lines(f.path)
        for n, text in f.added_lines().items():
            if n > len(src) or src[n - 1].rstrip() != text.rstrip():
                problems.append(f"{f.path}:{n}: checkout does not match diff; is this the PR head?")
                break
    return problems


def build_context_pack(diff: ParsedDiff, repo: str | None) -> tuple[ContextPack, RepoTools | None]:
    if not repo:
        pack = ContextPack("diff_only", diff.annotated(), warnings=list(diff.warnings))
        pack.touched_symbols = touched_symbols(diff, None)
        return pack, None
    tools = RepoTools(repo)
    pack = ContextPack("repo", diff.annotated(), warnings=list(diff.warnings))
    pack.warnings += check_repo_matches_diff(diff, tools)
    for f in diff.files:
        if tools.exists(f.path):
            pack.changed_files[f.path] = tools.read_file(f.path)
    pack.touched_symbols = touched_symbols(diff, tools)
    for sym in pack.touched_symbols:
        pack.usages[sym] = tools.search(rf"\b{re.escape(sym)}\b")
    return pack, tools
