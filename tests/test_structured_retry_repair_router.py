import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from structured_retry_repair_router import (
    RepairPolicy,
    RepairRouterError,
    plan_repair_route,
)
from structured_retry_repair_router.cli import main as cli_main


class TestStructuredRetryRepairRouter(unittest.TestCase):
    def setUp(self):
        self.schema = {
            "type": "object",
            "required": ["id", "items"],
            "additionalProperties": False,
            "properties": {
                "id": {"type": "string", "minLength": 3},
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["sku", "qty"],
                        "properties": {
                            "sku": {"type": "string"},
                            "qty": {"type": "integer", "minimum": 1},
                        },
                    },
                },
            },
        }

    def test_accepts_valid_fenced_json(self):
        raw = '```json\n{"id": "ORD-1", "items": [{"sku": "A1", "qty": 2}]}\n```'
        dec = plan_repair_route(raw, self.schema, attempt=1)
        self.assertEqual(dec.action, "accept")
        self.assertTrue(dec.valid)
        self.assertEqual(dec.parsed_payload["id"], "ORD-1")

    def test_extracts_nested_json_path_violations_for_micro_repair(self):
        raw = '{"id": "OK1", "items": [{"sku": "A1", "qty": 0}]}'
        dec = plan_repair_route(raw, self.schema, attempt=1, policy=RepairPolicy(max_attempts=3))
        self.assertEqual(dec.action, "micro_repair")
        self.assertEqual(dec.violations[0].json_path, "$.items[0].qty")
        self.assertIn("$.items[0].qty", dec.repair_plan.prompt_text)
        self.assertGreater(dec.repair_plan.estimated_savings_tokens, 0)

    def test_repeated_signature_triggers_fallback_model(self):
        raw = '{"id": "X", "items": []}'
        first = plan_repair_route(raw, self.schema, attempt=1)
        second = plan_repair_route(raw, self.schema, attempt=2, prior_signatures=[first.violation_signature])
        self.assertEqual(second.action, "fallback_model")

    def test_max_attempts_escalates_to_human_and_handles_syntax_error(self):
        dec = plan_repair_route("{bad json", self.schema, attempt=3, policy=RepairPolicy(max_attempts=3))
        self.assertEqual(dec.action, "escalate_human")
        self.assertEqual(dec.violations[0].rule, "json_syntax")

    def test_invalid_policy_raises(self):
        with self.assertRaises(RepairRouterError):
            RepairPolicy(max_attempts=0)

    def test_cli_demo_and_input(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--demo"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["action"], "micro_repair")
        self.assertEqual(len(out["violations"]), 3)

        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "repair.json"
            inp.write_text(
                json.dumps(
                    {
                        "raw_output": '{"name": "agent"}',
                        "schema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}},
                    }
                ),
                encoding="utf-8",
            )
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc2 = cli_main(["--input", str(inp)])
            self.assertEqual(rc2, 0)
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(parsed["action"], "accept")


if __name__ == "__main__":
    unittest.main()
