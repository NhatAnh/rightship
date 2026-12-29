# A reviewer agent

`review_bot.py` sent a diff to a hard-coded `gpt-4` and printed whatever came back.
That is fine as a mockup/stop gap solution. It is not something a CI gate,
a developer agent or an orchestrating engineer can act on. This repo turns it
into a review **pipeline**: it produces a structured, checkable verdict, reads
the codebase as well as the diff, has its own findings attacked by an
adversarial verifier, and gives a human the final say.

```bash
# offline demo: no API key, scripted model, real pipeline
python -m reviewer review examples/pr.diff --repo examples/repo \
    --provider mock --mock-script examples/mock_script.py --out report.json
echo $?            # 0 pass · 1 soft block · 2 hard block · 3 review incomplete

python -m reviewer triage report.json     # accept / reject / re-rate each finding
python -m unittest -v                     # 51 tests, stdlib only

# what an out-of-quota model looks like: exit 3, report still written
python -m reviewer review examples/pr.diff --repo examples/repo \
    --provider mock --mock-script examples/mock_quota.py
```

`examples/pr.diff` is the exercise's `sample_diff.txt` plus the test edit the
author would have needed to get CI green (see below). `sample_diff.txt` is
untouched and still runs. `python review_bot.py sample_diff.txt` still works,
so existing callers don't break; it now runs the pipeline.

## What I built and why

I started from what's wrong with the original:

1. **Its output can't be acted on.** The free text is fine if it is just for
   human reviewer. But it is not a reliable output to be used in an automated
   workflow. It can't gate a merge, and another agent can't parse it reliably.
   Nobody can tell a "consider renaming" from "this overcharges every customer".
2. **It can't see enough to review.** Most serious bugs a change causes live
   *outside* the diff: a caller that depends on the old behaviour, a test
   that pins the contract, data the code now chokes on.
3. **Nothing checks the model.** Invented line numbers, misquoted code and
   confident wrong claims go straight to the reader.
4. **It fails open.** A crash or an empty response looks the same as "no
   issues".

So I kept PR review as the task (it's the agent most of the catalogue will
lean on: developer agents need a reviewer they can iterate against) and
changed the shape around it:

```
diff ─► parse (line-numbered) ─► context pack ─┬─► static analysis ────────────┐
                                               └─► reviewer lenses (parallel) ──┤  agents can read/search the repo
                                                                                ▼
                         deterministic gate: does the file/line exist? does the quote match the code?
                                                                                ▼
                                             dedupe ─► adversarial verifier (separate model allowed)
                                                                                ▼
                                       policy table (TOML) ─► verdict + the reasons for it
                                                                                ▼
                                    report.json ─► human triage ─► PR comment / CI exit code
```

**Structured contract** (`reviewer/schema.py`). The output is a versioned
JSON report with a `verdict` of `pass | soft_block | hard_block`, and
`findings[]` with `file`, `start_line`/`end_line`, `severity`, `category`,
`rationale`, `suggestion`, `evidence[]` (verified quotes),
`verification` (`confirmed | uncertain | refuted`) and `in_diff`. It also
records the context used and run metadata: models, prompt version, tool
calls, tokens. The markdown comment is a view of the report, not the report.
Exit codes mirror the verdict, so CI or an orchestrator can branch on them
without parsing anything.

**Context, not just the diff** (`reviewer/context.py`). Context comes in two
layers. First, a context pack built in code: the full post-change files, the
symbols the diff touches, and every usage of them. Second, sandboxed
read-only tools (`read_file`, `search`, `list_dir`) the agents use to follow
leads further. The repo belongs to the PR author, and the model choosing the
tool calls can be steered by the PR, so both are treated as hostile. A
symlink pointing outside the repo is never read. The model's regex runs in a
child process that is killed after 5 seconds, because Python's `re` can't be
interrupted and a pattern like `(a+)+$` would otherwise hang the reviewer.

In the sample, the PR makes `total()` include tax.
`checkout.py`, not in the diff, applies tax on top of `amount_due()`, which
returns `total()`. Every taxed invoice is now overcharged. A diff-only
review can't see that. Run without `--repo` and the blocker disappears:
the verdict drops to `soft_block` with the reason "reviewed from the diff
alone". The tool also checks that the checkout really is the PR head before
trusting any line numbers.

**Static analysis** (`reviewer/static_checks.py`). Deterministic checks on the
lines the PR adds. Their findings go into the same report format, skip the
verifier, and count as settled in the policy: a tool's result doesn't depend
on a model's story. They cost nothing, give the same answer every run, and
still work when the model is down. **For now this is a stand-in: three regexes**
(hard-coded secrets, `eval`/`pickle`/`shell=True`, `except ...: pass`), enough
to show where static analysis sits in the pipeline and how its findings merge
with the model's. The real version runs proper, independent tools here; see
"What I'd do next".

