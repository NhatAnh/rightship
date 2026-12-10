"""Human-in-the-loop step: the engineer accepts or rejects each finding.

The bot proposes and the engineer decides. Triage writes a new report with
the decisions recorded and the verdict recomputed by the same policy, so
what gets posted or gates CI is what a human signed off. Every rejection
is appended to a feedback log: that is the labelled data for measuring
precision and tuning prompts and policy later.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Callable, TextIO

from .policy import Policy, decide
from .schema import ReviewReport, Severity, Verdict

Ask = Callable[[str], str]


def triage(report: ReviewReport, *, ask: Ask = input, policy: Policy | None = None,
           feedback_path: str | None = None, reviewer: str = "unknown", out: TextIO | None = None) -> ReviewReport:
    policy = policy or Policy()
    out = out or sys.stdout
    log = []
    for f in report.findings:
        if f.human_decision:
            continue
        print(f"\n{f.id} [{f.severity.value}/{f.verification.value}] {f.title}", file=out)
        print(f"  {f.file}:{f.start_line}-{f.end_line}  ({f.source})", file=out)
        print(f"  {f.rationale}", file=out)
        if f.verification_note:
            print(f"  verifier: {f.verification_note}", file=out)
        while True:
            choice = ask("  [a]ccept  [r]eject  [s]everity  [k]eep undecided > ").strip().lower()
            if choice in ("a", "accept"):
                f.human_decision = "accepted"
                break
            if choice in ("r", "reject"):
                reason = ask("  reason (false positive / not worth it / wrong severity / ...) > ").strip()
                f.human_decision = "rejected"
                log.append({"finding": f.to_dict(), "decision": "rejected", "reason": reason})
                break
            if choice in ("s", "severity"):
                new = ask(f"  new severity {[s.value for s in Severity]} > ").strip().lower()
                try:
                    sev = Severity(new)
                except ValueError:
                    print("  unknown severity", file=out)
                    continue
                log.append({"finding": f.to_dict(), "decision": "severity", "reason": f"{f.severity.value}->{new}"})
                f.severity = sev
                continue
            if choice in ("k", "keep", ""):
                break
        if f.human_decision == "accepted":
            log.append({"finding": f.to_dict(), "decision": "accepted", "reason": ""})

    verdict, reasons = decide(report.findings, policy=policy, context_mode=report.context["mode"],
                              complete=report.status == "complete")
    report.verdict, report.verdict_reasons = verdict, reasons
    report.run["triage"] = {"by": reviewer, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    if feedback_path and log:
        with open(feedback_path, "a") as fh:
            for entry in log:
                entry.update(prompt_version=report.run["prompt_version"], model=report.run["reviewer"]["model"])
                fh.write(json.dumps(entry) + "\n")
    print(f"\nVerdict after triage: {verdict.value}", file=out)
    return report


EXIT_CODES = {Verdict.PASS: 0, Verdict.SOFT_BLOCK: 1, Verdict.HARD_BLOCK: 2}
