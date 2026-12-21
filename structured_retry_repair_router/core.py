"""Core JSON-Schema validator, JSON-Path diagnostic extractor, and repair router."""
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


class RepairRouterError(ValueError):
    """Raised when repair policy or schema definition is invalid."""


@dataclass(frozen=True)
class RepairPolicy:
    """Retry budget, token ceiling, and escalation policy for schema repairs."""

    max_attempts: int = 3
    max_repair_tokens: int = 1200
    full_regen_token_estimate: int = 1800
    escalate_on_repeat_signature: bool = True
    fallback_model_name: str = "strong-reasoning-fallback"

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise RepairRouterError("max_attempts must be >= 1")
        if self.max_repair_tokens < 1 or self.full_regen_token_estimate < 1:
            raise RepairRouterError("token budgets must be >= 1")


@dataclass(frozen=True)
class SchemaViolation:
    """Exact JSON-Path failure diagnostic emitted by schema validation."""

    json_path: str
    rule: str
    message: str
    expected: str
    actual: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "json_path": self.json_path,
            "rule": self.rule,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class RepairPromptPlan:
    """Targeted micro-repair prompt and cost estimate."""

    prompt_text: str
    estimated_tokens: int
    estimated_savings_tokens: int
    target_paths: Tuple[str, ...]


@dataclass(frozen=True)
class RepairDecision:
    """Routing outcome for a candidate structured LLM output."""

    action: str  # "accept" | "micro_repair" | "fallback_model" | "escalate_human"
    valid: bool
    attempt: int
    violation_signature: Optional[str]
    parsed_payload: Optional[Any]
    violations: Tuple[SchemaViolation, ...]
    repair_plan: Optional[RepairPromptPlan]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "valid": self.valid,
            "attempt": self.attempt,
            "violation_signature": self.violation_signature,
            "violations": [v.to_dict() for v in self.violations],
            "repair_plan": (
                {
                    "prompt_text": self.repair_plan.prompt_text,
                    "estimated_tokens": self.repair_plan.estimated_tokens,
                    "estimated_savings_tokens": self.repair_plan.estimated_savings_tokens,
                    "target_paths": list(self.repair_plan.target_paths),
                }
                if self.repair_plan
                else None
            ),
            "reason": self.reason,
        }


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


def extract_json_payload(raw_text: str) -> str:
    """Strip markdown code fences if present around JSON text."""
    m = _FENCE_RE.match(raw_text)
    if m:
        return m.group(1).strip()
    return raw_text.strip()


def _json_type_name(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int):
        return "integer"
    if isinstance(val, float):
        return "number"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        return "array"
    if isinstance(val, dict):
        return "object"
    return type(val).__name__


def _matches_type(val: Any, expected_type: Any) -> bool:
    if isinstance(expected_type, list):
        return any(_matches_type(val, t) for t in expected_type)
    if expected_type == "null":
        return val is None
    if expected_type == "boolean":
        return isinstance(val, bool)
    if expected_type == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected_type == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected_type == "string":
        return isinstance(val, str)
    if expected_type == "array":
        return isinstance(val, list)
    if expected_type == "object":
        return isinstance(val, dict)
    return True


