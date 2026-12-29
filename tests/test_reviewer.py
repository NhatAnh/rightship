"""Tests for the deterministic parts and for the pipeline around a scripted model.

Run: python -m unittest -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from reviewer.agents import AgentFailure, full_jitter, run_agent
from reviewer.context import RepoTools, SandboxError, build_context_pack, check_repo_matches_diff
from reviewer.diff import parse_diff, split_lines
from reviewer.cli import main as cli_main
from reviewer.llm import MockProvider, ProviderError, load_responder
from reviewer.pipeline import ReviewConfig, _gate, review
from reviewer.policy import Policy, decide
from reviewer.schema import (
    SUBMIT_REVIEW_SCHEMA, Category, Finding, ReviewReport, SchemaError, Severity, Verdict, Verification, validate,
)
from reviewer.static_checks import run_static_checks
from reviewer.triage import triage

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = (ROOT / "sample_diff.txt").read_text()  # the exercise's diff, unchanged
PR = (ROOT / "examples" / "pr.diff").read_text()  # sample diff + the test edit CI would have forced
REPO = str(ROOT / "examples" / "repo")
SCRIPT = str(ROOT / "examples" / "mock_script.py")


def mock():
    return MockProvider(load_responder(SCRIPT))


def scripted(turns_by_agent):
    """Provider whose agents replay fixed turns, for loop/failure tests."""
    def respond(agent, system, messages, i):
        turns = turns_by_agent[agent.split(":")[0]]
        return turns[min(i, len(turns) - 1)]
    return MockProvider(respond)


def finding(**kw):
    base = dict(id="F1", title="t", category=Category.CORRECTNESS, severity=Severity.MAJOR, file="a.py",
                start_line=1, end_line=1, rationale="r", suggestion="s", confidence=0.8, source="llm:x",
                verification=Verification.CONFIRMED)
    base.update(kw)
    return Finding(**base)


GOOD_RAW = {
    "title": "export uses total", "category": "correctness", "severity": "major",
    "file": "billing/invoice.py", "start_line": 40, "end_line": 40, "rationale": "r", "suggestion": "s",
    "confidence": 0.8,
    "evidence": [{"file": "billing/invoice.py", "line": 40, "quote": "{self.total()}"}],
}


class DiffTests(unittest.TestCase):
    def test_sample_line_numbers(self):
        d = parse_diff(SAMPLE)
        f = d.file("billing/invoice.py")
        added = f.added_lines()
        self.assertEqual(added[14].strip(), "return subtotal * (1 + self.tax_rate) if self.tax_rate else subtotal")
        self.assertEqual(added[35].strip(), "except Exception:")
        self.assertEqual(added[38].strip(), "def export_csv(self, path):")
        self.assertEqual(max(added), 41)

    def test_header_count_mismatch_is_warned_not_fatal(self):
        d = parse_diff(SAMPLE)
        self.assertEqual(len(d.warnings), 2)
        self.assertTrue(all("truncated or hand-edited" in w for w in d.warnings))

    def test_plain_unified_diff_and_dashdash_lines(self):
        text = "--- a/x.sql\n+++ b/x.sql\n@@ -1,2 +1,2 @@\n--- old comment\n+-- new comment\n keep\n"
        d = parse_diff(text)
        self.assertEqual(d.files[0].path, "x.sql")
        self.assertEqual(d.files[0].added_lines(), {1: "-- new comment"})
        self.assertEqual(d.warnings, [])

    def test_not_a_diff(self):
        self.assertTrue(parse_diff("hello").warnings)


class SchemaTests(unittest.TestCase):
    def test_rejects_bad_enum_and_missing_field(self):
        bad = dict(GOOD_RAW, severity="catastrophic")
        with self.assertRaisesRegex(SchemaError, "severity"):
            validate({"findings": [bad]}, SUBMIT_REVIEW_SCHEMA)
        missing = {k: v for k, v in GOOD_RAW.items() if k != "evidence"}
        with self.assertRaisesRegex(SchemaError, "evidence"):
            validate({"findings": [missing]}, SUBMIT_REVIEW_SCHEMA)

    def test_bool_is_not_a_number(self):
        with self.assertRaises(SchemaError):
            validate({"findings": [dict(GOOD_RAW, confidence=True)]}, SUBMIT_REVIEW_SCHEMA)

    def test_report_round_trip(self):
        rep = review(SAMPLE, repo=REPO, reviewer=mock(), verifier=mock())
        again = ReviewReport.from_dict(json.loads(json.dumps(rep.to_dict())))
        self.assertEqual(again.to_dict(), rep.to_dict())


class SandboxHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "repo").mkdir()
        (base / "outside.txt").write_text("TOP_SECRET=hunter2\n")
        (base / "repo" / "ok.py").write_text("x = 1\n")
        self.repo = base / "repo"

    def tearDown(self):
        self.tmp.cleanup()

    def test_search_does_not_follow_symlink_out_of_repo(self):
        (self.repo / "link.txt").symlink_to(Path("..") / "outside.txt")
        tools = RepoTools(self.repo)
        self.assertEqual(tools.search("SECRET"), "no matches")
        with self.assertRaises(SandboxError):
            tools.read_file("link.txt")

    def test_symlink_inside_repo_still_searched(self):
        (self.repo / "alias.py").symlink_to("ok.py")
        self.assertIn("alias.py:1: x = 1", RepoTools(self.repo).search(r"x = 1"))

    def test_broken_symlink_is_skipped_not_fatal(self):
        (self.repo / "dangling").symlink_to("does-not-exist")
        self.assertIn("ok.py:1", RepoTools(self.repo).search("x"))

    def test_catastrophic_regex_times_out(self):
        (self.repo / "long.txt").write_text("a" * 40 + "b\n")
        tools = RepoTools(self.repo, search_timeout=1.0)
        with self.assertRaisesRegex(SandboxError, "timed out"):
            tools.search(r"(a+)+$")

    def test_bad_regex_is_a_tool_error(self):
        with self.assertRaisesRegex(SandboxError, "bad regex"):
            RepoTools(self.repo).search("(unclosed")


class LineSplittingTests(unittest.TestCase):
    def test_split_lines_only_breaks_on_newline(self):
        self.assertEqual(split_lines("a\x0cb\r\nc\u2028d\n"), ["a\x0cb", "c\u2028d"])
        self.assertEqual(split_lines(""), [])
        self.assertEqual(split_lines("no newline"), ["no newline"])

    def test_form_feed_does_not_shift_diff_line_numbers(self):
        text = "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,3 @@\n x = 1\n+\x0c\n y = 2\n+z = 3\n"
        added = parse_diff(text).files[0].added_lines()
        self.assertEqual(sorted(added), [2, 4])
        self.assertEqual(added[4], "z = 3")

    def test_form_feed_does_not_shift_file_line_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "m.py").write_text("x = 1\n\x0c\ny = 2\nz = 3\n")
            tools = RepoTools(tmp)
            self.assertEqual(tools.lines("m.py")[3], "z = 3")
            self.assertIn("m.py:4: z = 3", tools.search("z = 3"))


class ContextTests(unittest.TestCase):
    def test_sandbox_refuses_escape(self):
        tools = RepoTools(REPO)
        with self.assertRaises(SandboxError):
            tools.read_file("../../sample_diff.txt")
        with self.assertRaises(SandboxError):
            tools.read_file("/etc/passwd")

    def test_pack_finds_symbols_and_callers(self):
        pack, _ = build_context_pack(parse_diff(SAMPLE), REPO)
        self.assertEqual(pack.touched_symbols, ["total", "apply_discount", "export_csv"])
        self.assertIn("tests/test_invoice.py:11", pack.usages["total"])
        self.assertIn("billing/invoice.py", pack.changed_files)

    def test_detects_checkout_not_at_pr_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "billing").mkdir()
            (Path(tmp) / "billing" / "invoice.py").write_text("old contents\n")
            problems = check_repo_matches_diff(parse_diff(SAMPLE), RepoTools(tmp))
        self.assertTrue(any("is this the PR head" in p for p in problems))


class StaticTests(unittest.TestCase):
    def test_swallowed_exception_on_sample(self):
        out = run_static_checks(parse_diff(SAMPLE))
        self.assertEqual([(f.source, f.start_line) for f in out], [("static:swallowed-exception", 35)])

    def test_secret(self):
        d = parse_diff('--- a/c.py\n+++ b/c.py\n@@ -1 +1 @@\n-x = 1\n+openai.api_key = "sk-REPLACE-ME"\n')
        out = run_static_checks(d)
        self.assertEqual(out[0].severity, Severity.BLOCKER)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.diff = parse_diff(SAMPLE)
        self.pack, self.tools = build_context_pack(self.diff, REPO)

    def test_good_finding_passes(self):
        f, why = _gate(GOOD_RAW, "llm:x", self.diff, self.pack, self.tools)
        self.assertIsNotNone(f, why)
        self.assertTrue(f.in_diff)

    def test_nonexistent_file_dropped(self):
        f, why = _gate(dict(GOOD_RAW, file="billing/db.py"), "llm:x", self.diff, self.pack, self.tools)
        self.assertIsNone(f)
        self.assertIn("does not exist", why)

    def test_line_past_eof_dropped(self):
        f, why = _gate(dict(GOOD_RAW, start_line=400, end_line=401), "llm:x", self.diff, self.pack, self.tools)
        self.assertIn("past the end", why)

    def test_fabricated_quote_dropped(self):
        raw = dict(GOOD_RAW, evidence=[{"file": "billing/invoice.py", "line": 40, "quote": "round(self.total(), 2)"}])
        f, why = _gate(raw, "llm:x", self.diff, self.pack, self.tools)
        self.assertIn("no evidence quote", why)

    def test_quote_on_wrong_line_dropped(self):
        raw = dict(GOOD_RAW, evidence=[{"file": "billing/invoice.py", "line": 5, "quote": "{self.total()}"}])
        f, _ = _gate(raw, "llm:x", self.diff, self.pack, self.tools)
        self.assertIsNone(f)


class PolicyTests(unittest.TestCase):
    def v(self, findings, mode="repo", complete=True, policy=None):
        return decide(findings, policy=policy or Policy(), context_mode=mode, complete=complete)[0]

    def test_table(self):
        self.assertEqual(self.v([finding(severity=Severity.BLOCKER)]), Verdict.HARD_BLOCK)
        self.assertEqual(self.v([finding(severity=Severity.MAJOR)]), Verdict.SOFT_BLOCK)
        self.assertEqual(self.v([finding(severity=Severity.MINOR)]), Verdict.PASS)
        self.assertEqual(self.v([]), Verdict.PASS)

    def test_uncertain_blocker_needs_human_not_hard_block(self):
        f = finding(severity=Severity.BLOCKER, verification=Verification.UNCERTAIN)
        self.assertEqual(self.v([f]), Verdict.SOFT_BLOCK)

    def test_static_counts_as_settled(self):
        f = finding(severity=Severity.BLOCKER, verification=Verification.NOT_VERIFIED, source="static:x")
        self.assertEqual(self.v([f]), Verdict.HARD_BLOCK)

    def test_fail_closed(self):
        self.assertEqual(self.v([], complete=False), Verdict.SOFT_BLOCK)
        self.assertEqual(self.v([], mode="diff_only"), Verdict.SOFT_BLOCK)

    def test_human_rejection_removes_block(self):
        f = finding(severity=Severity.BLOCKER, human_decision="rejected")
        self.assertEqual(self.v([f]), Verdict.PASS)

    def test_policy_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
            fh.write('[policy]\nhard_block_on = ["blocker", "major"]\n')
        try:
            p = Policy.load(fh.name)
            self.assertEqual(self.v([finding()], policy=p), Verdict.HARD_BLOCK)
        finally:
            os.unlink(fh.name)


class AgentLoopTests(unittest.TestCase):
    def test_schema_error_is_sent_back_and_repaired(self):
        bad = {"tool_calls": [{"name": "submit_review", "input": {"findings": [{"title": "x"}]}}]}
        good = {"tool_calls": [{"name": "submit_review", "input": {"findings": []}}]}
        prov = scripted({"reviewer": [bad, good]})
        out, run = run_agent(provider=prov, agent="reviewer:x", system="", user="", repo=None,
                             submit_name="submit_review", submit_description="", submit_schema=SUBMIT_REVIEW_SCHEMA)
        self.assertEqual(out, {"findings": []})
        self.assertEqual(run.repairs, 1)

    def test_gives_up_after_repairs(self):
        prov = scripted({"reviewer": [{"text": "LGTM!"}]})
        with self.assertRaises(AgentFailure) as cm:
            run_agent(provider=prov, agent="reviewer:x", system="", user="", repo=None,
                      submit_name="submit_review", submit_description="", submit_schema=SUBMIT_REVIEW_SCHEMA)
        self.assertIsNotNone(cm.exception.run)

    def test_tool_errors_go_back_to_model(self):
        seen = []

        def respond(agent, system, messages, i):
            if i == 0:
                return {"tool_calls": [{"name": "read_file", "input": {"path": "../../../etc/passwd"}}]}
            seen.append(messages[-1]["content"][0])
            return {"tool_calls": [{"name": "submit_review", "input": {"findings": []}}]}

        run_agent(provider=MockProvider(respond), agent="r", system="", user="", repo=RepoTools(REPO),
                  submit_name="submit_review", submit_description="", submit_schema=SUBMIT_REVIEW_SCHEMA)
        self.assertTrue(seen[0]["is_error"])
        self.assertIn("outside the repository", seen[0]["content"])

    def test_model_that_never_submits_is_incomplete_not_pass(self):
        prov = scripted({"reviewer": [{"text": "Looks good to me"}], "verifier": [{"text": "ok"}]})
        rep = review(SAMPLE, repo=REPO, reviewer=prov, verifier=prov)
        self.assertEqual(rep.status, "incomplete")
        self.assertNotEqual(rep.verdict, Verdict.PASS)


class VerifierTests(unittest.TestCase):
    def _run(self, verdict):
        def respond(agent, system, messages, i):
            if agent.startswith("reviewer:correctness"):
                return {"tool_calls": [{"name": "submit_review", "input": {"findings": [GOOD_RAW]}}]}
            if agent.startswith("reviewer"):
                return {"tool_calls": [{"name": "submit_review", "input": {"findings": []}}]}
            return {"tool_calls": [{"name": "submit_verification", "input": {"verdicts": verdict}}]}
        p = MockProvider(respond)
        return review(SAMPLE, repo=REPO, reviewer=p, verifier=p)

    def test_confirmation_without_real_evidence_is_downgraded(self):
        ids = [f.id for f in self._run([]).findings if "llm:" in f.source]
        fake = [{"finding_id": ids[0], "status": "confirmed", "reasoning": "trust me", "adjusted_severity": "major",
                 "evidence": [{"file": "billing/invoice.py", "line": 40, "quote": "this is not in the file"}]}]
        f = next(f for f in self._run(fake).findings if f.id == ids[0])
        self.assertEqual(f.verification, Verification.UNCERTAIN)
        self.assertIn("downgraded", f.verification_note)

    def test_missing_verdict_is_uncertain(self):
        rep = self._run([])
        self.assertTrue(all(f.verification == Verification.UNCERTAIN for f in rep.findings if "llm:" in f.source))


def flaky(fail_times, kind="transient", retry_after=None):
    """Wrap the sample mock so its first `fail_times` calls raise ProviderError."""
    inner = load_responder(SCRIPT)
    state = {"n": 0}

    def respond(agent, system, messages, i):
        state["n"] += 1
        if state["n"] <= fail_times:
            raise ProviderError("simulated", kind=kind, retry_after=retry_after)
        return inner(agent, system, messages, i)
    return respond


class ProviderErrorTests(unittest.TestCase):
    def _agent(self, responder, sleeps, jitter=lambda ceiling: ceiling):
        # Default: no randomness, so tests can assert the backoff ceilings exactly.
        return run_agent(provider=MockProvider(responder), agent="reviewer:correctness", system="", user="",
                         repo=RepoTools(REPO), submit_name="submit_review", submit_description="",
                         submit_schema=SUBMIT_REVIEW_SCHEMA, sleep=sleeps.append, jitter=jitter)

    def test_backoff_is_jittered_within_ceiling(self):
        sleeps = []
        self._agent(flaky(3), sleeps, jitter=full_jitter)
        for wait, ceiling in zip(sleeps, [2.0, 4.0, 8.0]):
            self.assertTrue(0 <= wait <= ceiling, (wait, ceiling))

    def test_transient_error_is_retried_with_backoff(self):
        sleeps = []
        _, run = self._agent(flaky(2), sleeps)
        self.assertEqual(run.retries, 2)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_retry_after_is_respected_and_capped(self):
        sleeps = []
        self._agent(flaky(2, retry_after=999), sleeps)
        self.assertEqual(sleeps, [30.0, 30.0])

    def test_transient_gives_up_after_max_retries(self):
        sleeps = []
        with self.assertRaises(AgentFailure) as cm:
            self._agent(flaky(99), sleeps)
        self.assertEqual(cm.exception.kind, "transient")
        self.assertEqual(len(sleeps), 3)

    def test_quota_is_not_retried(self):
        sleeps = []
        with self.assertRaises(AgentFailure) as cm:
            self._agent(flaky(1, kind="fatal"), sleeps)
        self.assertEqual((cm.exception.kind, sleeps), ("fatal", []))

    def test_unexpected_exception_becomes_internal_failure(self):
        def boom(*a):
            raise KeyError("choices")
        with self.assertRaises(AgentFailure) as cm:
            self._agent(boom, [])
        self.assertEqual(cm.exception.kind, "internal")
        self.assertIn("KeyError", cm.exception.run.error)

    def test_out_of_quota_review_is_incomplete_and_skips_verifier(self):
        quota = MockProvider(load_responder(str(ROOT / "examples" / "mock_quota.py")))
        rep = review(SAMPLE, repo=REPO, reviewer=quota, verifier=quota)
        self.assertEqual(rep.status, "incomplete")
        self.assertNotEqual(rep.verdict, Verdict.PASS)
        self.assertEqual({e["kind"] for e in rep.run["errors"]}, {"fatal"})
        self.assertNotIn("verifier", [a["agent"] for a in rep.run["agents"]])
        # Static analysis still ran: it doesn't depend on the model.
        self.assertTrue(any(f.source.startswith("static:") for f in rep.findings))
        self.assertTrue(rep.summary.startswith("REVIEW INCOMPLETE"))

    def test_verifier_outage_leaves_findings_uncertain(self):
        def verifier_down(agent, system, messages, i):
            raise ProviderError("quota", kind="fatal")
        rep = review(SAMPLE, repo=REPO, reviewer=mock(), verifier=MockProvider(verifier_down, model="other"))
        llm = [f for f in rep.findings if f.source.startswith("llm:")]
        self.assertTrue(llm and all(f.verification == Verification.UNCERTAIN for f in llm))
        # The blocker can't be confirmed, so it needs a human rather than hard-blocking.
        self.assertEqual(rep.verdict, Verdict.SOFT_BLOCK)

    def test_cli_exit_code_3_when_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli_main(["review", str(ROOT / "sample_diff.txt"), "--repo", REPO, "--provider", "mock",
                             "--mock-script", str(ROOT / "examples" / "mock_quota.py"),
                             "--out", os.path.join(tmp, "r.json")])
            with open(os.path.join(tmp, "r.json")) as fh:
                saved = json.load(fh)
        self.assertEqual(code, 3)
        self.assertEqual(saved["status"], "incomplete")


class EndToEndTests(unittest.TestCase):
    def test_pr_with_repo(self):
        rep = review(PR, repo=REPO, reviewer=mock(), verifier=mock())
        self.assertEqual(rep.verdict, Verdict.HARD_BLOCK)
        self.assertEqual(rep.status, "complete")
        top = rep.findings[0]
        self.assertEqual((top.id, top.file, top.severity), ("F1", "billing/checkout.py", Severity.BLOCKER))
        self.assertFalse(top.in_diff)
        self.assertEqual([f.title for f in rep.dismissed], ["total() raises ZeroDivisionError on an empty invoice"])
        self.assertEqual(len(rep.dropped), 2)
        merged = next(f for f in rep.findings if "static:swallowed-exception" in f.source)
        self.assertIn("llm:security_reliability", merged.source)

    def test_tests_lens_flags_edited_expectation_and_coverage_gap(self):
        rep = review(PR, repo=REPO, reviewer=mock(), verifier=mock())
        tests = {f.title: f for f in rep.findings if f.source == "llm:tests"}
        edited = tests["Test expectation changed to match the new total()"]
        self.assertTrue(edited.in_diff)
        self.assertEqual(edited.verification, Verification.CONFIRMED)
        gap = tests["checkout() has no test, so double taxation passes CI"]
        self.assertFalse(gap.in_diff)

    def test_no_edited_test_finding_when_diff_does_not_touch_tests(self):
        rep = review(SAMPLE, repo=REPO, reviewer=mock(), verifier=mock())
        titles = [f.title for f in rep.findings]
        self.assertNotIn("Test expectation changed to match the new total()", titles)
        self.assertIn("checkout() has no test, so double taxation passes CI", titles)

    def test_diff_only_cannot_see_the_blocker(self):
        rep = review(PR, repo=None, reviewer=mock(), verifier=mock())
        self.assertEqual(rep.verdict, Verdict.SOFT_BLOCK)
        self.assertFalse(any(f.file == "billing/checkout.py" for f in rep.findings))

    def test_triage_rejecting_the_blocker_recomputes_verdict(self):
        rep = review(PR, repo=REPO, reviewer=mock(), verifier=mock())
        scripted = iter(["r", "intended: checkout tax step removed in follow-up PR"])
        ask = lambda _: next(scripted, "a")  # reject the first (the blocker), accept the rest
        with tempfile.TemporaryDirectory() as tmp:
            fb = os.path.join(tmp, "fb.jsonl")
            out = triage(rep, ask=ask, feedback_path=fb, reviewer="tester", out=io.StringIO())
            with open(fb) as fh:
                lines = [json.loads(l) for l in fh]
        self.assertEqual(out.verdict, Verdict.SOFT_BLOCK)
        self.assertEqual(lines[0]["decision"], "rejected")
        self.assertIn("follow-up", lines[0]["reason"])


if __name__ == "__main__":
    unittest.main()
