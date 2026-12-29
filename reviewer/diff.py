"""Deterministic unified-diff parsing.

The parser gives every line a new-file line number. That serves two
purposes: the model is shown the diff with line numbers (so it can cite
locations instead of guessing), and the pipeline can check that a cited
location is real.

Real-world diffs (and the sample one) often carry hunk headers whose counts
do not match the body, so the parser trusts the body and records a warning.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def split_lines(text: str) -> list[str]:
    """Split on newlines only, the way git and editors number lines.

    str.splitlines() also breaks on form feed, \x1c-\x1e, \x85, \u2028 and
    \u2029. A source file with a form feed (a page break, common in older
    Python and C code) would gain a line and shift every number after it,
    breaking citations and evidence checks.
    """
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # a trailing newline ends the last line; it doesn't start a new one
    return [l[:-1] if l.endswith("\r") else l for l in lines]


@dataclass
class DiffLine:
    kind: str  # "+", "-", " "
    text: str
    old_no: int | None
    new_no: int | None


@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    header: str
    lines: list[DiffLine] = field(default_factory=list)


@dataclass
class FileDiff:
    old_path: str | None
    new_path: str | None
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or "?"

    def added_lines(self) -> dict[int, str]:
        return {l.new_no: l.text for h in self.hunks for l in h.lines if l.kind == "+" and l.new_no}

    def visible_new_lines(self) -> set[int]:
        """New-side lines that appear in the diff (added or context): commentable lines."""
        return {l.new_no for h in self.hunks for l in h.lines if l.kind != "-" and l.new_no}


@dataclass
class ParsedDiff:
    files: list[FileDiff]
    warnings: list[str]

    def file(self, path: str) -> FileDiff | None:
        return next((f for f in self.files if f.path == path), None)

    def touches(self, path: str, start: int, end: int) -> bool:
        f = self.file(path)
        return bool(f) and any(start <= n <= end for n in f.visible_new_lines())

    def annotated(self) -> str:
        """The diff with new-side line numbers in a gutter, for the model to cite."""
        out: list[str] = []
        for f in self.files:
            out.append(f"=== {f.path} ===")
            for h in f.hunks:
                out.append(f"@@ {h.header.strip()}")
                for l in h.lines:
                    gutter = f"{l.new_no:>5}" if l.new_no else "     "
                    out.append(f"{gutter} {l.kind} {l.text}")
        return "\n".join(out)


def _strip_prefix(p: str) -> str | None:
    p = p.strip()
    if p == "/dev/null":
        return None
    return p[2:] if p[:2] in ("a/", "b/") else p


def parse_diff(text: str) -> ParsedDiff:
    files: list[FileDiff] = []
    warnings: list[str] = []
    cur: FileDiff | None = None
    hunk: Hunk | None = None
    old_no = new_no = 0

    def close_hunk() -> None:
        if hunk is None or cur is None:
            return
        n_old = sum(1 for l in hunk.lines if l.kind != "+")
        n_new = sum(1 for l in hunk.lines if l.kind != "-")
        if (n_old, n_new) != (hunk.old_len, hunk.new_len):
            warnings.append(
                f"{cur.path}: hunk @@ -{hunk.old_start},{hunk.old_len} +{hunk.new_start},{hunk.new_len} @@ "
                f"has {n_old}/{n_new} old/new lines in its body; diff may be truncated or hand-edited"
            )

    lines = split_lines(text)
    for i, raw in enumerate(lines):
        if raw.startswith("diff --git "):
            close_hunk()
            hunk = None
            cur = FileDiff(None, None)
            files.append(cur)
            continue
        # A file header is "--- x" immediately followed by "+++ y". Checking the
        # pair (not just the prefix) keeps a removed line like "-- note" safe.
        if raw.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            close_hunk()
            hunk = None
            if cur is None or cur.hunks:
                cur = FileDiff(None, None)
                files.append(cur)
            cur.old_path = _strip_prefix(raw[4:])
            cur.new_path = _strip_prefix(lines[i + 1][4:])
            continue
        if raw.startswith("+++ ") and hunk is None:
            continue
        m = HUNK_RE.match(raw)
        if m and cur is not None:
            close_hunk()
            o, ol, n, nl, header = m.groups()
            hunk = Hunk(int(o), int(ol or 1), int(n), int(nl or 1), header)
            cur.hunks.append(hunk)
            old_no, new_no = int(o), int(n)
            continue
        if hunk is None:
            continue  # index lines, mode lines, etc.
        if raw.startswith("\\"):
            continue  # "\ No newline at end of file"
        kind = raw[:1] if raw[:1] in "+- " else " "
        body = raw[1:] if raw[:1] in "+- " else raw
        if kind == "+":
            hunk.lines.append(DiffLine("+", body, None, new_no))
            new_no += 1
        elif kind == "-":
            hunk.lines.append(DiffLine("-", body, old_no, None))
            old_no += 1
        else:
            hunk.lines.append(DiffLine(" ", body, old_no, new_no))
            old_no += 1
            new_no += 1
    close_hunk()

    # Trailing blank "context" lines are usually artefacts of copy/paste.
    for f in files:
        for h in f.hunks:
            while h.lines and h.lines[-1].kind == " " and not h.lines[-1].text.strip():
                h.lines.pop()
    if not files:
        warnings.append("no file sections found; is this a unified diff?")
    return ParsedDiff(files, warnings)