def validate_against_schema(
    data: Any,
    schema: Dict[str, Any],
    path: str = "$",
) -> List[SchemaViolation]:
    """Validate Python data against a JSON Schema subset and emit JSON-Path diagnostics."""
    if not isinstance(schema, dict):
        raise RepairRouterError("Schema node must be a dict")

    violations: List[SchemaViolation] = []
    expected_type = schema.get("type")
    if expected_type is not None and not _matches_type(data, expected_type):
        violations.append(
            SchemaViolation(
                json_path=path,
                rule="type",
                message=f"Expected type {expected_type}, got {_json_type_name(data)}",
                expected=str(expected_type),
                actual=_json_type_name(data),
            )
        )
        return violations

    if "enum" in schema and data not in schema["enum"]:
        violations.append(
            SchemaViolation(
                json_path=path,
                rule="enum",
                message=f"Value {data!r} not in allowed enum {schema['enum']}",
                expected=str(schema["enum"]),
                actual=repr(data),
            )
        )

    if isinstance(data, str):
        if "minLength" in schema and len(data) < int(schema["minLength"]):
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="minLength",
                    message=f"String length {len(data)} < minLength {schema['minLength']}",
                    expected=f">= {schema['minLength']} chars",
                    actual=f"{len(data)} chars",
                )
            )
        if "maxLength" in schema and len(data) > int(schema["maxLength"]):
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="maxLength",
                    message=f"String length {len(data)} > maxLength {schema['maxLength']}",
                    expected=f"<= {schema['maxLength']} chars",
                    actual=f"{len(data)} chars",
                )
            )
        if "pattern" in schema and re.search(schema["pattern"], data) is None:
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="pattern",
                    message=f"String does not match pattern {schema['pattern']!r}",
                    expected=str(schema["pattern"]),
                    actual=repr(data),
                )
            )

    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="minimum",
                    message=f"Value {data} < minimum {schema['minimum']}",
                    expected=f">= {schema['minimum']}",
                    actual=str(data),
                )
            )
        if "maximum" in schema and data > schema["maximum"]:
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="maximum",
                    message=f"Value {data} > maximum {schema['maximum']}",
                    expected=f"<= {schema['maximum']}",
                    actual=str(data),
                )
            )

    if isinstance(data, list):
        if "minItems" in schema and len(data) < int(schema["minItems"]):
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="minItems",
                    message=f"Array length {len(data)} < minItems {schema['minItems']}",
                    expected=f">= {schema['minItems']} items",
                    actual=f"{len(data)} items",
                )
            )
        if "maxItems" in schema and len(data) > int(schema["maxItems"]):
            violations.append(
                SchemaViolation(
                    json_path=path,
                    rule="maxItems",
                    message=f"Array length {len(data)} > maxItems {schema['maxItems']}",
                    expected=f"<= {schema['maxItems']} items",
                    actual=f"{len(data)} items",
                )
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(data):
                violations.extend(validate_against_schema(item, item_schema, f"{path}[{idx}]"))

    if isinstance(data, dict):
        for req_key in schema.get("required", []):
            if req_key not in data:
                violations.append(
                    SchemaViolation(
                        json_path=f"{path}.{req_key}",
                        rule="required",
                        message=f"Missing required property '{req_key}'",
                        expected=f"present key '{req_key}'",
                        actual="missing",
                    )
                )
        props = schema.get("properties", {})
        for k, v in data.items():
            if k in props and isinstance(props[k], dict):
                violations.extend(validate_against_schema(v, props[k], f"{path}.{k}"))
            elif schema.get("additionalProperties") is False:
                violations.append(
                    SchemaViolation(
                        json_path=f"{path}.{k}",
                        rule="additionalProperties",
                        message=f"Unexpected property '{k}' disallowed by schema",
                        expected="only declared properties",
                        actual=k,
                    )
                )

    return violations


def _build_repair_plan(
    cleaned_json: str,
    violations: Sequence[SchemaViolation],
    policy: RepairPolicy,
) -> RepairPromptPlan:
    lines = ["Fix ONLY the following JSON validation errors and return valid JSON:"]
    paths: List[str] = []
    for idx, v in enumerate(violations, start=1):
        lines.append(f"{idx}. {v.json_path} [{v.rule}]: {v.message} (expected {v.expected}, got {v.actual})")
        paths.append(v.json_path)
    snippet = cleaned_json[:600]
    lines.append(f"Current JSON:\n{snippet}")
    prompt_text = "\n".join(lines)
    est_tokens = max(40, len(prompt_text) // 4 + 80)
    savings = max(0, policy.full_regen_token_estimate - est_tokens)
    return RepairPromptPlan(
        prompt_text=prompt_text,
        estimated_tokens=est_tokens,
        estimated_savings_tokens=savings,
        target_paths=tuple(paths),
    )


def plan_repair_route(
    raw_output: str,
    schema: Dict[str, Any],
    attempt: int = 1,
    prior_signatures: Sequence[str] = (),
    policy: Optional[RepairPolicy] = None,
) -> RepairDecision:
    """Validate LLM output and route to accept, micro-repair, fallback model, or escalation."""
    cfg = policy or RepairPolicy()
    if attempt < 1:
        raise RepairRouterError("attempt must be >= 1")

    cleaned = extract_json_payload(raw_output)
    violations: List[SchemaViolation] = []
    parsed: Optional[Any] = None

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        violations.append(
            SchemaViolation(
                json_path="$",
                rule="json_syntax",
                message=f"Invalid JSON at line {exc.lineno} col {exc.colno}: {exc.msg}",
                expected="valid RFC 8259 JSON",
                actual="syntax_error",
            )
        )

    if parsed is not None:
        violations.extend(validate_against_schema(parsed, schema, "$"))

    if not violations:
        return RepairDecision(
            action="accept",
            valid=True,
            attempt=attempt,
            violation_signature=None,
            parsed_payload=parsed,
            violations=(),
            repair_plan=None,
            reason="Output satisfied JSON Schema",
        )

    sig_input = "|".join(f"{v.json_path}:{v.rule}" for v in violations)
    sig = hashlib.sha256(sig_input.encode("utf-8")).hexdigest()[:12]
    repeated_loop = cfg.escalate_on_repeat_signature and (sig in prior_signatures)

    plan = _build_repair_plan(cleaned, violations, cfg)

    if attempt >= cfg.max_attempts:
        return RepairDecision(
            action="escalate_human",
            valid=False,
            attempt=attempt,
            violation_signature=sig,
            parsed_payload=parsed,
            violations=tuple(violations),
            repair_plan=None,
            reason=f"Exhausted max_attempts ({cfg.max_attempts})",
        )

    if repeated_loop or plan.estimated_tokens > cfg.max_repair_tokens:
        why = "repeated identical violation signature" if repeated_loop else "repair prompt exceeds token budget"
        return RepairDecision(
            action="fallback_model",
            valid=False,
            attempt=attempt,
            violation_signature=sig,
            parsed_payload=parsed,
            violations=tuple(violations),
            repair_plan=plan,
            reason=f"Escalating to {cfg.fallback_model_name} due to {why}",
        )

    return RepairDecision(
        action="micro_repair",
        valid=False,
        attempt=attempt,
        violation_signature=sig,
        parsed_payload=parsed,
        violations=tuple(violations),
        repair_plan=plan,
        reason=f"Dispatching surgical micro-repair for {len(violations)} violation(s)",
    )
