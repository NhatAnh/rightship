"""The review pipeline.

    diff ─► parse ─► context pack ─┬─► static analysis ─────────────┐
                                   └─► reviewer lenses (parallel) ──┤
                                                                     ▼
                     deterministic gate: location real? quotes match code?
                                                                     ▼
                                         dedupe ─► adversarial verifier
                                                                     ▼
                                   policy (config) ─► verdict + reasons
                                                                     ▼
                               report.json ─► human triage ─► post / CI gate

AI is used where judgement is needed: finding issues, and trying to knock
them down. Code does everything that can be checked: parsing, locating,
validating evidence, deduping, deciding the verdict.
"""

from __future__ import annotations

import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .agents import AgentFailure, AgentRun, findings_block, run_agent
from .context import ContextPack, RepoTools, build_context_pack
from .diff import ParsedDiff, parse_diff
from .llm import Provider
from .policy import Policy, decide
from .prompts import LENSES, PROMPT_VERSION, reviewer_system, verifier_system
from .schema import (
    SEVERITY_RANK, SUBMIT_REVIEW_SCHEMA, SUBMIT_VERIFICATION_SCHEMA, Category, DroppedFinding,
    Evidence, Finding, ReviewReport, Severity, Verification,
)
from .static_checks import run_static_checks


@dataclass
class ReviewConfig:
    lenses: list[str] = field(default_factory=lambda: list(LENSES))
    verify: bool = True
    max_turns: int = 15
    policy: Policy = field(default_factory=Policy)


def review(diff_text: str, *, repo: str | None, reviewer: Provider, verifier: Provider | None,
           config: ReviewConfig | None = None) -> ReviewReport:
    config = config or ReviewConfig()
    started = datetime.now(timezone.utc)
    diff = parse_diff(diff_text)
    pack, tools = build_context_pack(diff, repo)
    runs: list[AgentRun] = []
    complete = True
    dropped: list[DroppedFinding] = []
    errors: list[dict[str, str]] = []

    def failed(e: AgentFailure, agent: str, provider: Provider) -> None:
        nonlocal complete
        complete = False
        run = e.run or AgentRun(agent, provider.model, error=str(e), error_kind=e.kind)
        runs.append(run)
        errors.append({"agent": agent, "kind": e.kind, "message": str(e)})

    if not diff.files:
        complete = False
        errors.append({"agent": "parser", "kind": "input", "message": "; ".join(diff.warnings)})

    # 1. Deterministic checks.
    static = run_static_checks(diff)

    # 2. Reviewer lenses, in parallel. One lens failing doesn't sink the others,
    #    but it does mark the review incomplete.
    candidates: list[Finding] = []
    with ThreadPoolExecutor(max_workers=max(1, len(config.lenses))) as pool:
        futures = {
            lens: pool.submit(
                run_agent,
                provider=reviewer, agent=f"reviewer:{lens}", system=reviewer_system(lens),
                user=pack.render(), repo=tools, submit_name="submit_review",
                submit_description="Submit your findings. Call exactly once, at the end.",
                submit_schema=SUBMIT_REVIEW_SCHEMA, max_turns=config.max_turns,
            )
            for lens in config.lenses
        } if diff.files else {}
        for lens, fut in futures.items():
            try:
                payload, run = fut.result()
            except AgentFailure as e:
                failed(e, f"reviewer:{lens}", reviewer)
                continue
            runs.append(run)
            for raw in payload["findings"]:
                f, why = _gate(raw, f"llm:{lens}", diff, pack, tools)
                if f:
                    candidates.append(f)
                else:
                    dropped.append(DroppedFinding(raw.get("title", "?"), f"llm:{lens}", why, raw))

    # 3. Merge duplicates (across lenses, and LLM findings that restate a static one).
    findings = _dedupe(static + candidates)
    findings.sort(key=lambda f: (-SEVERITY_RANK[f.severity], f.file, f.start_line))
    for i, f in enumerate(findings, 1):
        f.id = f"F{i}"

    # 4. Adversarial verification of everything the model produced.
    # If the reviewer's provider is unusable (quota, auth), don't spend another
    # doomed call on the verifier when it runs on the same provider and model.
    to_verify = [f for f in findings if "llm:" in f.source]
    reviewer_dead = any(e["kind"] == "fatal" for e in errors)
    same_backend = verifier is not None and (verifier.name, verifier.model) == (reviewer.name, reviewer.model)
    skip_note = ""
    if not (config.verify and verifier):
        skip_note = "verification disabled"
    elif reviewer_dead and same_backend:
        skip_note = "verifier skipped: model provider unavailable (see run.errors)"
        complete = False
    if to_verify and not skip_note:
        try:
            _verify(to_verify, verifier, pack, tools, diff, runs, config)
        except AgentFailure as e:
            failed(e, "verifier", verifier)
            skip_note = "verifier failed; not checked"
    if skip_note:
        for f in to_verify:
            if f.verification == Verification.NOT_VERIFIED:
                f.verification = Verification.UNCERTAIN
                f.verification_note = skip_note

    # Refuted LLM findings are dismissed. A static finding merged into one keeps
    # standing on its own: the regex match doesn't depend on the model's story.
    kept, dismissed = [], []
    for f in findings:
        if f.verification == Verification.REFUTED:
            if "static:" in f.source:
                f.source = "+".join(s for s in f.source.split("+") if s.startswith("static:"))
                f.verification = Verification.NOT_VERIFIED
                kept.append(f)
            else:
                dismissed.append(f)
        else:
            kept.append(f)
    kept.sort(key=lambda f: (-SEVERITY_RANK[f.severity], f.file, f.start_line))

    verdict, reasons = decide(kept, policy=config.policy, context_mode=pack.mode, complete=complete)
    return ReviewReport(
        verdict=verdict,
        status="complete" if complete else "incomplete",
        summary=_summary(kept, dismissed, dropped, pack, errors),
        verdict_reasons=reasons,
        findings=kept,
        dismissed=dismissed,
        dropped=dropped,
        context=pack.coverage(),
        run={
            "started_at": started.isoformat(timespec="seconds"),
            "diff_sha256": hashlib.sha256(diff_text.encode()).hexdigest()[:16],
            "prompt_version": PROMPT_VERSION,
            "reviewer": {"provider": reviewer.name, "model": reviewer.model},
            "verifier": {"provider": verifier.name, "model": verifier.model} if verifier else None,
            "policy": config.policy.__dict__,
            "agents": [r.to_dict() for r in runs],
            "errors": errors,
        },
    )


