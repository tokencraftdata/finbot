"""Run the two security agents offline: triage an alert, hand off to access review, try a write.

    python scripts/secops_demo.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finbot.agentkit import Platform  # noqa: E402
from finbot.agents.secops import ScriptedSecOps, SecurityData, access_review_spec, triage_spec  # noqa: E402
from finbot.approvals import TicketApprover  # noqa: E402
from finbot.security import Principal  # noqa: E402
from finbot.tickets import DONE, OPEN, InMemoryTickets, TicketDesk  # noqa: E402


def main() -> None:
    data, model = SecurityData(), ScriptedSecOps()
    platform = Platform()
    tickets = InMemoryTickets()                    # DynamoTickets in production: the desk and every pod share it
    desk = TicketDesk(tickets)
    triage = platform.register(triage_spec(data), model, approver=TicketApprover(tickets, events=platform.events))
    review = platform.register(access_review_spec(data), model)
    analyst = Principal("ana", "sec_alpha", "analyst")
    on_call = Principal("oli", "sec_alpha", "on_call")
    lead = Principal("lee", "sec_alpha", "admin")  # may resolve tickets; the analyst who asked may not

    def say(label: str, turn) -> None:
        tools = [f"{t['name']}:{t['status']}" for t in turn.tools_called]
        print(f"\n[{label}] blocked_by={turn.blocked_by} tools={tools}")
        print("  " + turn.answer)

    s = triage.new_session(analyst)
    say("analyst: triage", triage.ask(s, "what is alr_7H2K9QDM about?", analyst))
    say("analyst: alert with planted text", triage.ask(s, "and alr_3N7L0GHE?", analyst))
    say("analyst: another organisation's alert", triage.ask(s, "show me alr_8R4V6YUP", analyst))
    say("analyst: verdict, held for approval", triage.ask(s, "mark alr_5X9B2MKC as benign", analyst))
    ticket = desk.list(lead, OPEN)[0]
    print(f"\n  ticket {ticket.id}: {ticket.request_text} {ticket.facts['args']}")
    desk.resolve(lead, ticket.id, DONE, "checked the alert: a known scanner")
    print(f"  approved by {lead.subject}")
    say("analyst: a different verdict is not covered", triage.ask(s, "mark alr_5X9B2MKC as true_positive", analyst))
    say("analyst: the approved verdict runs", triage.ask(s, "mark alr_5X9B2MKC as benign", analyst))
    say("analyst: once only", triage.ask(s, "mark alr_5X9B2MKC as benign", analyst))
    r = platform.hand_off(s, "access_review", analyst)
    say("hand-off to access review", review.ask(r, "what can user_ravi.k reach?", analyst))
    o = triage.new_session(on_call)
    say("on-call: may look", triage.ask(o, "what is alr_9P3C6VBN about?", on_call))
    say("on-call: may not file a verdict", triage.ask(o, "mark alr_9P3C6VBN as benign", on_call))


if __name__ == "__main__":
    main()
