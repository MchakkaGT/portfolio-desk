import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from robinhood_review import bull_bear


class BullBearModelTests(unittest.TestCase):
    def test_protocol_fingerprints_actual_response_schema(self):
        original = bull_bear.protocol_hash()
        with patch.object(bull_bear, "response_schema", return_value={"type": "string"}):
            self.assertNotEqual(bull_bear.protocol_hash(), original)

    def test_equal_model_schema_limits_and_frozen_payload(self):
        context = {"as_of": "2026-12-07T15:30:05Z", "input": {"ticker": "XYZ", "investment_evidence": {"slope": 2}}}
        calls = []

        def fixture(command, **kwargs):
            schema = Path(command[command.index("--output-schema") + 1]).read_text()
            Path(command[command.index("--output-last-message") + 1]).write_text('{"ticker":"XYZ","strategy":"pass"}')
            calls.append((command[-1], command[2:command.index("--output-schema")], json.loads(schema),
                          kwargs["input"], kwargs["timeout"]))
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "type": "turn.completed", "usage": {"input_tokens": 1500, "output_tokens": 700}
            }), "")

        with (patch.object(bull_bear, "codex_executable", return_value="codex"),
              patch.object(bull_bear.subprocess, "run", side_effect=fixture)):
            for arm in bull_bear.PROMPTS:
                output, receipt = bull_bear.analyze(context, arm=arm)
                self.assertEqual(output["strategy"], "pass")
                self.assertEqual(receipt["tokens"]["output_tokens"], 700)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1:], calls[1][1:])
        self.assertEqual(calls[1][0], calls[0][0] + bull_bear.DEBATE)
        self.assertIn("features.multi_agent_v2=false", calls[0][1])
        self.assertIn("trade_assessment", calls[0][2]["required"])

    def test_output_over_review_limit_leaves_usage_without_decision(self):
        def fixture(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text('{"ticker":"XYZ"}')
            stdout = json.dumps({"type": "turn.completed", "usage": {"output_tokens": 4001}})
            return subprocess.CompletedProcess(command, 0, stdout, "")

        with (patch.object(bull_bear, "codex_executable", return_value="codex"),
              patch.object(bull_bear.subprocess, "run", side_effect=fixture) as run):
            output, usage = bull_bear.analyze({}, arm="enhanced")
        self.assertIsNone(output)
        self.assertEqual(usage["status"], "output_budget_exceeded")
        self.assertEqual(usage["tokens"]["output_tokens"], 4001)
        run.assert_called_once()
