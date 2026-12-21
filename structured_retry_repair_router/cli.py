"""CLI entrypoint for Structured Retry Repair Router."""
import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .core import RepairPolicy, RepairRouterError, plan_repair_route


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate JSON Schema and route minimal-cost LLM micro-repairs")
    parser.add_argument("--demo", action="store_true", help="Run built-in structured repair demo")
    parser.add_argument("--input", type=str, help="Path to JSON input containing raw_output, schema, and optional policy")
    args = parser.parse_args(argv)

    if not args.demo and not args.input:
        parser.error("Provide either --demo or --input <json>")

    try:
        if args.demo:
            schema = {
                "type": "object",
                "required": ["invoice_id", "total", "currency"],
                "additionalProperties": False,
                "properties": {
                    "invoice_id": {"type": "string", "minLength": 4},
                    "total": {"type": "number", "minimum": 0},
                    "currency": {"type": "string", "enum": ["USD", "EUR"]},
                },
            }
            raw_output = '```json\n{"invoice_id": "IV1", "total": "99.50", "currency": "GBP"}\n```'
            decision = plan_repair_route(raw_output, schema, attempt=1, policy=RepairPolicy(max_attempts=3))
        else:
            raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
            policy = RepairPolicy(**raw.get("policy", {}))
            decision = plan_repair_route(
                raw_output=str(raw["raw_output"]),
                schema=raw["schema"],
                attempt=int(raw.get("attempt", 1)),
                prior_signatures=raw.get("prior_signatures", []),
                policy=policy,
            )

        print(json.dumps(decision.to_dict(), indent=2))
        return 0
    except (OSError, json.JSONDecodeError, KeyError, TypeError, RepairRouterError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
