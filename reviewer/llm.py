"""Model providers behind one small interface.

The agent loop talks to `Provider.step()` only. Which vendor and model sit
behind it is configuration (CLI flag or env var), not code: the original
bot's hard-coded "gpt-4" meant no way to change models, compare them, or
run without a key. Reviewer and verifier can use different models, so the
adversary does not share the reviewer's blind spots.

This exercise ships only the mock provider. A real one is a class with a
`step()` that translates these messages (role + list of text / tool_use /
tool_result blocks) to its vendor's format, and maps the vendor's errors
onto the three ProviderError kinds below. That mapping is what the
pipeline's error handling depends on.
"""

from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class Turn:
    content: list[Any]  # replayed unchanged on the next request
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    usage: dict[str, int] = field(default_factory=dict)


class ProviderError(Exception):
    """A model call failed. `kind` decides what the pipeline does about it:

    transient  rate limit, overload, timeout, network. Retried with backoff.
    fatal      quota exhausted, bad credentials, invalid request, unknown
               model. Retrying can't help, so the run stops calling the model.
    output     this response is unusable (refusal, truncated). That agent
               fails; the others carry on.
    """

    KINDS = ("transient", "fatal", "output")

    def __init__(self, message: str, kind: str = "fatal", retry_after: float | None = None):
        if kind not in self.KINDS:
            raise ValueError(f"unknown ProviderError kind {kind!r}")
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


class Provider(Protocol):
    name: str
    model: str

    def step(self, *, agent: str, system: str, messages: list[dict[str, Any]],
             tools: list[dict[str, Any]]) -> Turn: ...


Responder = Callable[[str, str, list[dict[str, Any]], int], dict[str, Any]]


class MockProvider:
    """Offline, deterministic provider driven by a script.

    `responder(agent, system, messages, turn_index)` returns
    {"text": str, "tool_calls": [{"name": ..., "input": {...}}]}. It sees the
    same messages a real model would, so the whole pipeline (tools, schema
    validation, repair loop, verifier, policy) runs for real around it.
    """

    name = "mock"

    def __init__(self, responder: Responder, model: str = "mock-1"):
        self.responder = responder
        self.model = model
        self._turns: dict[str, int] = {}

    def step(self, *, agent, system, messages, tools) -> Turn:
        i = self._turns.get(agent, 0)
        self._turns[agent] = i + 1
        out = self.responder(agent, system, messages, i)
        calls = [ToolCall(f"{agent}-{i}-{k}", c["name"], c["input"]) for k, c in enumerate(out.get("tool_calls", []))]
        content: list[Any] = []
        if out.get("text"):
            content.append({"type": "text", "text": out["text"]})
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
        return Turn(content, calls, out.get("text", ""), "tool_use" if calls else "end_turn")


def load_responder(path: str) -> Responder:
    spec = importlib.util.spec_from_file_location("mock_script", path)
    if not spec or not spec.loader:
        raise ProviderError(f"cannot load mock script {path}", kind="fatal")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.respond


def make_provider(name: str | None, model: str | None, mock_script: str | None = None) -> Provider:
    name = name or os.environ.get("REVIEWER_PROVIDER", "mock")
    model = model or os.environ.get("REVIEWER_MODEL") or "mock-1"
    if name == "mock":
        script = mock_script or os.environ.get("REVIEWER_MOCK_SCRIPT")
        if not script:
            raise ProviderError("--provider mock needs --mock-script (see examples/mock_script.py)", kind="fatal")
        return MockProvider(load_responder(script), model)
    raise ProviderError(f"unknown provider '{name}' (this build has: mock)")
