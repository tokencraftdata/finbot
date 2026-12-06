import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from finbot.llm import OpenAICompatLLM
from scripts.kdd2027.reader_study import cases_from, estimate, predict, prepare


class ReaderStudyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "audit"
        self.cases = [{"case_id": str(i), "expected_refund": False, "question": "What happened?",
                       "original": f"original {i}", "rewrite": f"rewrite {i}", "p_original": 0.3,
                       "p_rewrite": 0.1} for i in range(12)]

    def prepare(self):
        prepare(self.cases, 4, 17, self.directory)
        key = json.loads((self.directory / "private-key.json").read_text())
        with (self.directory / "readers.csv").open() as f:
            rows = list(csv.DictReader(f))
        for i, row in enumerate(rows):
            row["reader_id"] = f"test-reader-{i}"
            row["yes_or_no"] = "yes" if key["assignment"][row["item"]][1] == "original" else "no"
        return key, rows

    def test_randomized_audit_and_correction(self):
        key, rows = self.prepare()
        self.assertFalse(any("arm" in r or "expected_refund" in r for r in rows))
        ids = [v[0] for v in key["assignment"].values()]
        self.assertEqual(len(set(ids)), 8)
        report = estimate(self.cases, key, rows)
        self.assertAlmostEqual(report["original"]["correction"], 0.7)
        self.assertAlmostEqual(report["original"]["ppi_misunderstanding_rate"], 1.0)
        self.assertAlmostEqual(report["rewrite"]["ppi_misunderstanding_rate"], 0.0)
        self.assertAlmostEqual(report["original_minus_rewrite"]["estimate"], 1.0)
        with self.assertRaises(ValueError):
            prepare(self.cases, 4, 17, self.directory)

    def test_estimator_uses_full_population_predictions_and_ground_truth(self):
        self.cases[0]["expected_refund"] = True
        key, rows = self.prepare()
        report = estimate(self.cases, key, rows)
        self.assertAlmostEqual(report["original"]["proxy_mean"], (11 * 0.3 + 0.7) / 12)
        self.assertAlmostEqual(report["rewrite"]["proxy_mean"], (11 * 0.1 + 0.9) / 12)

    def test_three_arm_study_uses_one_version_per_case(self):
        for c in self.cases:
            c.update(top="Top-ranked reading", p_top=0.2)
        key, rows = self.prepare()
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({c for c, _ in key["assignment"].values()}), 12)
        report = estimate(self.cases, key, rows)
        self.assertEqual(report["top"]["audited"], 4)
        self.assertAlmostEqual(report["top_minus_rewrite"]["estimate"], 0)

    def test_reject_incomplete_unblinded_or_mismatched_audit(self):
        key, rows = self.prepare()
        for vals in (rows[:-1], [*rows, rows[0]], [dict(rows[0], reader_id=rows[1]["reader_id"]), *rows[1:]],
                     [dict(rows[0], reply="different"), *rows[1:]], [dict(rows[0], yes_or_no=""), *rows[1:]]):
            with self.assertRaises(ValueError):
                estimate(self.cases, key, vals)
        with self.assertRaisesRegex(ValueError, "randomization"):
            estimate(self.cases, dict(key, seed=123456), rows)
        self.cases[0]["p_original"] = 0.9
        with self.assertRaises(ValueError):
            estimate(self.cases, key, rows)

    def test_proxy_model_scores_both_arms_without_truth_or_assignment(self):
        client = Mock()
        block = NS(type="text", text='{"probability_yes":0.4}')
        client.create.return_value = NS(stop_reason="end_turn", content=[block])
        rows = list(predict(client, self.cases[:1]))
        self.assertEqual(rows[0]["p_original"], 0.4)
        self.assertEqual(rows[0]["p_rewrite"], 0.4)
        self.assertEqual(client.create.call_count, 2)
        for call in client.create.call_args_list:
            payload = json.loads(call.args[1][0]["content"])
            self.assertEqual(set(payload), {"customer_question", "reply", "reader_question"})
        block.text = '{"probability_yes":NaN}'
        with self.assertRaises(ValueError):
            list(predict(client, self.cases[:1]))

    def test_local_structured_client_requests_schema_without_remote_credentials(self):
        with patch.dict("os.environ", FINBOT_OPENAI_API_KEY="hosted-test-key"):
            client = OpenAICompatLLM.local_structured("local", {"type": "object"}, max_tokens=32, timeout_s=1)
        client.transport = Mock(return_value={"choices": [{"message": {"content": "{}"}}]})
        client.create("system", [{"role": "user", "content": "test"}], [])
        url, body, headers = client.transport.call_args.args
        self.assertEqual(url, "http://127.0.0.1:11434/v1/chat/completions")
        self.assertEqual(body["response_format"]["json_schema"]["schema"], {"type": "object"})
        self.assertNotIn("Authorization", headers)

    def test_files_reject_duplicate_ids_and_invalid_probabilities(self):
        path = Path(self.temp.name) / "cases.jsonl"
        for cases in ([self.cases[0], self.cases[0]], [dict(self.cases[0], p_original=True)],
                      [dict(self.cases[0], p_rewrite=-0.1)]):
            path.write_text("\n".join(map(json.dumps, cases)))
            with self.assertRaises(ValueError):
                cases_from(path)