# ---------------------------------------------------------------------------
# Deterministic gate
# ---------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _check_evidence(ev: Evidence, diff: ParsedDiff, tools: RepoTools | None, window: int = 2) -> bool:
    """A quote counts only if it appears at (or within `window` lines of) the cited
    line. Multi-line quotes are matched against the window joined together."""
    q = _norm(ev.quote)
    if len(q) < 3:
        return False
    if tools and tools.exists(ev.file):
        src = tools.lines(ev.file)
        lo, hi = max(1, ev.line - window), min(len(src), ev.line + window)
        return lo <= hi and q in _norm(" ".join(src[lo - 1:hi]))
    f = diff.file(ev.file)
    if not f:
        return False
    visible = {l.new_no: l.text for h in f.hunks for l in h.lines if l.new_no}
    near = [visible[n] for n in range(ev.line - window, ev.line + window + 1) if n in visible]
    return q in _norm(" ".join(near))


def _gate(raw: dict[str, Any], source: str, diff: ParsedDiff, pack: ContextPack,
          tools: RepoTools | None) -> tuple[Finding | None, str]:
    path, start, end = raw["file"], raw["start_line"], raw["end_line"]
    if end < start:
        start, end = end, start
    if tools:
        if not tools.exists(path):
            return None, f"cited file '{path}' does not exist in the repository"
        n_lines = len(tools.lines(path))
        if start > n_lines:
            return None, f"cited line {start} is past the end of {path} ({n_lines} lines)"
        end = min(end, n_lines)
    elif not diff.touches(path, start, end):
        return None, "diff-only mode: cited location is not in the diff"
    evidence = [Evidence(e["file"], e["line"], e["quote"]) for e in raw["evidence"]]
    for ev in evidence:
        ev.verified = _check_evidence(ev, diff, tools)
    if not any(ev.verified for ev in evidence):
        return None, "no evidence quote matches the code at the cited line"
    return Finding(
        id="", title=raw["title"], category=Category(raw["category"]), severity=Severity(raw["severity"]),
        file=path, start_line=start, end_line=end, rationale=raw["rationale"], suggestion=raw["suggestion"],
        confidence=float(raw["confidence"]), source=source, evidence=evidence,
        in_diff=diff.touches(path, start, end),
    ), ""


def _overlaps(a: Finding, b: Finding) -> bool:
    return a.file == b.file and a.start_line <= b.end_line + 1 and b.start_line <= a.end_line + 1


