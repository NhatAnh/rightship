"""Verdict policy: deterministic and in config, never decided by the model.

The model reports issues and the verifier rules on them. Whether those
issues block a merge is a team decision, so it lives here as a small table
a human can read, diff and change. The same findings always produce the
same verdict, and every verdict comes with the reasons that produced it.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field

from .schema import Finding, Verdict, Verification


@dataclass
class Policy:
    # Confirmed (or deterministic) findings at these severities:
    hard_block_on: list[str] = field(default_factory=lambda: ["blocker"])
    soft_block_on: list[str] = field(default_factory=lambda: ["major"])
    # Findings the verifier could not settle at these severities need a human:
    uncertain_soft_block_on: list[str] = field(default_factory=lambda: ["blocker", "major"])
    # A diff-only review can't see callers, so it can't vouch for a change.
    require_repo_context_for_pass: bool = True
    # If any agent failed, the review is incomplete; never report that as a pass.
    incomplete_verdict: str = "soft_block"

    @classmethod
    def load(cls, path: str | None) -> "Policy":
        if not path:
            return cls()
        with open(path, "rb") as f:
            data = tomllib.load(f).get("policy", {})
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown policy keys: {sorted(unknown)}")
        return cls(**data)


_ORDER = {Verdict.PASS: 0, Verdict.SOFT_BLOCK: 1, Verdict.HARD_BLOCK: 2}


def decide(findings: list[Finding], *, policy: Policy, context_mode: str, complete: bool) -> tuple[Verdict, list[str]]:
    verdict = Verdict.PASS
    reasons: list[str] = []

    def raise_to(v: Verdict, why: str) -> None:
        nonlocal verdict
        reasons.append(f"{v.value}: {why}")
        if _ORDER[v] > _ORDER[verdict]:
            verdict = v

    for f in findings:
        if f.human_decision == "rejected":
            continue
        sev = f.severity.value
        settled = f.verification in (Verification.CONFIRMED, Verification.NOT_VERIFIED) or f.human_decision == "accepted"
        label = f"{f.id} [{sev}/{f.verification.value}] {f.title} ({f.file}:{f.start_line})"
        if settled and sev in policy.hard_block_on:
            raise_to(Verdict.HARD_BLOCK, label)
        elif settled and sev in policy.soft_block_on:
            raise_to(Verdict.SOFT_BLOCK, label)
        elif f.verification == Verification.UNCERTAIN and sev in policy.uncertain_soft_block_on:
            raise_to(Verdict.SOFT_BLOCK, f"needs a human ruling: {label}")

    if not complete:
        raise_to(Verdict(policy.incomplete_verdict), "review incomplete: an agent failed (see run.agents)")
    if verdict == Verdict.PASS and context_mode != "repo" and policy.require_repo_context_for_pass:
        raise_to(Verdict.SOFT_BLOCK, "reviewed from the diff alone; callers and tests were not visible")
    if not reasons:
        reasons.append("pass: no blocking findings")
    return verdict, reasons

