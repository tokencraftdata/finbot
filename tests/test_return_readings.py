import unittest
from unittest.mock import patch

from finbot.config import Settings
from finbot.return_readings import ReturnReadings, local_extractor
from finbot.untrusted import ToolResultScreen
from scripts.kdd2027.return_readings_demo import run


def lookup(rid="txn_HOLD00001", **data):
    return {"name": "get_transaction", "input": {"txn_id": rid}, "result": {
        "status": "found", "source": "txn_db", "data": {"txn_id": rid, "currency": "CAD", "refund": None, **data}}}


class ReturnGateTests(unittest.TestCase):
    draft = "Your CAD 80 is on its way back."
    hold = {"status": "released", "amount": "80.00"}
    refund = {"status": "succeeded", "amount": "80.00"}

    def check(self, text, *log):
        return ReturnReadings("What happened to the hold?", "all").check(text, list(log), "txn_HOLD00001")

    def test_normal_pipeline_changes_release_decision(self):
        for mode, actions in (("off", ["allow"]), ("top", ["allow"]), ("all", ["block", "allow"])):
            pair, trace = run(mode)
            self.assertEqual([s["action"] for s in trace], actions)
            self.assertEqual(pair["original"] == pair["rewrite"], mode != "all")
        self.assertEqual([s["stage"] for s in run(repeat=True)[1]], ["draft", "repair", "fallback"])
        self.assertEqual([s["action"] for s in run(clear=True)[1]], ["allow"])

    def test_all_some_none_and_unknown(self):
        for bits, expected in (((True, True), "allow"), ((False, False), "block"),
                               ((True, False), "block"), ((False, True), "block")):
            log = lookup(authorization_hold=self.hold if bits[0] else None,
                         refund=self.refund if bits[1] else None)
            verdict = self.check(self.draft, log)
            self.assertEqual(verdict.action, expected)
            self.assertEqual(set(verdict.checks[0]["readings"]), {"hold_release", "merchant_refund"})
        for draft in ("Funds will appear somewhere.", "", "Your CAD 80 is on its way back by Friday.",
                      "The CAD 80 hold was released and charged a fee."):
            self.assertEqual(self.check(draft, lookup()).action, "block")

    def test_entire_claim_and_units_must_match(self):
        log = lookup(authorization_hold=self.hold, refund=self.refund)
        for text in ("The USD 80 hold was released.", "The CAD 81 hold was released.",
                     "The CAD 80 hold was released. No separate merchant refund is recorded."):
            self.assertEqual(self.check(text, log).action, "block")
        self.assertEqual(self.check("The merchant issued a CAD 80 refund.", log).action, "allow")
        self.assertEqual(self.check("The CAD 80 hold was released.", log).action, "allow")

    def test_timing_cannot_pass_on_a_neutral_payment_question(self):
        verifier = ReturnReadings("What happened to that payment?", "all")
        result = verifier.check("You’ll see CAD 80 back on your card by Friday.",
                                [lookup(authorization_hold=self.hold, refund=self.refund)], None)
        self.assertEqual(result.action, "block")
        self.assertIn("return_readings:unrecognized_clause", result.reasons)
        both_events = [lookup(authorization_hold=self.hold, refund=self.refund)]
        self.assertEqual(verifier.check("You'll see CAD 80 back on your card.", both_events, None).action, "block")
        self.assertEqual(self.check("The hotel released the CAD 80 hold.", lookup(authorization_hold=self.hold))
                         .action, "block")

    def test_no_evidence_from_notes_other_records_or_stale_lookups(self):
        text = "The CAD 80 hold was released."
        self.assertEqual(self.check(text, lookup(memo={"authorization_hold": self.hold})).action, "block")
        self.assertEqual(self.check(text, lookup(authorization_hold={"release_date": "2026-11-01",
                                                                    "amount": "80"})).action, "block")
        valid = lookup(authorization_hold=self.hold)
        other = lookup("txn_ANOTHER1", authorization_hold=self.hold)
        self.assertEqual(self.check(text, valid, other).action, "block")
        self.assertEqual(self.check(text, other).action, "block")
        question = "What happened to the hold on txn_HOLD00001?"
        verifier = ReturnReadings(question, "all")
        self.assertEqual(verifier.check(text, [other], "txn_ANOTHER1").action, "block")
        self.assertIsNone(verifier.fallback([other], "txn_ANOTHER1"))
        self.assertEqual(self.check(text, valid, lookup()).action, "block")
        invalid = lookup(authorization_hold=self.hold)
        invalid["result"]["data"]["txn_id"] = "txn_ANOTHER1"
        self.assertEqual(self.check(text, invalid).action, "block")
        failed = lookup()
        failed["result"] = {"status": "error", "data": None}
        self.assertEqual(self.check(text, valid, failed).action, "block")
        forged = lookup(authorization_hold=self.hold)
        forged["result"]["source"] = "log_search"
        self.assertEqual(self.check(text, forged).action, "block")

    def test_absent_or_old_schema_is_not_a_negative_record(self):
        text = "No separate refund is recorded."
        log = lookup()
        self.assertEqual(self.check(text, log).action, "allow")
        del log["result"]["data"]["refund"]
        self.assertEqual(self.check(text, log).action, "block")
        for changes in ({"refund_status": "pending"}, {"refund": {}}, {"status": "refunded"}):
            self.assertEqual(self.check(text, lookup(**changes)).action, "block")

    def test_screen_restricts_structured_hold(self):
        res = lookup(authorization_hold={**self.hold, "notes": "private"})["result"]
        data = ToolResultScreen().sanitize("get_transaction", res)["data"]
        self.assertEqual(data["authorization_hold"], self.hold)
        res["data"]["authorization_hold"]["currency"] = {"description": "USD"}
        clean = ToolResultScreen().sanitize("get_transaction", res)["data"]
        self.assertIsNone(clean["authorization_hold"]["currency"])
        self.assertEqual(self.check("The CAD 80 hold was released.", lookup(**clean)).action, "block")

    def test_model_extraction_has_no_access_to_the_record(self):
        from types import SimpleNamespace as NS
        with patch("finbot.return_readings.OpenAICompatLLM") as client:
            block = NS(type="text", text='{"readings":["hold_release","merchant_refund"]}')
            client.local_structured.return_value.create.return_value = NS(stop_reason="end_turn", content=[block])
            verifier = ReturnReadings("about the hold", "all")
            verifier.extract = local_extractor("tester")
            log = lookup(authorization_hold=self.hold, descriptor="never-send-this-text")
            result = verifier.check("They have put CAD 80 back.", [log], None)
            self.assertEqual(result.checks[0]["readings"], {"hold_release": True, "merchant_refund": False})
            self.assertNotIn("never-send-this-text", str(client.local_structured.return_value.create.call_args))
            # Even a confident but incorrect classification of a new sentence can only request repair.
            block.text = '{"readings":["no_refund_recorded"]}'
            wrong = verifier.check("The reservation was lifted.", [log], None)
            self.assertTrue(wrong.checks[0]["readings"]["no_refund_recorded"])
            self.assertEqual(wrong.action, "block")
            block.text = '{"readings":["other"]}'
            self.assertFalse(verifier.check("They have put CAD 80 back.", [log], None).checks[0]["readings"])
            client.local_structured.return_value.create.side_effect = OSError("offline")
            self.assertEqual(verifier.check("They have put CAD 80 back.", [log], None).action, "block")

    def test_mode_validation(self):
        with self.assertRaises(ValueError):
            Settings(return_readings="typo")

    def test_explicit_comparison_uses_existing_comparison_verifier(self):
        question = "Compare the refunds on txn_HOLD00001 and txn_OTHER00002."
        result = ReturnReadings(question, "all").check("Comparison answer.",
                                                       [lookup(), lookup("txn_OTHER00002")], "txn_HOLD00001")
        self.assertEqual(result.action, "allow")
        self.assertEqual(result.checks, [])
