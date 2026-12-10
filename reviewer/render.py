"""Human-facing rendering of a report. The JSON report is the source of truth;
this is a view of it for a PR comment or a terminal."""

from __future__ import annotations

from .schema import ReviewReport, Verdict

_BADGE = {Verdict.PASS: "✅ PASS", Verdict.SOFT_BLOCK: "🟡 SOFT BLOCK (needs a human)", Verdict.HARD_BLOCK: "⛔ HARD BLOCK"}


def to_markdown(r: ReviewReport, show_audit: bool = True) -> str:
    out = [f"## Automated review: {_BADGE[r.verdict]}", "", r.summary, ""]
    if r.status != "complete":
        out += ["> **Review incomplete.** At least one agent failed. Treat this as unreviewed.", ">"]
        out += [f"> - `{e['agent']}` ({e['kind']}): {e['message']}" for e in r.run.get("errors", [])] + [""]
    out += ["<details><summary>Why this verdict</summary>", ""]
    out += [f"- {x}" for x in r.verdict_reasons] + ["", "</details>", ""]

    for f in r.findings:
        if f.human_decision == "rejected":
            continue
        where = f"`{f.file}:{f.start_line}" + (f"-{f.end_line}`" if f.end_line != f.start_line else "`")
        scope = "" if f.in_diff else " · _outside the diff, affected by it_"
        out += [
            f"### {f.id} · {f.severity.value.upper()} · {f.title}",
            f"{where} · {f.category.value} · {f.verification.value} · {f.source}{scope}",
            "",
            f.rationale,
            "",
            f"**Suggestion:** {f.suggestion}",
        ]
        if f.verification_note:
            out += ["", f"> Verifier: {f.verification_note}"]
        ev = [e for e in f.evidence if e.verified][:3]
        if ev:
            out += ["", "```"] + [f"{e.file}:{e.line}: {e.quote}" for e in ev] + ["```"]
        out.append("")

    if show_audit and (r.dismissed or r.dropped):
        out += ["<details><summary>Filtered out (audit trail)</summary>", ""]
        out += [f"- refuted: **{f.title}** ({f.file}:{f.start_line}): {f.verification_note}" for f in r.dismissed]
        out += [f"- discarded: **{d.title}** ({d.source}): {d.reason}" for d in r.dropped]
        out += ["", "</details>", ""]
    run = r.run
    out.append(
        f"<sub>reviewer {run['reviewer']['model']} · verifier {(run.get('verifier') or {}).get('model', 'off')} · "
        f"prompts {run['prompt_version']} · context: {r.context['mode']} · schema {r.schema_version}</sub>"
    )
    return "\n".join(out)