**Adversarial review** (`reviewer/prompts.py`, `pipeline._verify`). Reviewers
run as separate *lenses* (correctness/contracts, tests, security/reliability),
each told a skeptic comes next. The verifier gets the claims and evidence but not
the reviewer's confidence. Its job is to disprove each finding from the code,
and it can re-rate severity. It can be a different model from the reviewer, so
the two don't share blind spots. Its rulings must also quote real code; a
"confirmed" backed by a fake quote is downgraded to `uncertain`.

**Review after CI, not instead of it.** In a typical pipeline, a failing
unit test stops CI before the more expensive jobs run, AI review included. So
when the reviewer runs, I assume the tests already pass, and every lens is told so.
The tests lens therefore never asks "will this test fail?". It asks whether
the passing tests say anything about this change: tests the PR edited to fit
the new code, changed behaviour no test exercises, and tests that dodge the
case that matters. That's why the demo uses `examples/pr.diff`. To get this
PR through CI, its author had to change `assert inv.total() == 100` to
`120`, and that edit is itself a finding.

**Human in the loop** (`reviewer/triage.py`). The engineer accepts, rejects or
re-rates each finding. The verdict is recomputed by the same policy, and every
decision is appended to `review_feedback.jsonl`, tagged with model and prompt
version. That file is the labelled dataset for measuring precision.

**Failing closed.** If an agent errors, runs out of turns, or submits invalid
output after two repair attempts, the report says `incomplete`, lists the
errors, and the verdict is at least `soft_block`. It is never `pass`.
Model-call errors come in three kinds, and each is handled differently:

| Kind | Examples | Handling |
|---|---|---|
| `transient` | rate limit, overload, timeout, network | retried up to 3 times with capped exponential backoff and full jitter, so parallel lenses don't retry in lockstep (or the provider's retry-after), then the agent fails |
| `fatal` | quota exhausted, bad credentials, unknown model | not retried; the verifier is skipped if it runs on the same provider and model, since that call is bound to fail too |
| `output` | refusal, truncated response | that agent fails; the others carry on |

An unexpected exception (a bug in an adapter, a malformed response) is
caught and recorded as `internal`. It doesn't crash the run.

Static analysis still runs during a model outage, so the report isn't empty. An incomplete review exits `3`, not `1`. That way an orchestrator can
tell "a human should look at these findings" apart from "the reviewer didn't
run; retry later or alert someone". The one exception: if the agents that did
run already found a hard block, the exit is `2`.

### What the sample run shows

The mock model (`examples/mock_script.py`) plays a decent but imperfect
model. It finds the real issues, and it also produces the three kinds of bad
output real models do. Each is caught by a different layer:

| Mock output | Caught by | Outcome |
|---|---|---|
| Tax charged twice via `checkout.py` (outside the diff) | — | **blocker, confirmed → hard_block** |
| PR edited the test from `100` to `120` (and renamed it) to fit the new `total()` | — | major, confirmed |
| No test calls `checkout()`, so the double charge passes CI | — | major, confirmed |
| The discount test uses no tax and only `WELCOME10` | — | minor, confirmed |
| `export_csv` writes `total()`, not the discounted `amount_due()` | — | major, confirmed |
| `except Exception: pass` hides a `TypeError` from the string-valued `LEGACY25` code | static analysis **and** LLM, merged | major, confirmed |
| Discount now applied after tax | verifier: business rule, can't tell | minor, uncertain |
| "SQL injection in `billing/db.py:88`" | location gate: file doesn't exist | discarded |
| "uses `round(self.total(), 2)`" | evidence gate: quote isn't in the code | discarded |
| "`total()` divides by zero on empty invoice" (real quote, wrong claim) | verifier: `sum([]) == 0` | refuted |

Filtered findings stay in the report's audit trail, so nothing is dropped
without a record.

## Deterministic vs AI-driven, and why

The rule I used: **a model does what needs judgement; code does whatever can
be checked.** Then code checks the model.

| Deterministic (code) | AI-driven (model) |
|---|---|
| Diff parsing and line numbering. The model is shown line numbers instead of counting them. | Spotting issues: behavioural changes, broken contracts, risky failure modes |
| Building the context pack: changed files, touched symbols, usages | Deciding what else to read (tool calls) |
| Sandbox: read-only, can't leave the repo root (symlinks included), size limits, regex search time-limited in a child process | Explaining the issue and suggesting a fix |
| Static analysis (for now three regexes standing in for real tools). Free, exact, repeatable. | Trying to refute findings (verifier) |
| Schema validation and bounded repair of model output | Re-rating severity against evidence |
| Location gate (file/line exist) and evidence gate (quotes match code) | |
| Dedupe and merging static with LLM findings | |
| **The verdict.** A policy table in TOML, not the model. | |
| Exit codes, rendering, triage bookkeeping | |

