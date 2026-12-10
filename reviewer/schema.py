"""The review contract: the structured output other agents and CI consume.

Everything downstream of the LLM (policy, rendering, triage, other agents)
reads these types, never free-form model text. The JSON schemas at the bottom
are what the model is asked to produce; `validate` checks them without a
third-party dependency.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

SCHEMA_VERSION = "1.0"


class Verdict(str, Enum):
    PASS = "pass"
    SOFT_BLOCK = "soft_block"  # a human must look before merge
    HARD_BLOCK = "hard_block"  # do not merge as-is


class Severity(str, Enum):
    BLOCKER = "blocker"
    MAJOR = "major"
    MINOR = "minor"
    NIT = "nit"


SEVERITY_RANK = {Severity.BLOCKER: 3, Severity.MAJOR: 2, Severity.MINOR: 1, Severity.NIT: 0}


class Category(str, Enum):
    CORRECTNESS = "correctness"
    SECURITY = "security"
    RELIABILITY = "reliability"
    DATA_INTEGRITY = "data_integrity"
    PERFORMANCE = "performance"
    TESTS = "tests"
    MAINTAINABILITY = "maintainability"


class Verification(str, Enum):
    CONFIRMED = "confirmed"  # verifier reproduced it with evidence
    UNCERTAIN = "uncertain"  # verifier could neither confirm nor refute
    REFUTED = "refuted"  # verifier showed it is wrong
    NOT_VERIFIED = "not_verified"  # deterministic finding, no LLM check needed


@dataclass
class Evidence:
    file: str
    line: int
    quote: str
    verified: bool = False  # set by the deterministic evidence check, never by the model


@dataclass
class Finding:
    id: str
    title: str
    category: Category
    severity: Severity
    file: str
    start_line: int
    end_line: int
    rationale: str
    suggestion: str
    confidence: float
    source: str  # "llm:<lens>" or "static:<rule>"
    evidence: list[Evidence] = field(default_factory=list)
    in_diff: bool = True  # False = real issue, but on a line the PR did not touch
    verification: Verification = Verification.NOT_VERIFIED
    verification_note: str = ""
    human_decision: str | None = None  # accepted / rejected, from triage

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["category"] = self.category.value
        d["severity"] = self.severity.value
        d["verification"] = self.verification.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Finding":
        d = dict(d)
        d["category"] = Category(d["category"])
        d["severity"] = Severity(d["severity"])
        d["verification"] = Verification(d.get("verification", "not_verified"))
        d["evidence"] = [Evidence(**e) for e in d.get("evidence", [])]
        return cls(**d)


@dataclass
class DroppedFinding:
    title: str
    source: str
    reason: str
    raw: dict[str, Any]


@dataclass
class ReviewReport:
    verdict: Verdict
    status: str  # "complete" | "incomplete"
    summary: str
    verdict_reasons: list[str]
    findings: list[Finding]  # surviving findings (confirmed / uncertain / static)
    dismissed: list[Finding]  # refuted by the verifier, kept for audit
    dropped: list[DroppedFinding]  # failed deterministic validation
    context: dict[str, Any]
    run: dict[str, Any]
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict.value,
            "status": self.status,
            "summary": self.summary,
            "verdict_reasons": self.verdict_reasons,
            "findings": [f.to_dict() for f in self.findings],
            "dismissed": [f.to_dict() for f in self.dismissed],
            "dropped": [asdict(d) for d in self.dropped],
            "context": self.context,
            "run": self.run,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ReviewReport":
        return cls(
            verdict=Verdict(d["verdict"]),
            status=d["status"],
            summary=d["summary"],
            verdict_reasons=d["verdict_reasons"],
            findings=[Finding.from_dict(f) for f in d["findings"]],
            dismissed=[Finding.from_dict(f) for f in d["dismissed"]],
            dropped=[DroppedFinding(**x) for x in d["dropped"]],
            context=d["context"],
            run=d["run"],
            schema_version=d.get("schema_version", SCHEMA_VERSION),
        )


# --------------------------------------------------------------------------
# What the model must return. Kept deliberately small: the model reports
# what it saw and where; ids, verdicts and policy are decided in code.
# --------------------------------------------------------------------------

EVIDENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "file": {"type": "string"},
        "line": {"type": "integer", "minimum": 1},
        "quote": {"type": "string", "description": "Exact text copied from that line of the file."},
    },
    "required": ["file", "line", "quote"],
    "additionalProperties": False,
}

SUBMIT_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "category": {"type": "string", "enum": [c.value for c in Category]},
                    "severity": {"type": "string", "enum": [s.value for s in Severity]},
                    "file": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                    "rationale": {"type": "string"},
                    "suggestion": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "evidence": {"type": "array", "items": EVIDENCE_SCHEMA},
                },
                "required": [
                    "title", "category", "severity", "file", "start_line", "end_line",
                    "rationale", "suggestion", "confidence", "evidence",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["findings"],
    "additionalProperties": False,
}

SUBMIT_VERIFICATION_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "finding_id": {"type": "string"},
                    "status": {"type": "string", "enum": ["confirmed", "uncertain", "refuted"]},
                    "reasoning": {"type": "string"},
                    "adjusted_severity": {"type": "string", "enum": [s.value for s in Severity]},
                    "evidence": {"type": "array", "items": EVIDENCE_SCHEMA},
                },
                "required": ["finding_id", "status", "reasoning", "adjusted_severity", "evidence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}


class SchemaError(ValueError):
    pass


_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool,
    "integer": int, "number": (int, float),
}


def validate(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Minimal JSON-schema check covering the subset used above.

    Raises SchemaError with a path the model can act on when re-prompted.
    """
    t = schema.get("type")
    if t:
        ok = isinstance(value, _TYPES[t]) and not (t in ("integer", "number") and isinstance(value, bool))
        if not ok:
            raise SchemaError(f"{path}: expected {t}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaError(f"{path}: {value!r} not one of {schema['enum']}")
    if "minimum" in schema and value < schema["minimum"]:
        raise SchemaError(f"{path}: {value} < minimum {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        raise SchemaError(f"{path}: {value} > maximum {schema['maximum']}")
    if t == "object":
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                raise SchemaError(f"{path}: missing required field '{key}'")
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                raise SchemaError(f"{path}: unexpected fields {sorted(extra)}")
        for key, sub in props.items():
            if key in value:
                validate(value[key], sub, f"{path}.{key}")
    if t == "array" and "items" in schema:
        for i, item in enumerate(value):
            validate(item, schema["items"], f"{path}[{i}]")
