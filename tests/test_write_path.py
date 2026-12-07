"""A write is made once and its record is true, when time passes inside a turn: an approval that
takes a minute, a token that runs out, a session that reaches its expiry, a busy tool pod, a slow
model. Each case runs on both stores."""
import dataclasses
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_agentkit import Script, calls, text  # noqa: E402
from test_layers import Clock  # noqa: E402

from finbot.agent_service import AgentService  # noqa: E402
from finbot.agentkit import CHANGED_THEN_ENDED, Platform  # noqa: E402
from finbot.agents.secops import SecurityData, triage_spec  # noqa: E402
from finbot.security import HmacJwtVerifier  # noqa: E402
from finbot.security_gateway import SecurityEvents  # noqa: E402
from finbot.store import SessionStore, StaleWrite  # noqa: E402
from finbot.store_dynamo import DynamoSessionStore, InMemoryDynamo  # noqa: E402
from finbot.tool_runner import remote  # noqa: E402

NOTE = calls(("add_triage_note", {"alert_id": "alr_7H2K9QDM", "verdict": "benign"}))
ASK = "mark alr_7H2K9QDM benign"
STORES = {"sqlite": lambda clock: SessionStore(clock=clock),
          "dynamo": lambda clock: DynamoSessionStore(InMemoryDynamo(), clock=clock)}


class Case:
    def __init__(self, kind, model, approver=lambda *a: True, handler=None, **service):
        self.clock, self.data = Clock(), SecurityData()
        self.store = STORES[kind](self.clock)
        self.verifier = HmacJwtVerifier(os.urandom(24).hex(), clock=self.clock)
        self.events = SecurityEvents(keep=True, clock=self.clock)
        platform = Platform(events=self.events, clock=self.clock)
        agent = platform.register(triage_spec(self.data), model, approver=approver)
        if handler:
            agent.tools["add_triage_note"] = dataclasses.replace(agent.tools["add_triage_note"], handler=handler)
        self.service = AgentService(platform, self.store, self.verifier, worker_id="w1", **service)
        self.token = self.sign_in()
        self.session = self.service.start(self.token, "triage")

    def sign_in(self):
        return self.verifier.issue({"sub": "ana", "tenant_id": "sec_alpha", "role": "analyst"})

    def send(self, text_=ASK, msg="msg-0001"):
        return self.service.send(self.token, "triage", self.session, msg, text_)

    def journal(self, msg="msg-0001"):
        return [a["status"] for a in self.store.actions_of(self.session, msg)]

    def unknown_events(self):
        return [e["reasons"] for e in self.events.events if e["class"] == "write_outcome_unknown"]


def on_each_store(test):
    def run(self):
        for kind in STORES:
            with self.subTest(store=kind):
                test(self, kind)
    return run


class TimePassesInATurn(unittest.TestCase):
    @on_each_store
    def test_a_session_taken_while_approval_was_waited_for_gets_no_write(self, kind):
        def approver(caller, tool, args, kind=kind):
            case.clock.t += 61                                  # a person takes a minute
            case.store.claim(case.session, "other-run", 60)     # a resend, on another pod, took over
            return True
        case = Case(kind, Script(NOTE, text("ok")), approver=approver)
        with self.assertRaises(StaleWrite):
            case.send()
        self.assertEqual(case.data.notes, [])
        self.assertEqual(case.unknown_events(), [])             # nothing was made: not an unknown write

    @on_each_store
    def test_a_token_that_ends_during_a_write_leaves_a_turn_that_says_a_change_was_made(self, kind):
        def slow(caller, args):
            case.clock.t += 1000
            return case.data.add_note(caller, args)
        case = Case(kind, Script(NOTE, text("ok")), handler=slow, lease_s=5000)
        out = case.send()
        self.assertEqual((out["answer"], out["blocked_by"]), (CHANGED_THEN_ENDED, "identity"))
        self.assertEqual(out["tools"], [{"name": "add_triage_note", "status": "found"}])
        self.assertEqual((len(case.data.notes), case.journal()), (1, ["succeeded"]))
        history = case.store.load(case.session)[1]["history"]
        self.assertEqual([m["content"] for m in history], [ASK, CHANGED_THEN_ENDED])

    @on_each_store
    def test_a_turn_that_began_before_the_session_expired_records_its_write_and_commits(self, kind):
        def slow(caller, args):
            case.clock.t += 20
            return case.data.add_note(caller, args)
        case = Case(kind, Script(NOTE, text("ok")), handler=slow)
        case.clock.t += 1790                                    # ten seconds before the idle expiry
        case.token = case.sign_in()
        out = case.send()
        self.assertIsNone(out["blocked_by"])
        self.assertEqual((len(case.data.notes), case.journal()), (1, ["succeeded"]))

    @on_each_store
    def test_a_write_left_pending_by_a_run_that_stopped_is_listed_as_unknown(self, kind):
        case = Case(kind, Script(text("ok")))
        run = "w1:r1"
        case.store.claim(case.session, run, 60)
        case.store.begin_turn(case.session, "msg-0001", run, ASK)
        case.store.begin_action("op1", case.session, "msg-0001", "add_triage_note", {}, run)
        self.assertEqual(case.store.unknown_actions(case.session), [])          # its run still holds the session
        case.store.release(case.session, run)
        self.assertEqual([a["op_id"] for a in case.store.unknown_actions(case.session)], ["op1"])

    @on_each_store
    def test_a_tool_pod_that_did_not_run_the_call_leaves_a_write_recorded_as_not_made(self, kind):
        for reply in ((503, b'{"error": "busy"}'), (403, b"{}"), (401, b"{}")):
            send = lambda body, grant, reply=reply: reply  # noqa: E731
            case = Case(kind, Script(NOTE, text("I could not record it.")),
                        handler=remote("http://tool:8080/v1/tools/add_triage_note", send=send))
            out = case.send()
            self.assertEqual(out["tools"], [{"name": "add_triage_note", "status": "refused"}])
            self.assertEqual((case.journal(), case.unknown_events()), (["failed"], []))
            self.assertEqual(case.service.unknown_writes(case.session), [])

    @on_each_store
    def test_a_tool_pod_error_that_does_not_say_busy_leaves_the_outcome_unknown(self, kind):
        send = lambda body, grant: (503, b"upstream connect error")  # noqa: E731
        case = Case(kind, Script(NOTE, text("I could not record it.")),
                    handler=remote("http://tool:8080/v1/tools/add_triage_note", send=send))
        case.send()
        self.assertEqual(case.journal(), ["unknown"])

    @on_each_store
    def test_a_turn_whose_lease_ran_out_with_no_other_run_still_commits(self, kind):
        class Slow:
            asked = 0

            def create(self, system, messages, tools):
                Slow.asked += 1
                case.clock.t += 61                              # longer than the lease
                return text("Give me an alert id.")
        case = Case(kind, Slow())
        first = case.send("hello there")
        self.assertIsNone(first["blocked_by"])
        self.assertTrue(case.send("hello there")["deduplicated"])
        self.assertEqual(Slow.asked, 1)

    @on_each_store
    def test_a_turn_whose_session_was_taken_does_not_commit(self, kind):
        class Slow:
            def create(self, system, messages, tools):
                case.clock.t += 61
                case.store.claim(case.session, "other-run", 60)
                return text("Give me an alert id.")
        case = Case(kind, Slow())
        with self.assertRaises(StaleWrite):
            case.send("hello there")


if __name__ == "__main__":
    unittest.main()