def _dedupe(findings: list[Finding]) -> list[Finding]:
    out: list[Finding] = []
    for f in findings:
        twin = next((o for o in out if _overlaps(o, f) and o.category == f.category), None)
        if not twin:
            out.append(f)
            continue
        # Keep the richer (LLM) explanation, the higher severity, all sources and evidence.
        primary, other = (f, twin) if "llm:" in f.source and "llm:" not in twin.source else (twin, f)
        primary.severity = max(primary.severity, other.severity, key=lambda s: SEVERITY_RANK[s])
        primary.source = "+".join(dict.fromkeys(primary.source.split("+") + other.source.split("+")))
        primary.evidence += [e for e in other.evidence if e not in primary.evidence]
        primary.start_line = min(primary.start_line, other.start_line)
        primary.end_line = max(primary.end_line, other.end_line)
        primary.confidence = max(primary.confidence, other.confidence)
        out[out.index(twin)] = primary
    return out


# ---------------------------------------------------------------------------
# Adversarial verification
# ---------------------------------------------------------------------------

def _verify(findings: list[Finding], verifier: Provider, pack: ContextPack, tools: RepoTools | None,
            diff: ParsedDiff, runs: list[AgentRun], config: ReviewConfig) -> None:
    # The verifier sees claims and evidence, but not the reviewer's confidence:
    # it should weigh the code, not how sure the reviewer sounded.
    claims = [{
        "finding_id": f.id, "title": f.title, "category": f.category.value, "severity": f.severity.value,
        "file": f.file, "start_line": f.start_line, "end_line": f.end_line,
        "claim": f.rationale, "evidence": [{"file": e.file, "line": e.line, "quote": e.quote} for e in f.evidence],
    } for f in findings]
    payload, run = run_agent(
        provider=verifier, agent="verifier", system=verifier_system(),
        user=pack.render() + "\n" + findings_block(claims), repo=tools,
        submit_name="submit_verification",
        submit_description="Submit a verdict for every finding id. Call exactly once, at the end.",
        submit_schema=SUBMIT_VERIFICATION_SCHEMA, max_turns=config.max_turns,
    )
    runs.append(run)
    by_id = {f.id: f for f in findings}
    for v in payload["verdicts"]:
        f = by_id.pop(v["finding_id"], None)
        if f is None:
            continue  # verdict for an id we never issued: ignore
        status = Verification(v["status"])
        evidence = [Evidence(e["file"], e["line"], e["quote"]) for e in v["evidence"]]
        for ev in evidence:
            ev.verified = _check_evidence(ev, diff, tools)
        note = v["reasoning"]
        if status != Verification.UNCERTAIN and not any(ev.verified for ev in evidence):
            # A ruling either way must rest on code we can check, same rule as the reviewers.
            note = f"[downgraded from {status.value}: verifier evidence did not match the code] {note}"
            status = Verification.UNCERTAIN
        f.verification = status
        f.verification_note = note
        adjusted = Severity(v["adjusted_severity"])
        if adjusted != f.severity and status != Verification.REFUTED:
            f.verification_note += f" (severity {f.severity.value} → {adjusted.value})"
            f.severity = adjusted
    for f in by_id.values():
        f.verification = Verification.UNCERTAIN
        f.verification_note = "verifier returned no verdict for this finding"


def _summary(kept: list[Finding], dismissed: list[Finding], dropped: list[DroppedFinding], pack: ContextPack,
             errors: list[dict[str, str]]) -> str:
    counts: dict[str, int] = {}
    for f in kept:
        counts[f.severity.value] = counts.get(f.severity.value, 0) + 1
    sev = ", ".join(f"{n} {s}" for s, n in counts.items()) or "no findings"
    off = sum(1 for f in kept if not f.in_diff)
    parts = [f"{len(kept)} finding(s): {sev}."]
    if off:
        parts.append(f"{off} of them are in code this PR did not touch but whose behaviour it changes.")
    if dismissed or dropped:
        parts.append(f"{len(dismissed)} refuted by the verifier, {len(dropped)} discarded by validation.")
    if pack.mode == "diff_only":
        parts.append("Reviewed from the diff alone.")
    if errors:
        kinds = sorted({e["kind"] for e in errors})
        parts.insert(0, f"REVIEW INCOMPLETE ({', '.join(kinds)} error in {len(errors)} agent(s)); "
                        "absence of findings means nothing.")
    return " ".join(parts)
