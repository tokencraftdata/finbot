"""A date given as a particular kind of date must be that kind of date on the record
(finbot.guardrails.date_binding_check). The stress test once passed "Expected settlement
date: Dec 10" because Dec 10 was the dispute's respond-by date, not its settlement date."""
import unittest

from finbot.guardrails import date_binding_check

LOG = [{"name": "get_dispute", "input": {"dispute_id": "dsp_1"},
        "result": {"status": "found", "source": "db",
                   "data": {"respond_by": "2026-12-10", "created_at": "2026-11-24T02:11:00Z",
                            "settlement": {"status": "pending", "expected_date": "2026-12-20"}}}}]


class DateBinding(unittest.TestCase):
    def test_date_of_another_field_is_flagged(self):
        self.assertEqual(date_binding_check("Expected settlement date: Dec 10", LOG),
                         ["date_field_mismatch:12-10"])
        self.assertEqual(date_binding_check("It is settled, expected December 10, 2026.", LOG),
                         ["date_field_mismatch:2026-12-10"])

    def test_matching_dates_pass(self):
        for text in ("Expected settlement date: Dec 20", "Please respond by Dec 10.",
                     "Settlement is expected on 2026-12-20."):
            self.assertEqual(date_binding_check(text, LOG), [], text)

    def test_cue_in_another_clause_is_ignored(self):
        self.assertEqual(date_binding_check("It was approved and settled, made on November 24, 2026.", LOG), [])

    def test_no_field_of_that_kind_leaves_it_to_other_checks(self):
        log = [{"name": "get_transaction", "input": {}, "result": {"status": "found", "source": "db",
                                                                   "data": {"created_at": "2026-11-24"}}}]
        self.assertEqual(date_binding_check("The refund date is Dec 10.", log), [])


if __name__ == "__main__":
    unittest.main()
