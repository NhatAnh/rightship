"""Command line.

    python -m reviewer review DIFF [--repo PATH] [--out report.json] [--format md|json]
    python -m reviewer triage report.json [--out triaged.json]
    python -m reviewer render report.json

Exit codes are the verdict, so CI can gate on them:
0 pass · 1 soft block · 2 hard block · 3 the review could not be completed
(model provider down or out of quota, bad input, ...). An incomplete review
exits 3 rather than 1 so an orchestrator can tell "a human must look at
these findings" from "retry later or page someone". The one exception: if
what did run already found a hard block, it exits 2. The JSON report is
written either way, and its verdict is never "pass" when incomplete.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .llm import ProviderError, make_provider
from .pipeline import ReviewConfig, review
from .policy import Policy
from .prompts import LENSES
from .render import to_markdown
from .schema import ReviewReport, Verdict
from .triage import EXIT_CODES, triage

TOOL_ERROR = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="reviewer", description="Agentic PR reviewer with structured verdicts.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("review", help="review a diff")
    r.add_argument("diff", help="unified diff file, or - for stdin")
    r.add_argument("--repo", help="checkout of the PR head (strongly recommended; without it the review is diff-only)")
    r.add_argument("--provider", help="model provider (env REVIEWER_PROVIDER; this build ships: mock)")
    r.add_argument("--model", help="reviewer model (env REVIEWER_MODEL)")
    r.add_argument("--verifier-provider", help="defaults to --provider")
    r.add_argument("--verifier-model", help="verifier model (env REVIEWER_VERIFIER_MODEL); a different model gives a more independent check")
    r.add_argument("--mock-script", help="responder script for --provider mock")
    r.add_argument("--lenses", default=",".join(LENSES), help=f"comma-separated, from: {', '.join(LENSES)}")
    r.add_argument("--no-verify", action="store_true", help="skip the adversarial verifier (findings become 'uncertain')")
    r.add_argument("--policy", help="TOML file with a [policy] table")
    r.add_argument("--max-turns", type=int, default=15)
    r.add_argument("--out", help="write the JSON report here")
    r.add_argument("--format", choices=["md", "json"], default="md", help="what to print to stdout")

    t = sub.add_parser("triage", help="accept/reject findings in a report")
    t.add_argument("report")
    t.add_argument("--out", help="default: overwrite the input report")
    t.add_argument("--policy")
    t.add_argument("--feedback", default="review_feedback.jsonl")
    t.add_argument("--by", default=os.environ.get("USER", "unknown"))

    v = sub.add_parser("render", help="print a report as markdown")
    v.add_argument("report")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "review":
            return _review(a)
        if a.cmd == "triage":
            with open(a.report) as fh:
                rep = ReviewReport.from_dict(json.load(fh))
            rep = triage(rep, policy=Policy.load(a.policy), feedback_path=a.feedback, reviewer=a.by)
            _write(a.out or a.report, rep)
            return EXIT_CODES[rep.verdict]
        if a.cmd == "render":
            with open(a.report) as fh:
                print(to_markdown(ReviewReport.from_dict(json.load(fh))))
            return 0
    except (ProviderError, OSError, ValueError) as e:
        print(f"reviewer: {e}", file=sys.stderr)
        return TOOL_ERROR
    return TOOL_ERROR


def _review(a: argparse.Namespace) -> int:
    diff_text = sys.stdin.read() if a.diff == "-" else open(a.diff).read()
    if not diff_text.strip():
        raise ValueError("diff is empty")
    lenses = [x.strip() for x in a.lenses.split(",") if x.strip()]
    bad = set(lenses) - set(LENSES)
    if bad:
        raise ValueError(f"unknown lenses {sorted(bad)}")
    reviewer = make_provider(a.provider, a.model, a.mock_script)
    verifier = None
    if not a.no_verify:
        verifier = make_provider(a.verifier_provider or a.provider,
                                 a.verifier_model or os.environ.get("REVIEWER_VERIFIER_MODEL") or a.model,
                                 a.mock_script)
    if not a.repo:
        print("reviewer: no --repo given; reviewing from the diff alone (cannot PASS under the default policy)",
              file=sys.stderr)
    cfg = ReviewConfig(lenses=lenses, verify=not a.no_verify, max_turns=a.max_turns, policy=Policy.load(a.policy))
    rep = review(diff_text, repo=a.repo, reviewer=reviewer, verifier=verifier, config=cfg)
    if a.out:
        _write(a.out, rep)
    print(json.dumps(rep.to_dict(), indent=2) if a.format == "json" else to_markdown(rep))
    for e in rep.run.get("errors", []):
        print(f"reviewer: {e['agent']} failed ({e['kind']}): {e['message']}", file=sys.stderr)
    if rep.status != "complete" and rep.verdict != Verdict.HARD_BLOCK:
        return TOOL_ERROR
    return EXIT_CODES[rep.verdict]


def _write(path: str, rep: ReviewReport) -> None:
    with open(path, "w") as fh:
        json.dump(rep.to_dict(), fh, indent=2)
        fh.write("\n")
