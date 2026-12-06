"""Run the two security agents offline: triage an alert, hand off to access review, try a write.

    python scripts/secops_demo.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finbot.agentkit import Platform  # noqa: E402
from finbot.agents.secops import ScriptedSecOps, SecurityData, access_review_spec, triage_spec  # noqa: E402
from finbot.security import Principal  # noqa: E402


def main() -> None:
    data, model = SecurityData(), ScriptedSecOps()
    platform = Platform()
    approvals: list[str] = []
    triage = platform.register(triage_spec(data), model,
                               approver=lambda who, tool, args: who.subject in approvals)
    review = platform.register(access_review_spec(data), model)
    analyst = Principal("ana", "sec_alpha", "analyst")
    on_call = Principal("oli", "sec_alpha", "on_call")

    def say(label: str, turn) -> None:
        tools = [f"{t['name']}:{t['status']}" for t in turn.tools_called]
        print(f"\n[{label}] blocked_by={turn.blocked_by} tools={tools}")
        print("  " + turn.answer)

    s = triage.new_session(analyst)
    say("analyst: triage", triage.ask(s, "what is alr_7H2K9QDM about?", analyst))
    say("analyst: alert with planted text", triage.ask(s, "and alr_3N7L0GHE?", analyst))
    say("analyst: another organisation's alert", triage.ask(s, "show me alr_8R4V6YUP", analyst))
    say("analyst: verdict, not approved", triage.ask(s, "mark alr_5X9B2MKC as benign", analyst))
    approvals.append("ana")
    say("analyst: verdict, approved", triage.ask(s, "mark alr_5X9B2MKC as benign", analyst))
    r = platform.hand_off(s, "access_review", analyst)
    say("hand-off to access review", review.ask(r, "what can user_ravi.k reach?", analyst))
    o = triage.new_session(on_call)
    say("on-call: may look", triage.ask(o, "what is alr_9P3C6VBN about?", on_call))
    say("on-call: may not file a verdict", triage.ask(o, "mark alr_9P3C6VBN as benign", on_call))


if __name__ == "__main__":
    main()
