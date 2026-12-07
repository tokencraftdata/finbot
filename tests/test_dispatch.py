"""Queue dispatch (finbot/dispatch.py): in queue mode the API never runs a turn or calls a model.
It enqueues, waits for a worker's commit, and answers "pending" (202) when the commit takes
longer; resending the same msg_id is safe and returns the committed answer.
"""
import contextvars
import io
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_layers import DECLINED, Clock, container  # noqa: E402

from finbot import replies  # noqa: E402
from finbot.config import Settings  # noqa: E402
from finbot.container import Container  # noqa: E402
from finbot.dispatch import QueueDispatcher  # noqa: E402
from finbot.http_api import App  # noqa: E402
from finbot.queue import DIRECTORY_WAITING, KEEP_RESULTS, InMemoryQueue, QueueConsumer  # noqa: E402
from finbot.runtime import Worker  # noqa: E402
from finbot.security import Forbidden  # noqa: E402
from finbot.store import LeaseHeld, SessionStore  # noqa: E402


class Counter:
    def __init__(self, engine):
        self.calls, self.create = 0, engine.create
        engine.create = self

    def __call__(self, *a, **k):
        self.calls += 1
        return self.create(*a, **k)


class Queued(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = SessionStore(clock=self.clock)
        self.addCleanup(self.store.close)
        self.api = container(self.clock, store=self.store)           # API side
        self.workers = container(self.clock, store=self.store)       # worker side, same store
        self.queue = InMemoryQueue(clock=self.clock)
        self.sent = []
        send = self.queue.send
        self.queue.send = lambda body: (self.sent.append(body["msg_id"]), send(body))[1]
        self.consumer = QueueConsumer(self.queue, Worker(self.workers.chatbot, self.store, "w1"),
                                      revocations=self.workers.revocations, clock=self.clock)
        self.api_calls = Counter(self.api.chatbot.engine())
        self.waits = 0

        def sleep(_s):          # each poll of the API gives the worker pool one chance to run
            self.waits += 1
            if self.run_workers:
                self.consumer.poll_once()
        self.run_workers = True
        self.dispatch = QueueDispatcher(self.queue, self.store, wait_s=5, poll_s=0.5, sleep=sleep,
                                        clock=self._mono, wall=self.clock)
        self.api.chatbot  # noqa: B018
        self.api.service.dispatch = self.dispatch
        v = self.api.verifier
        self.token = v.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer"})
        self.sid = self.api.service.start(self.token)
        self.t = 0.0

    def _mono(self):
        self.t += 0.5
        return self.t


class QueueMode(Queued):
    def test_the_api_never_runs_the_turn(self):
        r = self.api.service.send(self.token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.assertIn("declined", r["answer"])
        self.assertFalse(r["deduplicated"])
        self.assertEqual(self.api_calls.calls, 0)                     # all model calls were the worker's
        self.assertEqual(self.sent, ["msg-0001"])

    def test_pending_when_no_worker_commits_in_time_then_resend_gets_it(self):
        self.run_workers = False
        r = self.api.service.send(self.token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.assertTrue(r["pending"])
        self.consumer.poll_once()                                     # a worker picks it up later
        again = self.api.service.send(self.token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.assertIn("declined", again["answer"])
        self.assertTrue(again["deduplicated"])
        self.assertEqual(self.sent, ["msg-0001"])                     # answered from the store, not re-enqueued

    def test_an_api_crash_after_enqueue_loses_nothing(self):
        self.run_workers = False
        self.dispatch.wait_s = 0                                      # the API "dies" right after sending
        self.api.service.send(self.token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.consumer.poll_once()
        self.dispatch.wait_s = 5
        r = self.api.service.send(self.token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.assertIn("declined", r["answer"])

    def test_http_returns_202_with_retry_after(self):
        self.run_workers = False
        body = json.dumps({"msg_id": "msg-0001", "text": f"why did {DECLINED} fail?"}).encode()
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": f"/v1/sessions/{self.sid}/messages",
               "HTTP_AUTHORIZATION": f"Bearer {self.token}", "CONTENT_TYPE": "application/json",
               "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body)}
        seen = []
        out = json.loads(b"".join(App(self.api.service)(env, lambda s, h: seen.append((s, dict(h))))))
        self.assertTrue(seen[0][0].startswith("202"))
        self.assertEqual(seen[0][1].get("Retry-After"), "2")
        self.assertTrue(out["pending"])


class AccessWhenItRuns(Queued):
    """A queued request runs with the access its caller has when it runs, not when it was sent."""

    def setUp(self):
        super().setUp()
        self.run_workers = False
        self.worker_calls = Counter(self.workers.chatbot.engine())
        self.principal = self.api.verifier.verify(self.token)

    def queue_one(self, msg_id="msg-0001"):
        r = self.api.service.send(self.token, self.sid, msg_id, f"why did {DECLINED} fail?")
        self.assertTrue(r["pending"])

    def refused(self, reason, msg_id="msg-0001"):
        """The request was answered by code: no model call, a stored reply, nothing left queued."""
        self.assertEqual(self.worker_calls.calls, 0)
        r = self.store.reply(self.sid, msg_id)
        self.assertEqual((r["answer"], r["blocked_by"], r["reasons"]), (replies.SIGN_IN_AGAIN, "identity", [reason]))
        self.assertEqual((self.queue.items, self.queue.dlq), ([], []))
        return r

    def test_a_token_revoked_while_queued_runs_nothing(self):
        self.queue_one()
        self.workers.revocations.revoke_token(self.principal.token_id, tenant_id="m_100")
        self.consumer.poll_once()
        self.refused("revoked")
        self.assertEqual(self.store.load(self.sid)[1]["history"], [])       # the session is as it was

    def test_a_user_disabled_while_queued_runs_nothing(self):
        self.queue_one()
        self.workers.revocations.revoke_subject("u1", "m_100")
        self.consumer.poll_once()
        self.refused("revoked")

    def test_a_request_that_waited_too_long_runs_nothing(self):
        self.queue_one()
        self.clock.t += 901                                          # token lifetime in these tests
        self.consumer.poll_once()
        self.refused("authorization_expired")

    def test_a_revocation_between_two_attempts_stops_the_second(self):
        self.queue_one()
        handle = self.consumer.worker.handle
        self.consumer.worker.handle = lambda *a, **k: (_ for _ in ()).throw(LeaseHeld("busy"))
        self.consumer.poll_once()                                    # first attempt: retried later
        self.assertEqual(self.consumer.stats.retried, 1)
        self.consumer.worker.handle = handle
        self.workers.revocations.revoke_token(self.principal.token_id, tenant_id="m_100")
        self.clock.t += 10
        self.consumer.poll_once()
        self.refused("revoked")

    def test_the_refusal_is_the_answer_to_a_resend(self):
        self.queue_one()
        self.workers.revocations.revoke_subject("u1", "m_100")
        self.consumer.poll_once()
        self.clock.t += 31                                           # a new sign-in, after the revocation
        token = self.api.verifier.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer"})
        again = self.api.service.send(token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.assertEqual((again["answer"], again["deduplicated"]), (replies.SIGN_IN_AGAIN, True))
        self.assertEqual(self.sent, ["msg-0001"])                    # not queued a second time

    def test_another_tenant_cannot_read_the_refusal(self):
        self.queue_one()
        self.workers.revocations.revoke_subject("u1", "m_100")
        self.consumer.poll_once()
        other = self.api.verifier.issue({"sub": "u1", "tenant_id": "m_200", "role": "customer"})
        with self.assertRaises(Forbidden):
            self.api.service.send(other, self.sid, "msg-0001", "anything")

    def test_when_the_revocation_list_cannot_be_read_the_request_waits(self):
        self.queue_one()
        check = self.workers.revocations.check
        self.workers.revocations.check = lambda claims, fresh=False: (_ for _ in ()).throw(TimeoutError())
        self.consumer.poll_once()
        self.assertEqual((self.worker_calls.calls, self.consumer.stats.retried, self.queue.dlq), (0, 1, []))
        self.assertIsNone(self.store.reply(self.sid, "msg-0001"))    # not answered, and not lost
        self.workers.revocations.check = check
        self.clock.t += 60
        self.consumer.poll_once()
        reply = self.store.reply(self.sid, "msg-0001")
        self.assertTrue(reply["answer"])
        self.assertNotIn("authorization_expired", reply.get("reasons") or [])

    def test_one_tenant_cannot_revoke_another_tenants_token_id(self):
        self.queue_one()
        self.workers.revocations.revoke_token(self.principal.token_id, tenant_id="m_200")
        self.consumer.poll_once()
        reply = self.store.reply(self.sid, "msg-0001")
        self.assertTrue(reply["answer"])
        self.assertNotIn("authorization_expired", reply.get("reasons") or [])


class AccessWhileItRuns(Queued):
    """A turn can run for a while. Access that ends after it started stops it at the next model
    call, tool call or commit: nothing more is read, and the answer is not released."""

    def setUp(self):
        super().setUp()
        self.run_workers = False
        self.principal = self.api.verifier.verify(self.token)
        self.tools = []
        box = self.workers.toolbox
        runner = box._runner
        self.in_tool = None

        def recording(session):
            run = runner(session)

            def call(name, args):
                self.tools.append(name)
                if self.in_tool:
                    self.in_tool()
                return run(name, args)
            return call
        box._runner = recording
        self.engine = self.workers.chatbot.engine()
        self.create, self.in_model = self.engine.create, None

        def create(*a, **k):
            resp = self.create(*a, **k)
            if self.in_model:
                self.in_model(resp)
            return resp
        self.engine.create = create

    def revoke(self, *_):
        self.in_model = self.in_tool = None
        self.workers.revocations.revoke_token(self.principal.token_id, tenant_id="m_100")

    def run_one(self):
        self.api.service.send(self.token, self.sid, "msg-0001", f"why did {DECLINED} fail?")
        self.consumer.poll_once()
        return self.store.reply(self.sid, "msg-0001")

    def refused(self, r, reason="revoked"):
        self.assertEqual((r["answer"], r["blocked_by"], r["reasons"]), (replies.SIGN_IN_AGAIN, "identity", [reason]))
        self.assertEqual(self.store.load(self.sid)[1]["history"], [])       # nothing the turn read is kept
        self.assertEqual((self.queue.items, self.queue.dlq), ([], []))

    def test_it_normally_reads_records(self):
        self.assertIn("declined", self.run_one()["answer"])
        self.assertIn("get_transaction", self.tools)

    def test_revoked_while_the_model_writes_its_first_reply_no_tool_runs(self):
        self.in_model = self.revoke
        self.refused(self.run_one())
        self.assertEqual(self.tools, [])

    def test_revoked_during_one_tool_call_no_further_tool_runs(self):
        self.in_tool = self.revoke
        self.refused(self.run_one())
        self.assertEqual(len(self.tools), 1)

    def test_revoked_while_the_answer_is_written_it_is_not_released(self):
        self.in_model = lambda resp: resp.stop_reason != "tool_use" and self.revoke()
        self.refused(self.run_one())

    def short_lived(self, ttl_s=1):
        self.token = self.api.verifier.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer"}, ttl_s=ttl_s)
        self.sid = self.api.service.start(self.token)

    def expire(self, *_):
        self.in_model = self.in_tool = None
        self.clock.t += 32                         # past the token's end and the clock leeway

    def test_a_token_that_runs_out_while_the_model_writes_stops_the_turn_before_any_tool(self):
        self.short_lived()
        self.in_model = self.expire
        self.refused(self.run_one(), "authorization_expired")
        self.assertEqual(self.tools, [])

    def test_a_token_that_runs_out_between_tools_stops_the_turn_there(self):
        self.short_lived()
        self.in_tool = self.expire
        self.refused(self.run_one(), "authorization_expired")
        self.assertEqual(len(self.tools), 1)

    def test_a_token_that_runs_out_before_the_commit_keeps_the_answer_back(self):
        self.short_lived()
        self.in_model = lambda resp: resp.stop_reason != "tool_use" and self.expire()
        self.refused(self.run_one(), "authorization_expired")

    def test_a_turn_does_not_outlive_the_time_a_queued_request_may_run(self):
        self.dispatch.run_within_s = 60            # a long token; the request's own limit ends first
        self.in_model = lambda resp: setattr(self.clock, "t", self.clock.t + 61)
        self.refused(self.run_one(), "authorization_expired")
        self.assertEqual(self.tools, [])

    def test_a_turn_that_ends_inside_the_clock_leeway_is_answered(self):
        self.short_lived()
        self.in_model = lambda resp: setattr(self.clock, "t", self.clock.t + 5)
        self.assertIn("declined", self.run_one()["answer"])

    def test_a_person_revoked_while_it_runs_stops_it(self):
        """With no directory connected, this is how a disabled account or a removed group
        reaches a running turn: whatever handles the event revokes the person."""
        self.in_model = lambda resp: self.workers.revocations.revoke_subject("u1", "m_100")
        self.refused(self.run_one())
        self.assertEqual(self.tools, [])

    def test_a_group_removed_while_it_runs_stops_it(self):
        now = {"role": "customer", "groups": [], "scopes": None}
        self.consumer.current_access = lambda tenant, subject: now
        self.token = self.api.verifier.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer",
                                              "groups": ["vip"]})
        self.sid = self.api.service.start(self.token)
        now["groups"] = ["vip"]
        self.in_model = lambda resp: now.update(groups=[])
        self.refused(self.run_one(), "access_reduced")
        self.assertEqual(self.tools, [])

    def test_when_access_cannot_be_checked_mid_turn_nothing_is_committed_and_it_is_retried(self):
        check = self.workers.revocations.check

        def down(resp):
            self.in_model = None
            self.workers.revocations.check = lambda claims, fresh=False: (_ for _ in ()).throw(TimeoutError())
        self.in_model = down
        self.assertIsNone(self.run_one())
        self.assertEqual((self.tools, self.consumer.stats.retried, self.queue.dlq), ([], 1, []))
        self.workers.revocations.check = check
        self.clock.t += 60
        self.consumer.poll_once()                                    # the lease was given back
        reply = self.store.reply(self.sid, "msg-0001")
        self.assertTrue(reply["answer"])
        self.assertNotIn("authorization_expired", reply.get("reasons") or [])


class Directory(Queued):
    """Where a directory is connected, a group or scope taken away since the request was sent
    is not used, and a disabled account runs nothing."""

    def setUp(self):
        super().setUp()
        self.run_workers = False
        self.now = {"role": "support", "groups": ["risk", "tier2"], "scopes": None}
        self.consumer.current_access = lambda tenant, subject: self.now
        self.token = self.api.verifier.issue({"sub": "a1", "tenant_id": "m_100", "role": "support",
                                              "groups": ["risk", "tier2"]})
        self.sid = self.api.service.start(self.token)
        self.ran = []
        self.consumer.worker.handle = lambda sid, msg, text, principal=None, allowed=None: (
            self.ran.append(principal), {"answer": "ok", "blocked_by": None})[1]

    def test_a_removed_group_and_a_narrowed_scope_are_not_used(self):
        self.api.service.send(self.token, self.sid, "msg-0001", "what is the risk threshold?")
        self.now = {"role": "customer", "groups": ["tier2"], "scopes": ["kb:read"]}
        self.consumer.poll_once()
        self.assertEqual(self.ran, [{"role": "customer", "groups": ["tier2"], "scopes": ["kb:read"]}])

    def test_a_directory_cannot_add_access(self):
        self.api.service.send(self.token, self.sid, "msg-0001", "what is the risk threshold?")
        self.now = {"role": "support", "groups": ["risk", "tier2", "admins"], "scopes": None}
        self.consumer.poll_once()
        self.assertEqual(self.ran, [{"role": "support", "groups": ["risk", "tier2"], "scopes": None}])

    def test_a_disabled_account_runs_nothing(self):
        self.api.service.send(self.token, self.sid, "msg-0001", "what is the risk threshold?")
        self.now = None
        self.consumer.poll_once()
        self.assertEqual(self.ran, [])
        self.assertEqual(self.store.reply(self.sid, "msg-0001")["reasons"], ["account_disabled"])

    def test_a_directory_that_does_not_answer_holds_the_request(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.consumer.directory_timeout_s = 0.05
        self.consumer.current_access = lambda tenant, subject: release.wait(30) and self.now
        self.api.service.send(self.token, self.sid, "msg-0001", "what is the risk threshold?")
        started = time.monotonic()
        self.consumer.poll_once()
        self.assertLess(time.monotonic() - started, 5)          # it did not wait for the directory
        self.assertEqual((self.ran, self.consumer.stats.retried, self.consumer.stats.acked), ([], 1, 0))
        self.assertIsNone(self.store.reply(self.sid, "msg-0001"))   # held, not refused

    def test_lookups_that_never_return_do_not_pile_up(self):
        release, asked = threading.Event(), []
        self.addCleanup(release.set)
        self.consumer.directory_timeout_s = 0.01
        self.consumer.current_access = lambda tenant, subject: (asked.append(1), release.wait(30))[1] and None
        for _ in range(DIRECTORY_WAITING + 3):
            with self.assertRaises(TimeoutError):
                self.consumer._ask_directory(self.consumer.current_access, "m_100", "a1")
        self.assertEqual(len(asked), DIRECTORY_WAITING)         # the rest were not started
        release.set()
        for _ in range(200):                                    # the slots come back when they return
            if self.consumer._lookups._value == DIRECTORY_WAITING:
                break
            time.sleep(0.01)
        self.consumer.current_access = lambda tenant, subject: self.now
        self.assertEqual(self.consumer._ask_directory(self.consumer.current_access, "m_100", "a1"), self.now)

    def test_the_lookup_sees_the_tenant_scope_and_its_refusal_is_kept(self):
        from finbot.security import AuthError
        seen = contextvars.ContextVar("seen", default="outside")
        seen.set("inside")
        self.assertEqual(self.consumer._ask_directory(lambda t, s: {"ctx": seen.get()}, "m_100", "a1"),
                         {"ctx": "inside"})

        def refuse(tenant, subject):
            raise AuthError("revoked")
        with self.assertRaises(AuthError):
            self.consumer._ask_directory(refuse, "m_100", "a1")


class Retention(Queued):
    """A consumer that runs for days does not keep every result it ever produced."""

    def test_results_kept_are_bounded(self):
        consumer = QueueConsumer(self.queue, self.consumer.worker, revocations=self.workers.revocations,
                                 clock=self.clock, keep_results=2)
        for i in range(5):
            consumer.stats.results.append({"n": i})
        self.assertEqual([r["n"] for r in consumer.stats.results], [3, 4])
        self.assertEqual(self.consumer.stats.results.maxlen, KEEP_RESULTS)

    def test_the_worker_process_keeps_none_and_still_delivers(self):
        from finbot.worker_main import consumer_factory
        consumer = consumer_factory(self.consumer.worker, self.workers.revocations, 5, env={})(self.queue)
        self.run_workers = False
        self.api.service.send(self.token, self.sid, "msg-0001", "why was pay_1001 declined?")
        consumer.clock = self.clock
        consumer.poll_once()
        self.assertEqual((consumer.stats.acked, len(consumer.stats.results)), (1, 0))
        reply = self.store.reply(self.sid, "msg-0001")
        self.assertTrue(reply["answer"])
        self.assertNotIn("authorization_expired", reply.get("reasons") or [])


class InlineMode(unittest.TestCase):
    def test_a_token_revoked_while_the_turn_runs_stops_it(self):
        c = container(Clock())
        self.addCleanup(c.close)
        token = c.verifier.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer"})
        sid = c.service.start(token)
        engine, jti = c.chatbot.engine(), c.verifier.verify(token).token_id
        create = engine.create
        engine.create = lambda *a, **k: (create(*a, **k), c.revocations.revoke_token(jti, tenant_id="m_100"))[0]
        r = c.service.send(token, sid, "msg-0001", f"why did {DECLINED} fail?")
        self.assertEqual((r["answer"], r["blocked_by"], r["tools"]), (replies.SIGN_IN_AGAIN, "identity", []))

    def expiring(self, when):
        """One inline turn with a one-second token; `when(response)` says at which model reply
        the clock jumps past the token's end and the leeway. Returns (reply, tools run)."""
        clock = Clock()
        c = container(clock)
        self.addCleanup(c.close)
        token = c.verifier.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer"}, ttl_s=1)
        sid = c.service.start(token)
        engine, tools = c.chatbot.engine(), []
        create, runner = engine.create, c.toolbox._runner

        def model(*a, **k):
            resp = create(*a, **k)
            if when(resp):
                clock.t += 32
            return resp

        def recording(session):
            run = runner(session)
            return lambda name, args: (tools.append(name), run(name, args))[1]
        engine.create, c.toolbox._runner = model, recording
        return c.service.send(token, sid, "msg-0001", f"why did {DECLINED} fail?"), tools

    def test_a_token_that_runs_out_while_the_turn_runs_stops_it(self):
        for at, when in (("during generation", lambda resp: True),
                         ("before the commit", lambda resp: resp.stop_reason != "tool_use")):
            with self.subTest(at):
                r, tools = self.expiring(when)
                self.assertEqual((r["answer"], r["blocked_by"], r["reasons"]),
                                 (replies.SIGN_IN_AGAIN, "identity", ["authorization_expired"]))
                if at == "during generation":
                    self.assertEqual(tools, [])

    def test_a_token_with_time_left_is_answered(self):
        r, tools = self.expiring(lambda resp: False)
        self.assertIn("declined", r["answer"])
        self.assertTrue(tools)

    def test_the_turn_runs_with_the_access_in_the_token(self):
        c = container(Clock())
        self.addCleanup(c.close)
        seen = []
        handle = c.worker.handle
        c.worker.handle = lambda sid, msg, text, principal=None, allowed=None: (
            seen.append(principal), handle(sid, msg, text, principal, allowed))[1]
        token = c.verifier.issue({"sub": "u1", "tenant_id": "m_100", "role": "customer"})
        c.service.send(token, c.service.start(token), "msg-0001", f"why did {DECLINED} fail?")
        self.assertEqual(seen, [{"role": "customer", "groups": [], "scopes": None}])


class Wiring(unittest.TestCase):
    def test_queue_mode_needs_a_queue(self):
        c = Container(Settings(llm_provider="fake", guardrail_provider="local", kb_path="/nonexistent",
                               data_dir="", store_path=":memory:", dispatch="queue"))
        self.addCleanup(c.close)
        with self.assertRaises(ValueError):
            _ = c.dispatcher

    def worker_consumer(self, env):
        from finbot.worker_main import consumer_factory
        c = container(Clock())
        self.addCleanup(c.close)
        return consumer_factory(c.worker, c.revocations, 5, env)(InMemoryQueue()), c

    def test_the_worker_process_asks_the_directory_it_is_given(self):
        consumer, c = self.worker_consumer({"FINBOT_DIRECTORY": "directory_stub:connect"})
        self.assertEqual(consumer.current_access("m_100", "a1"),
                         {"role": "support", "groups": ["risk"], "scopes": None})
        self.assertIsNone(consumer.current_access("m_100", "gone"))         # a disabled account runs nothing
        self.assertIs(consumer.revocations, c.revocations)
        self.assertTrue(consumer.require_principal)

    def test_without_a_directory_the_worker_says_what_is_not_checked_or_refuses_to_start(self):
        with self.assertLogs("finbot.worker", "WARNING") as seen:
            consumer, c = self.worker_consumer({})
        self.assertIn("no directory connected", "\n".join(seen.output))
        self.assertIsNone(consumer.current_access)
        self.assertIs(consumer.revocations, c.revocations)                 # revoking the person still stops them
        for env in ({"FINBOT_REQUIRE_DIRECTORY": "1"}, {"FINBOT_DIRECTORY": "os:system; rm"},
                    {"FINBOT_DIRECTORY": "directory_stub"}, {"FINBOT_DIRECTORY": "directory_stub:broken"}):
            with self.assertRaises(ValueError):
                self.worker_consumer(env)

    def test_inline_is_the_default(self):
        c = container(Clock())
        self.addCleanup(c.close)
        self.assertEqual(c.service.dispatch.mode, "inline")


if __name__ == "__main__":
    unittest.main()
