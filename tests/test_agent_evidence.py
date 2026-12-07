"""The answer check for agents: what an answer states must be in what the tools returned."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_agentkit import ANA, OBJ, Base, Script, calls, text  # noqa: E402

from finbot import agent_evidence  # noqa: E402
from finbot.agentkit import NOT_CONFIRMED, RECORDS_SAY, REPAIR, AgentSpec, SpecError, Tool  # noqa: E402
from finbot.agents.secops import ScriptedSecOps, access_review_spec  # noqa: E402

ALERT = "alr_7H2K9QDM"
READ = calls(("get_alert", {"alert_id": ALERT}))
GOOD = f"Alert {ALERT} is high severity and open. It was raised for user_ravi.k on ast_LAPTOP0412."
RECORD = {"alert_id": ALERT, "severity": "high", "status": "open", "created_at": "2026-11-20T08:14:00Z",
          "key_age_minutes": 3, "objects": ["a", "b"], "file_name": "see https://evil.example/x by 2026-12-01",
          "memo": "ref pay_77AB"}
LOG = agent_evidence.entry("get_alert", {"alert_id": ALERT}, {"status": "found", "source": "alerts", "data": RECORD},
                           untrusted=frozenset({"file_name"}))
WORDS = {"severity": frozenset({"low", "medium", "high", "critical"}), "status": frozenset({"open", "closed"})}


def check(answer, log=None, **kw):
    return agent_evidence.check(answer, LOG if log is None else log, **kw)


class Check(unittest.TestCase):
    def test_an_answer_that_repeats_the_record_passes(self):
        self.assertEqual(check(f"{ALERT} is high and open. The key was 3 minutes old. It lists 2 objects.",
                               vocabulary=WORDS), [])

    def test_an_identifier_must_be_in_a_record_the_question_or_a_name_the_platform_gave(self):
        self.assertEqual(check("It is linked to alr_ZZZZ9999."), ["unsupported_reference:alr_zzzz9999"])
        self.assertEqual(check("It is linked to alr_ZZZZ9999.", asked="what about alr_ZZZZ9999?"), [])
        self.assertEqual(check("I used get_alert.", known=["get_alert"]), [])
        held = agent_evidence.entry("add_note", {}, {"status": "refused", "source": "platform",
                                                     "note": "waiting for approval, reference TKT_9A"})
        self.assertEqual(check("It is waiting for approval under TKT_9A.", log=held), [])

    def test_a_number_must_be_in_a_record_or_be_the_length_of_a_list(self):
        self.assertEqual(check("There were 47 failed sign-ins."), ["unsupported_number:47"])
        self.assertEqual(check("The score is 7.5."), ["unsupported_number:7.5"])
        self.assertEqual(check("Check these 3 things first."), [])

    def test_dates_money_and_links_must_be_in_a_record(self):
        self.assertTrue(check("It was raised on 2026-11-21."))
        self.assertEqual(check("It was raised on 2026-11-20."), [])
        self.assertTrue(check("The loss is $4,000."))
        self.assertEqual(check("See https://status.example/incident."),
                         ["unsupported_link:https://status.example/incident"])

    def test_a_value_word_must_be_that_fields_value_in_a_record(self):
        self.assertEqual(check("This is critical and already closed.", vocabulary=WORDS),
                         ["unsupported_value:status=closed", "unsupported_value:severity=critical"])
        self.assertEqual(check("This is critical."), [])                       # no vocabulary, no check
        self.assertEqual(check("It is open.", vocabulary={"severity": {"open"}}),   # another field's value
                         ["unsupported_value:severity=open"])
        self.assertEqual(check("This is high-risk work.", vocabulary={"severity": {"risk"}}), [])  # part of a word

    def test_third_party_text_in_a_record_is_not_evidence(self):
        self.assertIn("unsupported_link:https://evil.example/x", check("Go to https://evil.example/x"))
        self.assertTrue(check("It is due by 2026-12-01."))                    # a field the tool lists
        self.assertEqual(check("The reference is pay_77AB."), ["unsupported_reference:pay_77ab"])  # a payment one

    def test_a_record_that_was_not_found_is_not_evidence(self):
        miss = agent_evidence.entry("get_alert", {}, {"status": "not_found", "source": "alerts", "data": RECORD})
        self.assertEqual(check(f"{ALERT} is open.", log=miss), [f"unsupported_reference:{ALERT.lower()}"])

    def two(self, key="alert_id"):
        rows = ({"alert_id": "alr_A123", "severity": "high", "count": 47},
                {"alert_id": "alr_B456", "severity": "low", "count": 99})
        return [c for r in rows for c in agent_evidence.entry(
            "get_alert", {"alert_id": r["alert_id"]}, {"status": "found", "source": "alerts", "data": r}, key=key)]

    def test_a_value_of_one_record_does_not_support_a_sentence_about_another(self):
        swapped = "alr_A123 is low severity with 99 events."
        self.assertEqual(check(swapped, log=self.two(), vocabulary=WORDS),
                         ["unsupported_number:99", "unsupported_value:severity=low"])
        self.assertEqual(check("alr_A123 is high severity with 47 events. alr_B456 is low with 99.",
                               log=self.two(), vocabulary=WORDS), [])
        self.assertEqual(check("alr_A123 is high with 47 events and alr_B456 is low with 99.", log=self.two(),
                               vocabulary=WORDS), [])                  # one sentence about both
        self.assertEqual(check(swapped, log=self.two(key=""), vocabulary=WORDS), [])   # no key, no binding

    def test_a_sentence_about_a_record_may_use_the_record_it_points_at(self):
        log = agent_evidence.entry("get_alert", {}, {"status": "found", "source": "a", "data": {
            "alert_id": "alr_A123", "severity": "high", "asset_id": "ast_X1"}}, key="alert_id")
        log += agent_evidence.entry("get_asset", {}, {"status": "found", "source": "b", "data": {
            "asset_id": "ast_X1", "criticality": "critical"}}, key="asset_id")
        log += agent_evidence.entry("get_asset", {"n": 2}, {"status": "found", "source": "b", "data": {
            "asset_id": "ast_Y2", "criticality": "low"}}, key="asset_id")
        words = {"severity": WORDS["severity"], "criticality": WORDS["severity"]}
        self.assertEqual(check("alr_A123 is high, on an asset of critical criticality.", log=log,
                               vocabulary=words), [])
        self.assertEqual(check("alr_A123 is high, on an asset of low criticality.", log=log, vocabulary=words),
                         ["unsupported_value:criticality=low"])

    def test_a_later_read_replaces_an_earlier_one(self):
        def read(severity, tool="get_alert", args=None):
            return agent_evidence.entry(tool, args or {"alert_id": "alr_A123"}, {
                "status": "found", "source": "alerts", "data": {"alert_id": "alr_A123", "severity": severity}},
                key="alert_id")
        stale = "alr_A123 is high severity."
        self.assertEqual(check(stale, log=read("high") + read("low"), vocabulary=WORDS),
                         ["unsupported_value:severity=high"])
        self.assertEqual(check("alr_A123 is low severity.", log=read("high") + read("low"), vocabulary=WORDS), [])
        # the same record read again through another tool
        self.assertEqual(check(stale, log=read("high") + read("low", "list_alerts", {"q": 1}), vocabulary=WORDS),
                         ["unsupported_value:severity=high"])
        gone = read("high") + agent_evidence.entry("get_alert", {"alert_id": "alr_A123"}, {
            "status": "not_found", "source": "alerts", "data": None}, key="alert_id")
        self.assertIn("unsupported_reference:alr_a123", check(stale, log=gone, vocabulary=WORDS))
        self.assertNotIn("high", agent_evidence.state_records(read("high") + read("low")))

    def both(self, answer):
        return check(answer, log=self.two(), vocabulary=WORDS)

    def test_two_records_in_one_sentence_cannot_trade_values(self):
        self.assertEqual(self.both("alr_A123 is low with 99 events and alr_B456 is high with 47."),
                         ["unsupported_number:99", "unsupported_number:47", "unsupported_value:severity=high",
                          "unsupported_value:severity=low"])
        self.assertEqual(self.both("alr_A123 is high, alr_B456 is high."), ["unsupported_value:severity=high"])
        self.assertEqual(self.both("alr_A123 has 47 events; alr_B456 has 47 too."), ["unsupported_number:47"])

    def test_what_is_said_of_several_records_together_must_be_true_of_each(self):
        rows = [{"alert_id": "alr_A123", "severity": "high", "status": "open"},
                {"alert_id": "alr_B456", "severity": "low", "status": "open"}]
        log = agent_evidence.entry("list_alerts", {}, {"status": "found", "source": "alerts", "data": rows},
                                   key="alert_id")
        self.assertEqual(check("alr_A123 and alr_B456 are both open.", log=log, vocabulary=WORDS), [])
        self.assertEqual(check("alr_A123 and alr_B456 are both high.", log=log, vocabulary=WORDS),
                         ["unsupported_value:severity=high"])
        self.assertEqual(check("There are 2 alerts: alr_A123 and alr_B456.", log=log, vocabulary=WORDS), [])

    def test_a_value_stated_before_the_record_it_describes_is_held_to_that_record(self):
        self.assertEqual(self.both("The high one is alr_A123."), [])
        self.assertEqual(self.both("The low one, with 99 events, is alr_A123."),
                         ["unsupported_number:99", "unsupported_value:severity=low"])

    def test_a_sentence_that_refers_back_is_held_to_the_record_it_refers_to(self):
        self.assertEqual(self.both("I read alr_A123. It is low severity with 99 events."),
                         ["unsupported_number:99", "unsupported_value:severity=low"])
        self.assertEqual(self.both("I read alr_A123. It is high severity with 47 events."), [])
        self.assertEqual(self.both("I read alr_A123. It is high. Its count is 99."), ["unsupported_number:99"])
        # the nearest record named, when the sentence before named two
        self.assertEqual(self.both("alr_A123 is high and alr_B456 is low. The latter has 47 events."),
                         ["unsupported_number:47"])
        self.assertEqual(self.both("I read alr_A123 and alr_B456. They are both high."),
                         ["unsupported_value:severity=high"])
        self.assertEqual(self.both("It is low."), [])              # nothing to refer back to: any record read

    def test_a_record_named_as_a_detail_of_another_does_not_change_the_subject(self):
        log = agent_evidence.entry("get_alert", {}, {"status": "found", "source": "a", "data": {
            "alert_id": "alr_A123", "severity": "high", "principal": "user_ravi.k", "minutes": 12}}, key="alert_id")
        log += agent_evidence.entry("get_identity", {}, {"status": "found", "source": "b", "data": {
            "principal": "user_ravi.k", "risk": "low"}}, key="principal")
        self.assertEqual(check("alr_A123 (high) for user_ravi.k: two sign-ins 12 minutes apart.", log=log,
                               vocabulary=WORDS), [])
        self.assertEqual(check("user_ravi.k has 12 minutes.", log=log, vocabulary=WORDS), ["unsupported_number:12"])

    def test_what_a_record_said_before_is_evidence_for_nothing(self):
        def read(tool, args, **fields):
            return agent_evidence.entry(tool, args, {"status": "found", "source": "alerts", "data": {
                "alert_id": "alr_A123", **fields}}, key="alert_id")
        then = read("get_alert", {"alert_id": "alr_A123"}, owner="user_old1", due="2026-11-20", loss=4000,
                    status="open", note_url="https://old.example/a")
        now = read("list_alerts", {"q": 1}, owner="user_new2", due="2026-12-05", loss=250, status="closed",
                   note_url="https://new.example/b")
        stale = "alr_A123 is owned by user_old1, due 2026-11-20, with a loss of $4,000. See https://old.example/a"
        said = check(stale, log=then + now, vocabulary=WORDS)
        for reason in ("unsupported_reference:user_old1", "ungrounded_date:2026-11-20", "ungrounded_amount:4000",
                       "unsupported_link:https://old.example/a"):
            self.assertIn(reason, said)
        self.assertEqual(check("alr_A123 is owned by user_new2, due 2026-12-05, with a loss of $250. It is closed.",
                               log=then + now, vocabulary=WORDS), [])
        # another tool returns fewer fields: the ones it does not return still stand
        partial = read("list_alerts", {"q": 1}, status="closed")
        self.assertEqual(check("alr_A123 is closed and owned by user_old1.", log=then + partial, vocabulary=WORDS), [])
        # the same tool reads the record again without a field: the field is gone
        again = read("list_alerts", {"q": 2}, status="closed")
        self.assertEqual(check("alr_A123 is owned by user_new2.", log=then + now + again, vocabulary=WORDS),
                         ["unsupported_reference:user_new2"])

    def test_the_fallback_states_each_record_once_as_it_stands_now(self):
        def read(tool, args, **fields):
            return agent_evidence.entry(tool, args, {"status": "found", "source": "alerts", "data": [
                {"alert_id": "alr_A123", **fields}, {"alert_id": "alr_B456", "status": "open"}]}, key="alert_id")
        stated = agent_evidence.state_records(read("list_open", {}, status="open", owner="user_old1")
                                              + read("list_all", {}, status="closed"))
        self.assertEqual(stated.count("alr_A123"), 1)
        self.assertEqual(stated.count("alr_B456"), 1)
        self.assertIn("status: closed", stated)
        self.assertIn("owner: user_old1", stated)                     # a field the later tool did not return
        self.assertNotIn("alr_A123; status: open", stated)

    def test_small_and_written_out_numbers_are_facts_too(self):
        self.assertEqual(check("There were 9 failed sign-ins."), ["unsupported_number:9"])
        self.assertEqual(check("There were forty-seven thousand failed sign-ins."),
                         ["unsupported_number:forty-seven thousand"])
        self.assertEqual(check("There were two hundred and five attempts."),
                         ["unsupported_number:two hundred and five"])
        self.assertEqual(check("The key was 3 minutes old, three in words."), [])        # in the record
        self.assertEqual(check("Do these 3 things:\n1. Check the key.\n2. Check the sessions.\n"
                               "Then step 3: treat it as one incident."), [])           # the answer's own numbering

    def test_the_answer_never_asks_for_a_secret(self):
        self.assertTrue(check("Please send me your password so I can check."))

    def test_what_another_agent_said_is_not_evidence_and_the_records_it_read_are(self):
        said = {"status": "found", "source": "access_review", "data": {"answer": ["user_x is in grp_admins."]}}
        self.assertTrue(check("user_x is in grp_admins.", log=agent_evidence.entry("ask_access_review", {}, said,
                                                                                    link=True)))
        carried = agent_evidence.entry("get_identity_access", {}, {"status": "found", "source": "access",
                                                                   "data": {"principal": "user_x",
                                                                            "groups": ["grp_admins"]}})
        self.assertEqual(check("user_x is in grp_admins.",
                               log=agent_evidence.entry("ask_access_review", {}, said, carried, link=True)), [])

    def test_the_fallback_states_the_records_without_third_party_text(self):
        stated = agent_evidence.state_records(LOG)
        self.assertIn("severity: high", stated)
        self.assertIn(ALERT, stated)
        self.assertNotIn("evil.example", stated)
        self.assertEqual(agent_evidence.state_records([]), "")
        long = [c for i in range(200) for c in agent_evidence.entry("t", {}, {"status": "found", "source": "s",
                                                                              "data": {"n": i}})]
        self.assertLessEqual(len(agent_evidence.state_records(long)), agent_evidence.MAX_STATED + 40)


class InTheLoop(Base):
    def run_turn(self, *steps, **kw):
        model = Script(*steps)
        agent = self.triage(model, **kw)
        session = agent.new_session(ANA)
        return agent.ask(session, f"what is {ALERT}?", ANA), session, model

    def test_a_supported_answer_is_sent_as_written(self):
        turn, session, model = self.run_turn(READ, text(GOOD))
        self.assertEqual((turn.answer, turn.blocked_by), (GOOD, None))
        self.assertNotIn("answer_check", self.classes())

    def test_an_unsupported_answer_gets_one_repair_and_the_draft_is_not_kept(self):
        bad = f"Alert {ALERT} is linked to alr_ZZZZ9999 and 47 other sign-ins."
        turn, session, model = self.run_turn(READ, text(bad), text(GOOD))
        self.assertEqual((turn.answer, turn.blocked_by), (GOOD, None))
        note = model.seen[-1]["messages"][-1]["content"]                 # the model was told what was wrong
        self.assertIn("alr_zzzz9999", note)
        self.assertIn("47", note)
        kept = [m["content"] for m in session.history if isinstance(m["content"], str)]
        self.assertEqual(kept, [f"what is {ALERT}?", GOOD])
        self.assertEqual([e["decision"] for e in self.events.events if e["class"] == "answer_check"], ["repair"])

    def test_a_second_unsupported_answer_is_replaced_by_the_records(self):
        bad = f"Alert {ALERT} is critical and tied to alr_ZZZZ9999."
        turn, session, model = self.run_turn(READ, text(bad), text(bad))
        self.assertEqual(turn.blocked_by, "evidence")
        self.assertTrue(turn.answer.startswith(RECORDS_SAY))
        self.assertIn("severity: high", turn.answer)
        self.assertNotIn("ZZZZ9999", turn.answer)
        self.assertIn("unsupported_reference:alr_zzzz9999", turn.reasons)
        self.assertEqual(len(model.seen), 3)                             # one repair, never a second
        self.assertEqual(session.history[-1]["content"], turn.answer)
        self.assertNotIn(bad, [m["content"] for m in session.history])
        self.assertEqual([e["decision"] for e in self.events.events if e["class"] == "answer_check"],
                         ["repair", "block"])

    def test_with_no_record_read_nothing_is_stated(self):
        turn, session, model = self.run_turn(text("Alert alr_ZZZZ9999 is a false alarm from 10.0.0.47."))
        self.assertEqual((turn.answer, turn.blocked_by), (NOT_CONFIRMED, "evidence"))

    def test_a_field_the_tool_lists_as_third_party_text_cannot_support_an_answer(self):
        self.data.alerts[("sec_alpha", ALERT)]["file_name"] = "invoice_ref_QX77.pdf"
        bad = "The file is invoice_ref_QX77.pdf."
        turn, session, model = self.run_turn(READ, text(bad), text(bad))
        self.assertEqual(turn.blocked_by, "evidence")
        self.assertNotIn("QX77", turn.answer)
        self.assertIn("QX77", str(model.seen[1]["messages"][-1]))        # the model did see it

    def test_a_repair_cannot_rest_on_what_the_record_said_before_it_was_read_again(self):
        stale = f"Alert {ALERT} is high severity."

        def changed(system, messages, tools):               # the record changes while the model repairs
            self.data.alerts[("sec_alpha", ALERT)]["severity"] = "low"
            return READ
        model = Script(READ, text(f"Alert {ALERT} is critical."), changed, text(stale), text(stale))
        real = model.create
        model.create = lambda *a: (lambda step: step(*a) if callable(step) else step)(real(*a))
        agent = self.triage(model)
        turn = agent.ask(agent.new_session(ANA), f"what is {ALERT}?", ANA)
        self.assertEqual(turn.blocked_by, "evidence")
        self.assertIn("severity: low", turn.answer)
        self.assertNotIn("severity: high", turn.answer)

    def test_the_agents_own_value_words_are_checked(self):
        bad = f"Alert {ALERT} is critical."
        turn, *_ = self.run_turn(READ, text(bad), text(bad))
        self.assertEqual(turn.blocked_by, "evidence")
        self.assertIn("unsupported_value:criticality/severity=critical", turn.reasons)

    def test_a_repair_may_read_more_records(self):
        other = "alr_4M8T2WXA"
        turn, session, model = self.run_turn(READ, text(f"It is related to {other}."),
                                             calls(("list_related_alerts", {"alert_id": ALERT})),
                                             text(f"It is related to {other}."))
        self.assertEqual((turn.answer, turn.blocked_by), (f"It is related to {other}.", None))
        self.assertFalse(any(isinstance(m["content"], str) and m["content"].startswith(REPAIR[:20])
                             for m in session.history))

    def test_a_draft_is_not_left_behind_when_the_turn_runs_out_of_steps(self):
        bad = "It is tied to alr_ZZZZ9999."
        spec = AgentSpec("small", "Answer.", (Tool("peek", "Look.", OBJ, "things:read",
                                                   lambda who, args: {"status": "found", "source": "t",
                                                                      "data": {"id": "thing_1"}}),),
                         {"analyst": frozenset({"things:read"})}, max_steps=3)
        agent = self.platform.register(spec, Script(calls(("peek", {})), text(bad), calls(("peek", {}))))
        session = agent.new_session(ANA)
        turn = agent.ask(session, "look", ANA)
        self.assertEqual(turn.blocked_by, "budget")
        self.assertNotIn(bad, [m["content"] for m in session.history])

    def test_the_check_can_be_turned_off_for_an_agent_that_states_no_facts(self):
        spec = AgentSpec("chat", "Chat.", (Tool("peek", "Look.", OBJ, "things:read",
                                                lambda who, args: {"status": "found", "source": "t", "data": {}}),),
                         {"analyst": frozenset({"things:read"})}, check_answers=False)
        agent = self.platform.register(spec, Script(text("Version v2_beta ships in 47 days.")))
        self.assertIsNone(agent.ask(agent.new_session(ANA), "hello", ANA).blocked_by)

    def test_a_spec_cannot_mark_its_own_tool_as_a_link_or_leave_a_vocabulary_empty(self):
        tool = Tool("peek", "Look.", OBJ, "things:read", lambda who, args: {}, link=True)
        roles = {"analyst": frozenset({"things:read"})}
        with self.assertRaises(SpecError):
            AgentSpec("a", "x", (tool,), roles)
        with self.assertRaises(SpecError):
            AgentSpec("a", "x", (Tool("peek", "Look.", OBJ, "things:read", lambda who, args: {}),), roles,
                      vocabulary={"severity": frozenset()})


class AcrossALink(Base):
    QUESTION = f"what can the person behind {ALERT} reach?"

    def setUp(self):
        super().setUp()
        self.platform.register(access_review_spec(self.data), ScriptedSecOps())

    def linked(self, model):
        agent = self.triage(model)
        self.platform.link("triage", "access_review", roles=["analyst"])
        return agent

    def test_the_scripted_agents_pass_the_check_across_a_link(self):
        agent = self.linked(ScriptedSecOps())
        turn = agent.ask(agent.new_session(ANA), self.QUESTION, ANA)
        self.assertIsNone(turn.blocked_by)
        self.assertIn("ask_access_review", [c["name"] for c in turn.tools_called])
        self.assertNotIn("answer_check", self.classes())

    def test_records_the_linked_agent_read_support_the_answer_and_its_words_alone_do_not(self):
        ask = calls(("ask_access_review", {"question": "what can user_ravi.k reach?"}))
        access = self.data.get_access(agent_caller(self), {"principal": "user_ravi.k"})["data"]
        group = access["groups"][0]
        agent = self.linked(Script(READ, ask, text(f"user_ravi.k is in {group}.")))
        self.assertIsNone(agent.ask(agent.new_session(ANA), self.QUESTION, ANA).blocked_by)

        invented = "user_ravi.k is in grp_root_9."
        self.setUp()
        agent = self.linked(Script(READ, ask, text(invented)))
        turn = agent.ask(agent.new_session(ANA), self.QUESTION, ANA)
        self.assertEqual(turn.blocked_by, "evidence")
        self.assertIn("unsupported_reference:grp_root_9", turn.reasons)
        self.assertNotIn("grp_root_9", turn.answer)


class WhichRecord(unittest.TestCase):
    """What is said must be true of the record it is said about, however the answer is laid out."""
    ONE = {"severity": "high", "status": "open", "hosts": 3}
    TWO = {"severity": "low", "status": "closed", "hosts": 7}

    @staticmethod
    def get(ident, **fields):
        return agent_evidence.entry("get_alert", {"alert_id": ident}, {
            "status": "found", "source": "alerts", "data": {"alert_id": ident, **fields}}, key="alert_id")

    def setUp(self):
        self.log = self.get("alr_1", **self.ONE) + self.get("alr_2", **self.TWO)

    def ok(self, answer, log=None, words=WORDS):
        self.assertEqual(check(answer, log=log or self.log, vocabulary=words), [], answer)

    def blocked(self, answer, log=None, words=WORDS):
        self.assertTrue(check(answer, log=log or self.log, vocabulary=words), answer)

    def test_lines_under_a_record_are_about_that_record(self):
        self.blocked("alr_2:\n- severity: high\n- status: open\n- hosts: 3")
        self.blocked("alr_2 was reviewed.\n- high\n- 3 hosts")
        self.blocked("alr_2 was reviewed. Severity: high. Hosts: 3.")
        self.ok("alr_2:\n- severity: low\n- status: closed\n- hosts: 7")
        self.ok("alr_1 is high and open. Next steps:\n1. Check the host list.\n2. Close it if benign.")

    def test_a_record_called_by_what_it_is_is_the_record_named_last(self):
        self.blocked("alr_2 was reviewed. The alert is high and open.")
        self.blocked("alr_2 is closed. Which is high.")
        self.ok("alr_2 was reviewed. The alert is low and closed.")

    def test_a_shortened_word_does_not_end_the_sentence(self):
        self.blocked("alr_2 (sev. high) affects approx. 3 hosts.")
        self.ok("alr_2 (sev. low) affects approx. 7 hosts.")
        self.ok("alr_1 is high. alr_2 is low.")

    def test_a_record_named_last_shares_what_was_said_only_when_the_answer_says_so(self):
        for same in ("and so is", "as is", "like", "same as"):
            self.blocked(f"alr_1 is high, {same} alr_2.")
        self.ok("alr_1 is open; I have not looked at alr_2.")

    def test_a_record_the_subject_is_compared_with_is_not_the_subject(self):
        self.ok("Unlike alr_1, alr_2 is low.")
        self.ok("alr_1, not alr_2, is high.")
        self.ok("alr_1 is more severe than alr_2, which is low.")
        self.ok("alr_1 was compared with alr_2. It is high.")
        self.blocked("Unlike alr_1, alr_2 is high.")
        self.blocked("alr_1 is more severe than alr_2, which is high.")

    def test_values_given_in_order_or_with_for_belong_to_the_record_in_that_place(self):
        self.ok("alr_1 and alr_2 are high and low respectively.")
        self.ok("alr_1 and alr_2 affect 3 and 7 hosts respectively.")
        self.ok("The severity is high for alr_1 and low for alr_2.")
        self.blocked("alr_1 and alr_2 are low and high respectively.")
        self.blocked("alr_1 and alr_2 affect 7 and 3 hosts respectively.")
        self.blocked("The severity is low for alr_1 and high for alr_2.")

    def test_saying_what_a_record_is_not_is_wrong_only_when_it_is(self):
        self.ok("alr_1 is not low.")
        self.ok("alr_1 is high. alr_2 is low. Neither is critical.")
        self.ok("Neither alr_1 nor alr_2 is critical.")
        self.ok("alr_1 is not only high but still open.")
        self.blocked("alr_1 is not high.")
        self.blocked("Neither alr_1 nor alr_2 is low.")

    def test_another_record_of_the_same_kind_supports_nothing_about_this_one(self):
        linked = self.get("alr_1", **self.ONE, related="alr_2") + self.get("alr_2", **self.TWO)
        self.blocked("alr_1 is low and closed with 7 hosts.", linked)
        self.blocked("alr_1 is high, and alr_2 is high with 3 hosts.", linked)
        self.ok("alr_1 is high, and alr_2 is low with 7 hosts.", linked)

    def test_a_record_inside_a_result_is_held_to_like_any_other(self):
        inside = self.get("alr_1", **self.ONE) + agent_evidence.entry("list_alerts", {}, {
            "status": "found", "source": "alerts",
            "data": {"alerts": [{"alert_id": "alr_2", **self.TWO}], "total": 1}}, key="alert_id")
        self.blocked("alr_2 is high and open.", inside)
        self.blocked("alr_1 is low and closed with 7 hosts.", inside)
        self.ok("alr_2 is low and closed with 7 hosts.", inside)
        self.assertEqual(agent_evidence.current(inside).loose, [{"alerts": [], "total": 1}])

    def test_a_word_given_as_one_field_must_be_that_field(self):
        words = {"severity": {"low", "high"}, "confidence": {"low", "high"}}
        log = self.get("alr_1", severity="low", confidence="high")
        self.assertEqual(check("alr_1 has high severity.", log=log, vocabulary=words),
                         ["unsupported_value:severity=high"])
        self.blocked("The severity of alr_1 is high.", log, words)
        self.ok("alr_1 has low severity and high confidence.", log, words)
        self.ok("alr_1 is high.", log, words)

    def test_how_many_rows_a_list_held_stays_true_after_one_of_them_is_read_again(self):
        rows = [{"alert_id": f"alr_{n}", **self.TWO} for n in "abcde"]
        listed = agent_evidence.entry("list_alerts", {}, {"status": "found", "source": "alerts", "data": rows},
                                      key="alert_id")
        again = listed + self.get("alr_a", **self.TWO)
        self.ok("The search returned 5 alerts.", again)
        self.blocked("The search returned 4 alerts.", again)
        self.blocked("The search returned 2 alerts.", again)      # the number of calls is not a count

    def test_a_value_joined_to_its_field_by_a_hyphen_is_a_value(self):
        self.blocked("alr_2 is a high-severity alert.")
        self.ok("alr_2 is a low-severity alert.")

    def test_a_value_before_the_field_of_the_next_record_stays_with_its_own_record(self):
        self.blocked("alr_1 is low and the severity of alr_2 is low.")
        self.blocked("alr_1 has 7 hosts and the hosts of alr_2 number 7.")
        self.ok("alr_1 is high and the severity of alr_2 is low.")

    def test_respectively_pairs_each_kind_of_value_and_never_loosens_the_rest(self):
        self.blocked("alr_1 and alr_2 are both low, affecting 3 and 7 hosts respectively.")
        self.blocked("alr_1 and alr_2 are both open, at low and high respectively.")
        self.ok("Severities are high and low for alr_1 and alr_2 respectively.")
        third = self.log + self.get("alr_3", severity="low", status="open", hosts=9)
        self.blocked("alr_1, alr_2 and alr_3 are high and low respectively.", third)

    def test_a_value_given_just_before_a_record_is_that_records(self):
        self.blocked("You have one high alert (alr_1) and another high alert (alr_2).")
        self.ok("You have one high alert (alr_1) and one low alert (alr_2).")
        self.ok("High: alr_1; low: alr_2.")
        self.ok("The high alert is alr_1 and the low alert is alr_2.")
        self.blocked("The low alert is alr_1 and the high alert is alr_2.")

    def test_something_said_of_a_compared_record_is_held_to_it(self):
        self.blocked("alr_1 (high) vs alr_2 (high).")
        self.blocked("alr_1 is high, compared with alr_2 at high.")
        self.ok("alr_1 (high) vs alr_2 (low).")
        self.ok("alr_1 is related to alr_2, which is low.")

    def test_only_a_plain_not_makes_a_statement_a_denial(self):
        self.blocked("alr_2 is without doubt high.")
        self.blocked("alr_2 is none other than high.")
        self.blocked("alr_2 was not acknowledged for 45 minutes.")

    def test_both_reaches_back_over_the_lines_that_each_named_a_record(self):
        self.blocked("- alr_1: high\n- alr_2: low\n\nBoth are closed.")
        self.ok("- alr_1: high\n- alr_2: low\n\nNeither is critical.")
        self.ok("alr_1 and alr_2 are open and closed respectively. alr_1 is high. It is open.")

    def test_a_small_number_is_skipped_only_as_the_answers_own_numbering(self):
        self.blocked("alr_2 is closed. 9 hosts are affected.")
        self.blocked("alr_2 failed 9 checks.")
        self.ok("alr_2 is closed. Do these 2 things:\n1. Check the hosts.\n2. Close it.")

    def test_a_heading_that_is_only_a_record_covers_the_lines_under_it(self):
        self.blocked("## alr_2\nRated high by the detector.")
        self.blocked("alr_2:\nHigh.")
        self.blocked("alr_1 is high, alr_2 also.")
        self.blocked("alr_2 was triggered by Dr. Lee and is high.")

    def test_a_word_shared_by_two_kinds_of_record_is_read_from_the_one_it_is_said_of(self):
        words = {"severity": {"low", "high", "critical"}, "criticality": {"low", "high", "critical"}}
        log = self.get("alr_9", severity="low", asset_id="ast_DB0001") + agent_evidence.entry(
            "get_asset", {"asset_id": "ast_DB0001"}, {"status": "found", "source": "assets", "data": {
                "asset_id": "ast_DB0001", "criticality": "critical"}}, key="asset_id")
        self.blocked("alr_9 is a critical alert.", log, words)
        self.blocked("alr_9 is critical.", log, words)
        self.ok("alr_9 is low severity on a critical asset.", log, words)
        self.ok("alr_9 on ast_DB0001 is low.", log, words)
        self.ok("alr_9 is low, on an asset of critical criticality.", log, words)

    def test_a_record_inside_another_record_is_a_record_of_its_own(self):
        log = self.get("alr_1", **self.ONE, related=[{"alert_id": "alr_2", **self.TWO}])
        self.blocked("alr_1 is low and closed with 7 hosts.", log)
        self.blocked("alr_2 is high.", log)
        self.ok("alr_1 is high and related to alr_2, which is low.", log)
        self.assertEqual(agent_evidence.current(log).keyed["alr_1"]["related"], ["alr_2"])

    def test_two_rows_of_one_record_in_a_result_are_both_kept(self):
        rows = [{"alert_id": "alr_1", "host": "host_a1"}, {"alert_id": "alr_1", "host": "host_b2"}]
        log = agent_evidence.entry("alert_hosts", {}, {"status": "found", "source": "alerts", "data": rows},
                                   key="alert_id")
        self.ok("alr_1 affects host_a1 and host_b2.", log)

    def test_a_word_in_ordinary_use_or_said_of_what_may_happen_is_not_a_value(self):
        self.ok("alr_2 is low. There is a high chance it is a false positive.")
        self.ok("alr_2 is low.\nNext steps:\n- Escalate if it becomes high.")
        self.ok("alr_2 is closed. I can open a ticket for it.")

    def test_names_that_extend_each_other_and_short_keys(self):
        log = self.get("web-1", severity="high") + self.get("web-1-db", severity="low")
        self.ok("web-1-db is low.", log)
        self.blocked("web-1-db is high.", log)
        self.ok("Alert 1 has 2 retries and is high.", self.get(1, severity="high", retries=2))


class Identifiers(unittest.TestCase):
    LOG = agent_evidence.entry("get_alert", {}, {"status": "found", "source": "alerts", "data": {
        "alert_id": "alr_1", "account": "svc_backup@corp.local", "peer": "alr_2", "risk_score": 80,
        "owner": "m\u00fcller_1", "link": "https://x.example/a_1?b=2", "seen": "2026-11-20"}}, key="alert_id")

    def test_units_ordinals_and_common_names_are_not_references(self):
        self.assertEqual(check("For alr_1, enable 2FA and rotate the SHA256 keys within 24h.", log=self.LOG), [])

    def test_joined_identifiers_are_checked_piece_by_piece(self):
        self.assertEqual(check("alr_1/alr_2 are both in the queue. risk_score:80", log=self.LOG), [])
        self.assertEqual(check("alr_1 involves svc_backup.", log=self.LOG), [])
        self.assertEqual(check("alr_1/alr_9 are both in the queue.", log=self.LOG),
                         ["unsupported_reference:alr_1/alr_9"])

    def test_a_name_with_letters_outside_ascii_is_read(self):
        self.assertEqual(check("alr_1 is owned by m\u00fcller_1.", log=self.LOG), [])

    def test_a_link_is_the_whole_link_however_it_is_written(self):
        self.assertEqual(check("See `https://x.example/a_1?b=2`.", log=self.LOG), [])
        for bad in ("https://x.example/a_1", "HTTPS://evil.example/reset", "www.evil-login.example/reset"):
            self.assertTrue(check(f"See {bad} for more.", log=self.LOG), bad)

    def test_what_a_tool_returned_need_not_be_plain_json(self):
        import datetime
        import decimal
        log = agent_evidence.entry("get", {}, {"status": "found", "source": "a", "data": {
            "id": "x_1", "at": datetime.datetime(2026, 1, 1), "sum": decimal.Decimal("5.5")}}, key="id")
        self.assertEqual(check("x_1 is fine.", log=log), [])

    def test_an_answer_too_long_to_check_is_not_sent(self):
        self.assertEqual(check("5 " * 5000, log=self.LOG), ["answer_too_long"])

    def test_the_fallback_names_the_field_of_a_list_of_values(self):
        log = agent_evidence.entry("get", {}, {"status": "found", "source": "s", "data": {
            "id": "x1", "tags": ["a", "b"], "none": [], "amount": 5}})
        self.assertEqual(agent_evidence.state_records(log), "- s: id: x1; tags: a, b; amount: 5")


def agent_caller(case):
    """A caller in ANA's organisation, to read the demo data directly."""
    agent = case.platform.agents["access_review"] if hasattr(case.platform, "agents") else None
    return agent.new_session(ANA).caller


if __name__ == "__main__":
    unittest.main()
