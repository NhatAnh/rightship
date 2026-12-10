"""Static analysis on added lines.

STAND-IN: three regexes, enough to show where static analysis sits in the
pipeline and how its findings merge with the model's. The real version runs
independent analysers here: ruff, mypy/pyright, bandit, semgrep and gitleaks.
It reports only issues new in this PR (base vs head), and passes the tool
output to the reviewer lenses as context too.

Static findings cost nothing, never hallucinate and give the same answer
every time, so they skip the verifier and count as settled in the policy.
They run on added lines only: we review the change, not the repo.
"""

from __future__ import annotations

import re

from .diff import ParsedDiff
from .schema import Category, Evidence, Finding, Severity

SECRET_RE = re.compile(
    r"""(?i)\b(api[_-]?key|secret|password|passwd|token|access[_-]?key)\b\s*[:=]\s*["'][^"']{6,}["']"""
)
DANGEROUS_RE = re.compile(r"\b(eval|exec)\s*\(|pickle\.loads?\s*\(|shell\s*=\s*True|yaml\.load\s*\((?!.*Loader)")
BROAD_EXCEPT_RE = re.compile(r"^\s*except(\s+(Exception|BaseException))?\s*(as\s+\w+)?\s*:\s*$")


def run_static_checks(diff: ParsedDiff) -> list[Finding]:
    findings: list[Finding] = []
    for f in diff.files:
        added = f.added_lines()
        for n in sorted(added):
            text = added[n]
            if SECRET_RE.search(text):
                findings.append(_finding(
                    "static:hardcoded-secret", "Hard-coded credential", Category.SECURITY, Severity.BLOCKER,
                    f.path, n, n, text,
                    "A literal credential is being committed. It will live in git history even if removed later.",
                    "Load it from the environment or a secret manager, and rotate the exposed value.",
                ))
            if DANGEROUS_RE.search(text):
                findings.append(_finding(
                    "static:dangerous-call", "Dangerous dynamic execution / deserialisation", Category.SECURITY,
                    Severity.MAJOR, f.path, n, n, text,
                    "eval/exec, pickle, unsafe yaml.load and shell=True execute attacker-controlled input if it ever reaches them.",
                    "Use a safe alternative (ast.literal_eval, json, yaml.safe_load, argument lists).",
                ))
            if BROAD_EXCEPT_RE.match(text):
                nxt = added.get(n + 1, "").strip()
                if nxt in ("pass", "...", "continue"):
                    findings.append(_finding(
                        "static:swallowed-exception", "Exception swallowed silently", Category.RELIABILITY,
                        Severity.MAJOR, f.path, n, n + 1, text,
                        "A broad except with an empty body hides every failure in the try block, including bugs, "
                        "so the code carries on in a wrong state with no log or metric.",
                        "Catch the specific exception you expect, and log or re-raise everything else.",
                    ))
    return findings


def _finding(source, title, category, severity, path, start, end, quote, rationale, suggestion) -> Finding:
    return Finding(
        id="", title=title, category=category, severity=severity, file=path,
        start_line=start, end_line=end, rationale=rationale, suggestion=suggestion,
        confidence=1.0, source=source,
        evidence=[Evidence(path, start, quote.strip(), verified=True)],
    )
