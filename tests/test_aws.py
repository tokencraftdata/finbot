"""Every AWS client is made in finbot/aws.py, with a deadline."""
import pathlib
import re
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from finbot import aws  # noqa: E402


class Config:
    def __init__(self, **kw):
        self.kw = kw


def fake_boto3(made):
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda service, **kw: made.append((service, kw)) or object()
    botocore, config = types.ModuleType("botocore"), types.ModuleType("botocore.config")
    config.Config = Config
    return {"boto3": boto3, "botocore": botocore, "botocore.config": config}


class Deadlines(unittest.TestCase):
    def make(self, *a, **kw):
        made = []
        with mock.patch.dict(sys.modules, fake_boto3(made)):
            aws.client(*a, **kw)
        (service, given), = made
        return service, given, given["config"].kw

    def test_every_client_has_a_connect_and_read_limit_and_counted_attempts(self):
        for service in [*aws.DEADLINES, "bedrock-agent-runtime"]:
            _, _, cfg = self.make(service, "us-east-1")
            connect, read, tries = aws.DEADLINES.get(service, aws.DEFAULT)
            self.assertEqual((cfg["connect_timeout"], cfg["read_timeout"]), (connect, read))
            self.assertEqual(cfg["retries"], {"mode": "standard", "total_max_attempts": tries})

    def test_the_worst_case_of_a_store_call_fits_inside_a_turn(self):
        from finbot.config import Settings
        connect, read, tries = aws.DEADLINES["dynamodb"]
        self.assertLess((connect + read) * tries, Settings().turn_deadline_s)

    def test_the_model_call_is_not_retried_under_the_orchestrator(self):
        self.assertEqual(aws.DEADLINES["bedrock-runtime"][2], 1)

    def test_a_caller_may_choose_its_own_and_pass_credentials(self):
        service, given, cfg = self.make("dynamodb", "eu-west-1", read_s=1, attempts=6, mode="adaptive",
                                        aws_session_token="t")
        self.assertEqual((service, given["region_name"], given["aws_session_token"]), ("dynamodb", "eu-west-1", "t"))
        self.assertEqual((cfg["read_timeout"], cfg["retries"]), (1, {"mode": "adaptive", "total_max_attempts": 6}))

    def test_no_region_is_left_to_the_environment(self):
        self.assertIsNone(self.make("s3", "")[1]["region_name"])


class OnePlace(unittest.TestCase):
    def test_no_client_is_made_anywhere_else(self):
        made = re.compile(r"\bboto3\s*\.\s*(client|resource)\s*\(")
        elsewhere = [str(p.relative_to(ROOT)) for p in (ROOT / "finbot").rglob("*.py")
                     if p.name != "aws.py" and made.search(p.read_text())]
        self.assertEqual(elsewhere, [])

    def test_adapters_get_their_client_from_it(self):
        made = []
        with mock.patch.dict(sys.modules, fake_boto3(made)):
            from finbot.llm import ConverseLLM
            from finbot.queue import SqsQueue
            SqsQueue("q.fifo", "d.fifo", "us-east-1")
            ConverseLLM("model")
        self.assertEqual([s for s, _ in made], ["sqs", "bedrock-runtime"])
        self.assertTrue(all("config" in kw for _, kw in made))


if __name__ == "__main__":
    unittest.main()
