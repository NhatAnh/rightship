"""The agent loop: model turns, sandboxed tool calls, and a structured exit.

The agent may explore (read/search) but can only finish through a submit
tool whose input is validated against a schema. Invalid output goes back to
the model as a tool error it can fix, a bounded number of times. Past that
the agent fails loudly, and the pipeline treats the review as incomplete
rather than as a pass.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .context import TOOL_SPECS, RepoTools, SandboxError
from .llm import Provider, ProviderError, Turn
from .schema import SchemaError, validate


class AgentFailure(Exception):
    """An agent could not produce a valid result.

    kind: "fatal" (provider unusable, e.g. out of quota: stop calling it),
    "transient" (still failing after retries), "output" (refusal, truncation,
    or invalid output after repairs), "internal" (a bug on our side).
    """

    def __init__(self, message: str, run: "AgentRun | None" = None, kind: str = "output"):
        super().__init__(message)
        self.run = run
        self.kind = kind


@dataclass
class AgentRun:
    agent: str
    model: str
    turns: int = 0
    tool_calls: list[str] = field(default_factory=list)
    repairs: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    error: str | None = None
    error_kind: str | None = None
    retries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def run_agent(
    *,
    provider: Provider,
    agent: str,
    system: str,
    user: str,
    repo: RepoTools | None,
    submit_name: str,
    submit_description: str,
    submit_schema: dict[str, Any],
    max_turns: int = 15,
    max_repairs: int = 2,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[float], float] | None = None,
) -> tuple[dict[str, Any], AgentRun]:
    run = AgentRun(agent, provider.model)
    t0 = time.monotonic()
    tools = (TOOL_SPECS if repo else []) + [
        {"name": submit_name, "description": submit_description, "input_schema": submit_schema}
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    try:
        while run.turns < max_turns:
            run.turns += 1
            turn = _step_with_retry(provider, run, max_retries, sleep, jitter or full_jitter,
                                    agent=agent, system=system, messages=messages, tools=tools)
            for k, v in turn.usage.items():
                run.usage[k] = run.usage.get(k, 0) + v
            messages.append({"role": "assistant", "content": turn.content})

            if not turn.tool_calls:
                run.repairs += 1
                if run.repairs > max_repairs:
                    raise AgentFailure(f"ended without calling {submit_name}")
                messages.append({"role": "user", "content": f"Finish by calling {submit_name}."})
                continue

            results = []
            for call in turn.tool_calls:
                run.tool_calls.append(call.name)
                if call.name == submit_name:
                    try:
                        validate(call.input, submit_schema)
                    except SchemaError as e:
                        run.repairs += 1
                        if run.repairs > max_repairs:
                            raise AgentFailure(f"invalid {submit_name} after {max_repairs} repairs: {e}") from e
                        results.append(_result(call.id, f"Schema error, fix and resubmit: {e}", True))
                        continue
                    run.seconds = round(time.monotonic() - t0, 2)
                    return call.input, run
                try:
                    if repo is None:
                        raise SandboxError("no repository checkout available in this run")
                    tool_spec = next((t for t in TOOL_SPECS if t["name"] == call.name), None)
                    if tool_spec is None:
                        raise SandboxError(f"unknown tool {call.name}")
                    validate(call.input, tool_spec["input_schema"])
                    results.append(_result(call.id, repo.call(call.name, call.input), False))
                except (SandboxError, SchemaError, KeyError, ValueError) as e:
                    results.append(_result(call.id, f"error: {e}", True))

            if run.turns == max_turns - 1:
                results.append({"type": "text", "text": f"Turn budget nearly spent. Call {submit_name} now."})
            messages.append({"role": "user", "content": results})
        raise AgentFailure(f"turn budget ({max_turns}) exhausted without {submit_name}")
    except AgentFailure as e:
        failure = e
    except ProviderError as e:
        failure = AgentFailure(f"{e}", kind=e.kind)
    except Exception as e:  # noqa: BLE001  a bug must not crash the run or read as a pass
        failure = AgentFailure(f"internal error {type(e).__name__}: {e}", kind="internal")
    run.error, run.error_kind = str(failure), failure.kind
    run.seconds = round(time.monotonic() - t0, 2)
    failure.run = run
    raise failure


BACKOFF_CAP_S = 30.0


def full_jitter(ceiling: float) -> float:
    """A random wait in [0, ceiling]. The lenses run in parallel and tend to hit
    a rate limit together; without jitter they would all retry at 2s, 4s, 8s
    and recreate the burst that caused the limit."""
    return random.uniform(0, ceiling)


def _step_with_retry(provider: Provider, run: AgentRun, max_retries: int, sleep: Callable[[float], None],
                     jitter: Callable[[float], float], **kw: Any) -> Turn:
    """Retry only transient failures: wait the provider's retry-after if it gave
    one, else exponential backoff with full jitter; both capped. Fatal and
    output errors propagate immediately."""
    attempt = 0
    while True:
        try:
            return provider.step(**kw)
        except ProviderError as e:
            if e.kind != "transient" or attempt >= max_retries:
                if e.kind == "transient":
                    raise ProviderError(f"{e} (gave up after {attempt} retries)", kind="transient") from e
                raise
            attempt += 1
            run.retries += 1
            if e.retry_after is not None:
                sleep(min(BACKOFF_CAP_S, e.retry_after))
            else:
                sleep(jitter(min(BACKOFF_CAP_S, 2.0 ** attempt)))


def _result(tool_use_id: str, content: str, is_error: bool) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": is_error}


def findings_block(findings: list[dict[str, Any]]) -> str:
    return "<findings>\n" + json.dumps(findings, indent=2) + "\n</findings>"