The verdict is the key choice. *Whether* a confirmed major blocks a merge is
a team decision, not a model judgement. It should be readable, diffable,
identical across runs, and changeable without touching a prompt
(`policy.example.toml`). Every verdict lists the findings that produced it.

Things I deliberately did **not** let the model do: assign IDs, decide which
findings survive, decide the verdict, or touch anything outside the
read-only sandbox. PR content is treated as untrusted data in every prompt,
because a diff can contain instructions aimed at the reviewer.

## Model and provider

The model is configuration: `--model`, `--verifier-model`, or the
`REVIEWER_PROVIDER`, `REVIEWER_MODEL` and `REVIEWER_VERIFIER_MODEL`
variables. The agent loop only knows the small `Provider` interface
(`reviewer/llm.py`). I implemented a mock provider: a scripted, deterministic
provider. The whole real pipeline runs around it, for tests and demos
without a key. A real provider is one class: translate the messages to the
vendor's format, and map the vendor's errors onto the three kinds above.

## Layout

```
reviewer/
  schema.py         contract: verdict, findings, JSON schemas, validator
  diff.py           tolerant unified-diff parser with new-side line numbers
  context.py        context pack, sandboxed repo tools, PR-head consistency check
  static_checks.py  deterministic rules on added lines
  llm.py            Provider interface, error kinds, mock provider
  agents.py         tool loop with schema-validated exit and bounded repair
  prompts.py        versioned reviewer-lens and verifier prompts
  pipeline.py       orchestration, gates, dedupe, verification
  policy.py         verdict policy (TOML)
  triage.py         human accept/reject, feedback log
  render.py         markdown view
  cli.py            review / triage / render; exit code = verdict
examples/pr.diff    sample_diff.txt + the test edit CI would have forced
examples/repo/      synthetic PR-head checkout for it
examples/mock_script.py   scripted model for the sample
examples/mock_quota.py    scripted model that is out of quota
tests/test_reviewer.py
review_bot.py       compatibility shim
```

## What I'd do next with more time

1. **Evaluation and tuning.** Build an eval set from seeded-bug PRs and
   historical PRs whose bugs were found later, plus the triage feedback log.
   Track precision (accepted ÷ posted), recall on seeded bugs, cost and
   latency per PR. Every prompt, model or policy change gets judged against
   it; right now the prompts are reasoned about, not measured.
2. **Plug into the real loop.** Implement an actual provider (Anthropic/OpenAI/Google)
   . Deploy a GitHub App / Action that checks out the PR
   head, runs the review, posts inline comments for `in_diff` findings, puts
   the rest in a summary comment, and sets a check status from the verdict.
   Triage happens as 👍/👎 on the comments, feeding the same log.
3. **Close the loop with developer agents.** The structured findings are built
   to be handed to a fix agent: patch, re-review only the touched findings,
   repeat, with a human approving the final state. A hard cap on iterations
   prevents ping-pong.
4. **Real static analysis tools.** Replace the regex stand-in with
   established, independent analysers: ruff (lint), mypy or pyright (types),
   bandit and semgrep (security patterns), gitleaks (secrets). Their output
   is used two ways:
   - *As findings*, in the same format, with `source: "static:<tool>:<rule>"`.
     Only issues **new in this PR** are reported (run the tools on the base and
     head branches and diff the results), so a PR doesn't inherit the repo's
     backlog of old warnings. Rules CI already enforces are skipped, since a
     PR that broke them never reaches the reviewer. The value is in rules
     teams run as warnings only, which pass CI and get ignored.
   - *As context for the lenses*: "these are already reported; look for what
     the tools can't see". In the sample, mypy (with `check_untyped_defs`)
     would infer `DISCOUNT_CODES` as `dict[str, object]` and flag
     `1 - discount`, which is the `LEGACY25` bug found by a tool. The model
     then only has to explain what it means for customers, and spends its
     turns on contracts and business rules instead of lint.
5. **Lenses chosen by path.** Make the set of lenses repo-configurable with
   `CODEOWNERS`-style rules: `migrations/**` adds a migration-safety lens,
   `billing/**` a money-handling lens, code touching personal data a PII
   lens. Specialised prompts where they matter, without making every PR pay
   for every lens.
6. **Cost controls.** Prompt-cache the shared context pack across lenses and
   the verifier, skip the LLM for trivial diffs (docs, lockfiles), and pick
   the model tier by risk of the touched paths.
7. **Calibrate severity.** Use the triage log to find where reviewers and the
   verifier systematically over- or under-rate, and adjust prompts or policy.
