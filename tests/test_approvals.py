"""Approval that lasts: one person's yes, for one exact change, for a limited time, used once."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_agentkit import Script, calls, text  # noqa: E402
from test_layers import Clock  # noqa: E402

from finbot.agent_service import AgentService  # noqa: E402
from finbot.agentkit import Platform  # noqa: E402
from finbot.agents.secops import ScriptedSecOps, SecurityData, triage_spec  # noqa: E402
from finbot.approvals import USED, TicketApprover  # noqa: E402
from finbot.security import Forbidden, HmacJwtVerifier, Principal  # noqa: E402
from finbot.security_gateway import SecurityEvents  # noqa: E402
from finbot.store import SessionStore, StaleWrite  # noqa: E402
from finbot.tickets import DONE, OPEN, REJECTED, InMemoryTickets, JsonFileTickets, TicketDesk  # noqa: E402

ANA = Principal("ana", "sec_alpha", "analyst")
LEAD = Principal("lee", "sec_alpha", "admin")             # may resolve tickets in this tenant
BENIGN = "mark alr_5X9B2MKC as benign"


class Case(unittest.TestCase):
    def setUp(self):
        self.clock, self.data, self.tickets = Clock(), SecurityData(), InMemoryTickets()
        self.events = SecurityEvents(keep=True, clock=self.clock)
        self.desk = TicketDesk(self.tickets, clock=self.clock)
        self.agent = self.build()
        self.session = self.agent.new_session(ANA)

    def build(self, tickets=None, ttl_s=900.0):
        approver = TicketApprover(tickets or self.tickets, ttl_s=ttl_s, events=self.events, clock=self.clock)
        return Platform(events=self.events, clock=self.clock).register(
            triage_spec(self.data), ScriptedSecOps(), approver=approver)

    def ask(self, words=BENIGN, session=None, who=ANA, agent=None):
        turn = (agent or self.agent).ask(session or self.session, words, who)
        return [t["status"] for t in turn.tools_called]

    def ticket(self, status=None):
        found = [t for t in self.tickets.all() if status in (None, t.status)]
        self.assertEqual(len(found), 1, [(t.id, t.status) for t in self.tickets.all()])
        return found[0]

    def approve(self, by=LEAD):
        return self.desk.resolve(by, self.ticket(OPEN).id, DONE, "checked the alert; benign")

    def reasons(self):
        return [e["decision"] for e in self.events.events if e["class"] == "approval"]


class OneApproval(Case):
    def test_a_change_waits_for_a_person_and_then_runs_once(self):
        self.assertEqual((self.ask(), self.data.notes), (["refused"], []))
        t = self.ticket(OPEN)
        self.assertEqual((t.requested_by, t.kind, t.facts["args"]["verdict"]),
                         ("ana", "approval:triage.add_triage_note", "benign"))
        self.assertIn(f"reference {t.id}", json.dumps(self.session.history))    # the model is given the ticket
        self.approve()
        self.assertEqual((self.ask(), len(self.data.notes)), (["found"], 1))
        self.assertEqual(self.ticket().status, USED)
        used = [e for e in self.events.events if e["decision"] == "approval_used"]
        self.assertEqual([(e["approver"], e["ticket"]) for e in used], [("lee", t.id)])
        # the same change again needs a new yes: the ticket is open again, nothing ran
        self.assertEqual((self.ask(), len(self.data.notes), self.ticket().status), (["refused"], 1, OPEN))

    def test_the_person_who_asked_cannot_approve_and_nor_can_another_organisation(self):
        self.ask()
        for who in (Principal("ana", "sec_alpha", "admin"), Principal("eve", "sec_beta", "admin"), ANA):
            with self.assertRaises(Forbidden):
                self.desk.resolve(who, self.ticket().id, DONE, "fine by me")
        self.assertEqual((self.ask(), self.data.notes), (["refused"], []))

    def test_a_done_ticket_that_names_the_requester_as_approver_is_not_an_approval(self):
        self.ask()
        t = self.ticket()
        self.tickets.put(type(t)(**{**t.__dict__, "status": DONE, "assignee": "ana", "resolved": self.clock()}))
        self.assertEqual((self.ask(), self.data.notes), (["refused"], []))
        self.assertIn("approval_by_requester", self.reasons())

    def test_an_approval_does_not_cover_other_arguments_another_session_or_another_person(self):
        self.ask()
        self.approve()
        self.assertEqual(self.ask("mark alr_5X9B2MKC as true_positive"), ["refused"])     # another verdict
        self.assertEqual(self.ask("mark alr_7H2K9QDM as benign"), ["refused"])            # another alert
        self.assertEqual(self.ask(session=self.agent.new_session(ANA)), ["refused"])      # another session
        bo = Principal("bo", "sec_alpha", "analyst")
        self.assertEqual(self.ask(session=self.agent.new_session(bo), who=bo), ["refused"])
        self.assertEqual((self.data.notes, len(self.tickets.all())), ([], 5))
        self.assertEqual((self.ask(), len(self.data.notes)), (["found"], 1))              # the approved one still runs

    def test_an_approval_runs_out(self):
        self.ask()
        self.approve()
        self.clock.t += 901
        self.assertEqual((self.ask(), self.data.notes, self.ticket().status), (["refused"], [], OPEN))
        self.assertIn("approval_expired", self.reasons())
        self.approve()
        self.assertEqual((self.ask(), len(self.data.notes)), (["found"], 1))

    def test_no_stays_no(self):
        self.ask()
        self.desk.resolve(LEAD, self.ticket().id, REJECTED, "this alert is real")
        self.assertEqual((self.ask(), self.ask(), self.data.notes), (["refused"], ["refused"], []))
        self.assertEqual(self.ticket().status, REJECTED)

    def test_two_workers_cannot_both_run_on_one_approval(self):
        self.ask()
        self.approve()
        approver, caller = self.agent.approver, self.session.caller
        args = {"alert_id": "alr_5X9B2MKC", "verdict": "benign"}
        real_swap, stale = self.tickets.swap, self.ticket()

        def lost(old, new):                        # the other worker's swap landed first
            real_swap(stale, type(stale)(**{**stale.__dict__, "status": USED}))
            return real_swap(old, new)
        self.tickets.swap = lost
        self.assertIsNot(approver(caller, "add_triage_note", args), True)

    def test_an_approval_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tickets.json")
            first = self.build(JsonFileTickets(path))
            s = first.new_session(ANA)
            self.assertEqual(self.ask(session=s, agent=first), ["refused"])
            store = JsonFileTickets(path)
            TicketDesk(store, clock=self.clock).resolve(LEAD, store.all()[0].id, DONE, "checked")
            again = self.build(JsonFileTickets(path))                 # a new process; nothing kept in memory
            self.assertEqual((self.ask(session=s, agent=again), len(self.data.notes)), (["found"], 1))

    def test_a_bad_lifetime_is_refused(self):
        with self.assertRaises(ValueError):
            TicketApprover(self.tickets, ttl_s=0)


class WithTheService(Case):
    def test_a_message_run_again_neither_repeats_the_change_nor_needs_a_second_approval(self):
        store, verifier = SessionStore(clock=self.clock), HmacJwtVerifier(os.urandom(24).hex(), clock=self.clock)
        self.addCleanup(store.close)
        note = calls(("add_triage_note", {"alert_id": "alr_5X9B2MKC", "verdict": "benign"}))

        def service(worker):
            p = Platform(events=self.events, clock=self.clock)
            p.register(triage_spec(self.data), Script(note, text("ok")),
                       approver=TicketApprover(self.tickets, events=self.events, clock=self.clock))
            return AgentService(p, store, verifier, worker_id=worker)
        t = verifier.issue({"sub": "ana", "tenant_id": "sec_alpha", "role": "analyst"})
        sid = service("w1").start(t, "triage")
        held = service("w1").send(t, "triage", sid, "msg-0001", BENIGN)
        self.assertEqual((held["tools"], self.data.notes), ([{"name": "add_triage_note", "status": "refused"}], []))
        self.approve()
        # the same message again is the same request: it was held, and stays held
        self.assertEqual(service("w2").send(t, "triage", sid, "msg-0001", BENIGN)["deduplicated"], True)
        real_commit = store.commit_turn
        store.commit_turn = lambda *a, **k: (_ for _ in ()).throw(StaleWrite("lost"))
        with self.assertRaises(StaleWrite):
            service("w1").send(t, "triage", sid, "msg-0002", BENIGN)  # runs on the approval; commit is lost
        store.commit_turn = real_commit
        again = service("w2").send(t, "triage", sid, "msg-0002", BENIGN)
        self.assertEqual((len(self.data.notes), again["tools"]), (1, [{"name": "add_triage_note", "status": "found"}]))
        self.assertEqual((self.ticket().status, self.reasons().count("approval_used")), (USED, 1))


if __name__ == "__main__":
    unittest.main()
