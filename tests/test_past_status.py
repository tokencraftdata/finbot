"""A transient status in the past tense needs the record's history behind it."""
from finbot.domains.checks import domain_check


def _log(data):
    return [{"name": "get_subscription", "input": {"subscription_id": "sub_1"},
             "result": {"status": "found", "data": data}}]


ACTIVE = {"subscription_id": "sub_1", "plan": "pro", "status": "active", "currency": "USD", "price": 10}


def test_past_trial_without_history_is_flagged():
    reasons = domain_check("Your subscription was on trial.", _log(ACTIVE))
    assert any(r.startswith("past_status_unsupported") for r in reasons)


def test_past_trial_with_history_passes():
    data = {**ACTIVE, "last_invoice": {"status": "paid", "note": "first invoice after trialing ended"}}
    reasons = domain_check("Your subscription was on trial.", _log(data))
    assert not any(r.startswith("past_status_unsupported") for r in reasons)


def test_current_status_in_past_tense_passes():
    assert domain_check("Your subscription was active when the invoice ran.", _log(ACTIVE)) == []


def test_present_tense_unchanged():
    assert any(r.startswith("status_mismatch") for r in domain_check("Your subscription is paused.", _log(ACTIVE)))
