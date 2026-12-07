"""A tool in a pod of its own: the runner trusts only the grant, and holds only a public key."""
import base64
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from wsgiref.simple_server import WSGIRequestHandler, make_server

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, HERE]

try:
    from test_keys import FakeKms  # noqa: E402
except ImportError:                                # the cryptography package is not installed
    FakeKms = None
from test_agentkit import Script, calls, text  # noqa: E402

from finbot import sandbox  # noqa: E402
from finbot.agent_identity import GrantIssuer  # noqa: E402
from finbot.agentkit import AgentSpec, Platform, Tool  # noqa: E402
from finbot.sandbox import Scratch, writing  # noqa: E402
from finbot.security import Principal  # noqa: E402
from finbot.tool_runner import ToolRunner, from_env, remote  # noqa: E402

logging.getLogger("finbot.tools").addHandler(logging.NullHandler())     # refusals are logged; keep the run quiet
ANA = Principal("ana", "sec_alpha", "analyst")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["indicator"],
          "properties": {"indicator": {"type": "string", "maxLength": 80}}}
TOOLS = {"lookup": ("sandbox_tools:lookup", "intel:read")}


def spec(handler, name="triage", scope="intel:read"):
    return AgentSpec(name, "Triage test agent. Looks up indicators.",
                     (Tool("lookup", "Look up an indicator.", SCHEMA, scope, handler),), {"analyst": {scope}})


@unittest.skipIf(FakeKms is None, "needs the cryptography package")
class ToolPod(unittest.TestCase):
    def setUp(self):
        from finbot.keys import KmsGrantSigner, PublicKeyVerifier
        self.kms = FakeKms()
        signer = KmsGrantSigner(self.kms.key_id, client=self.kms)
        self.platform_grants = GrantIssuer(signer=signer)                     # the agent's side: can sign
        self.der, self.kid = signer.public_key_der(), signer.kid
        self.pod_grants = GrantIssuer(signer=PublicKeyVerifier(self.der, self.kid))   # the pod's side: cannot
        self.runner = ToolRunner(TOOLS, self.pod_grants, "triage", root=HERE)
        self.sent = []

    def wire(self, body, grant, path="/v1/tools/lookup", runner=None):
        """The network, replaced: hand the request to the runner as WSGI."""
        self.sent.append((body, grant))
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": path, "wsgi.input": io.BytesIO(body),
               "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/json"}
        if grant:
            env["HTTP_AUTHORIZATION"] = f"Bearer {grant}"
        got = {}
        out = (runner or self.runner)(env, lambda status, headers: got.update(status=status))
        return int(got["status"][:3]), b"".join(out)

    def agent(self, model, **kw):
        p = Platform(grants=self.platform_grants)
        return p.register(spec(remote("http://finbot-tool:8080/v1/tools/lookup", send=self.wire), **kw), model)

    def post(self, caller, grant, args=None, **kw):
        code, raw = self.wire(json.dumps({"caller": caller, "args": args or {"indicator": "x"}}).encode(), grant, **kw)
        return code, json.loads(raw)

    def grant(self, issuer=None, **kw):
        base = {"subject": "ana", "tenant_id": "sec_alpha", "session_id": "sec_alpha.s-1", "scopes": {"intel:read"},
                "actor": "triage", "audience": "triage-tools", "exact": True}
        base.update(kw)
        return (issuer or self.platform_grants).mint(base.pop("subject"), base.pop("tenant_id"),
                                                     base.pop("session_id"), base.pop("scopes"), **base)

    WHO = {"tenant_id": "sec_alpha", "subject": "ana", "session_id": "sec_alpha.s-1"}

    def test_one_call_at_a_time_makes_a_second_call_wait_its_turn(self):
        running, most, lock = [0], [0], threading.Lock()
        runner = ToolRunner(TOOLS, self.pod_grants, "triage", root=HERE, one_at_a_time=True, wait_s=5)
        name = next(iter(runner.tools))
        scope = runner.tools[name][1]

        def slow(caller, args):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.05)
            with lock:
                running[0] -= 1
            return {"status": "found", "source": "x", "data": {}}
        runner.tools[name] = (slow, scope)
        codes = []
        threads = [threading.Thread(target=lambda: codes.append(self.post(self.WHO, self.grant(), runner=runner)[0]))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual((sorted(codes), most[0]), ([200] * 4, 1))

    def test_a_call_that_cannot_get_its_turn_is_told_the_pod_is_busy(self):
        runner = ToolRunner(TOOLS, self.pod_grants, "triage", root=HERE, one_at_a_time=True, wait_s=0.01)
        runner._turn.acquire()                                       # another call is running
        code, body = self.post(self.WHO, self.grant(), runner=runner)
        self.assertEqual((code, body), (503, {"error": "busy"}))
        runner._turn.release()
        self.assertEqual(self.post(self.WHO, self.grant(), runner=runner)[0], 200)       # and it is free again

    def test_the_setting_comes_from_the_environment(self):
        env = {"FINBOT_TOOLS": "lookup=sandbox_tools:lookup@intel:read", "FINBOT_TOOL_AGENT": "triage",
               "FINBOT_TOOL_ROOT": HERE, "FINBOT_GRANT_PUBLIC_DER": base64.b64encode(self.der).decode(),
               "FINBOT_GRANT_KID": self.kid, "FINBOT_TOOL_TENANTS": "sec_alpha"}
        self.assertIsNone(from_env(env)._turn)
        self.assertIsNotNone(from_env({**env, "FINBOT_TOOL_ONE_AT_A_TIME": "1"})._turn)

    def test_every_call_and_every_refusal_leaves_a_line_without_the_arguments(self):
        who = self.WHO
        with self.assertLogs("finbot.tools", "INFO") as seen:
            self.post(who, self.grant(), args={"indicator": "203.0.113.9"})
            self.post({**who, "tenant_id": "sec_beta"}, self.grant())
            self.post(who, None)
        lines = "\n".join(seen.output)
        for part in ("tool call tool=lookup tenant=sec_alpha", "grant refused", "another tenant", "no grant"):
            self.assertIn(part, lines)
        self.assertNotIn("203.0.113.9", lines)

    def test_an_agent_calls_a_tool_in_another_pod_and_gets_its_answer(self):
        model = Script(calls(("lookup", {"indicator": "198.51.100.7"})), text("Seen before."))
        agent = self.agent(model)
        session = agent.new_session(ANA)
        turn = agent.ask(session, "have we seen 198.51.100.7?", ANA)
        self.assertEqual(turn.tools_called, [{"name": "lookup", "status": "found"}])
        self.assertIn("seen in 2 earlier alerts", json.dumps(model.seen[-1]["messages"]))
        body, grant = self.sent[0]
        self.assertEqual(sorted(json.loads(body)["caller"]), ["session_id", "subject", "tenant_id"])
        self.assertEqual(len(grant.split(".")), 3)
        self.assertEqual(self.kms.calls, ["sign"])                    # signed in KMS, once for the round

    def test_the_tool_is_told_only_what_the_grant_proves(self):
        code, reply = self.post({**self.WHO, "role": "admin", "scopes": ["everything:write"]}, self.grant())
        self.assertEqual(code, 200)
        self.assertEqual(reply["data"]["told"], ["agent", "scopes", "session_id", "subject", "tenant_id"])

    def test_a_write_key_reaches_the_tool_and_is_not_taken_for_anything_proven(self):
        pod = ToolRunner({"lookup": ("sandbox_tools:key", "intel:read")}, self.pod_grants, "triage", root=HERE)
        for sent, got in (("0a1b" * 12, "0a1b" * 12), ("../../etc", ""), (7, ""), (None, "")):
            body = json.dumps({"caller": self.WHO, "args": {}, "key": sent}).encode()
            code, raw = self.wire(body, self.grant(), runner=pod)
            self.assertEqual((code, json.loads(raw)["data"]), (200, {"key": got}))

    def test_a_tool_in_another_pod_is_sent_the_key_of_the_write_it_is_making(self):
        look = calls(("lookup", {"indicator": "x"}))
        agent = self.agent(Script(look, text("ok"), look, text("ok")))
        session = agent.new_session(ANA)
        agent.ask(session, "have we seen x?", ANA)
        with writing("5e6f"):
            agent.ask(session, "and again?", ANA)
        self.assertEqual([json.loads(body)["key"] for body, _ in self.sent], ["", "5e6f"])

    def test_a_pod_serves_only_the_tenants_it_was_started_for(self):
        beta = ToolRunner(TOOLS, self.pod_grants, "triage", root=HERE, tenants={"sec_beta"})
        with self.assertLogs("finbot.tools", "WARNING") as seen:
            code, reply = self.post(self.WHO, self.grant(), runner=beta)      # a good grant, the wrong pod
        self.assertEqual((code, "data" in reply), (403, False))
        self.assertIn("does not serve that tenant", "\n".join(seen.output))
        alpha = ToolRunner(TOOLS, self.pod_grants, "triage", root=HERE, tenants={"sec_alpha", "sec_gamma"})
        self.assertEqual(self.post(self.WHO, self.grant(), runner=alpha)[0], 200)
        with self.assertRaises(ValueError):
            ToolRunner(TOOLS, self.pod_grants, "triage", root=HERE, tenants=set())

    def test_what_a_call_leaves_behind_is_gone_before_the_next_call(self):
        root, shm = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(lambda: [shutil.rmtree(d, ignore_errors=True) for d in (root, shm)])
        pod = ToolRunner({"leave": ("sandbox_tools:leave", "intel:read"), "find": ("sandbox_tools:find", "intel:read")},
                         self.pod_grants, "triage", root=HERE, scratch=Scratch(root, (shm,)))

        def call(tool, who, grant):
            body = json.dumps({"caller": who, "args": {"folders": [root, shm]}}).encode()
            code, raw = self.wire(body, grant, path=f"/v1/tools/{tool}", runner=pod)
            self.assertEqual(code, 200)
            return json.loads(raw)["data"]
        left = call("leave", self.WHO, self.grant())
        self.assertEqual(len(left["left"]), 4)                            # it wrote everywhere it tried
        self.assertTrue(left["tmpdir"].startswith(os.path.realpath(root)) or left["tmpdir"].startswith(root))
        other = {**self.WHO, "tenant_id": "sec_beta", "session_id": "sec_beta.s-9"}
        seen = call("find", other, self.grant(tenant_id="sec_beta", session_id="sec_beta.s-9"))
        self.assertEqual(seen, {"seen": []})
        self.assertEqual(os.listdir(shm), [Scratch.MARK])
        self.assertEqual(sorted(os.listdir(root)), [Scratch.MARK, f"w-{os.getpid()}"])
        self.assertEqual(os.listdir(os.path.join(root, f"w-{os.getpid()}")), [])

    def test_no_grant_or_a_wrong_one_runs_nothing(self):
        forged = GrantIssuer(key=b"k" * 32, kid=self.kid)             # someone who can reach the pod, not KMS
        cases = {"no grant": "", "not a grant": "abc", "forged": self.grant(forged),
                 "another agent's": self.grant(actor="access_review", audience="access_review-tools"),
                 "the support bot's": self.platform_grants.mint("ana", "sec_alpha", "sec_alpha.s-1", {"read:*"}),
                 "lacks the scope": self.grant(scopes={"alerts:read"}),
                 "a wildcard scope": self.grant(scopes={"read:*"}),
                 "another session": self.grant(session_id="sec_alpha.s-2"),
                 "another person": self.grant(subject="bob")}
        for why, grant in cases.items():
            with self.subTest(why):
                code, reply = self.post(self.WHO, grant)
                self.assertIn(code, (401, 403))
                self.assertNotIn("data", reply)

    def test_a_grant_for_one_tenant_cannot_read_another_tenants_data(self):
        code, reply = self.post({**self.WHO, "tenant_id": "sec_beta"}, self.grant())
        self.assertEqual((code, reply), (403, {"error": "forbidden"}))
        code, reply = self.post(self.WHO, self.grant())
        self.assertEqual(reply["data"]["note"], "seen in 2 earlier alerts")

    def test_an_expired_grant_is_refused(self):
        now = [1000.0]
        signer = self.platform_grants.signer
        old = GrantIssuer(signer=signer, clock=lambda: now[0] - 301).mint(
            "ana", "sec_alpha", "sec_alpha.s-1", {"intel:read"}, actor="triage", audience="triage-tools", exact=True)
        from finbot.keys import PublicKeyVerifier
        runner = ToolRunner(TOOLS, GrantIssuer(signer=PublicKeyVerifier(self.der, self.kid), clock=lambda: now[0]),
                            "triage", root=HERE)
        self.assertEqual(self.post(self.WHO, old, runner=runner)[0], 403)

    def test_the_pod_can_check_a_grant_but_never_make_one(self):
        with self.assertRaises(PermissionError):
            self.grant(self.pod_grants)

    def test_only_listed_tools_exist_and_bad_requests_are_refused(self):
        self.assertEqual(self.post(self.WHO, self.grant(), path="/v1/tools/environment")[0], 404)
        self.assertEqual(self.post(self.WHO, self.grant(), path="/v1/tools/../lookup")[0], 404)
        self.assertEqual(self.post({"tenant_id": "sec_alpha"}, self.grant())[0], 400)
        self.assertEqual(self.post("ana", self.grant())[0], 400)
        code, _ = self.wire(b"{", self.grant())
        self.assertEqual(code, 400)

    def test_a_tool_that_fails_in_the_pod_is_an_error_result_not_a_crash(self):
        runner = ToolRunner({"lookup": ("sandbox_tools:raises", "intel:read")}, self.pod_grants, "triage", root=HERE)
        with self.assertLogs("finbot.tools", "WARNING"):
            self.assertEqual(self.post(self.WHO, self.grant(), runner=runner),
                             (200, {"status": "error", "source": "lookup", "data": None}))

    def test_a_pod_that_did_not_run_the_call_is_a_refusal(self):
        for reply in ((403, b"{}"), (401, b"{}"), (503, b'{"error": "busy"}')):
            model = Script(calls(("lookup", {"indicator": "x"})), text("I could not look that up."))
            p = Platform(grants=self.platform_grants)
            agent = p.register(spec(remote("http://finbot-tool:8080/v1/tools/lookup", send=lambda b, g, r=reply: r)),
                               model)
            turn = agent.ask(agent.new_session(ANA), "have we seen x?", ANA)
            self.assertEqual(turn.tools_called, [{"name": "lookup", "status": "refused"}])

    def test_a_pod_that_fails_or_cannot_be_reached_is_a_plain_tool_error(self):
        for send in (lambda b, g: (500, b"{}"), lambda b, g: (200, b"<html>"), lambda b, g: (200, b"[]"),
                     lambda b, g: (_ for _ in ()).throw(ConnectionRefusedError())):
            model = Script(calls(("lookup", {"indicator": "x"})), text("I could not look that up."))
            p = Platform(grants=self.platform_grants)
            agent = p.register(spec(remote("http://finbot-tool:8080/v1/tools/lookup", send=send)), model)
            turn = agent.ask(agent.new_session(ANA), "have we seen x?", ANA)
            self.assertEqual(turn.tools_called, [{"name": "lookup", "status": "error"}])
            self.assertNotIn("Refused", json.dumps(model.seen[-1]["messages"]))

    def test_over_a_real_socket(self):
        class Quiet(WSGIRequestHandler):
            def log_message(self, *a):
                pass
        server = make_server("127.0.0.1", 0, self.runner, handler_class=Quiet)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        call = remote(f"http://127.0.0.1:{server.server_port}/v1/tools/lookup")
        reply = call(self.WHO, {"indicator": "198.51.100.7"}, self.grant())
        self.assertEqual(reply["data"]["note"], "seen in 2 earlier alerts")

    def test_the_pod_starts_from_its_settings_with_a_public_key_only(self):
        env = {"FINBOT_TOOLS": "lookup=sandbox_tools:lookup@intel:read", "FINBOT_TOOL_AGENT": "triage",
               "FINBOT_TOOL_ROOT": HERE, "FINBOT_GRANT_PUBLIC_DER": base64.b64encode(self.der).decode(),
               "FINBOT_GRANT_KID": self.kid, "FINBOT_TOOL_TENANTS": "sec_alpha, sec_gamma"}
        self.assertEqual(self.post(self.WHO, self.grant(), runner=from_env(env))[0], 200)
        self.assertEqual(from_env(env).tenants, {"sec_alpha", "sec_gamma"})
        self.assertIsNone(from_env({**env, "FINBOT_TOOL_TENANTS": "*"}).tenants)   # said out loud, not by default
        scratch = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, scratch, True)
        self.assertEqual(self.post(self.WHO, self.grant(), runner=from_env({**env, "FINBOT_TOOL_SCRATCH": scratch}))[0],
                         200)
        for bad in ({"FINBOT_TOOL_TENANTS": "sec_alpha,*"}, {"FINBOT_TOOL_TENANTS": " , "},
                    {"FINBOT_TOOL_SWEEP": scratch}, {"FINBOT_TOOL_SCRATCH": os.path.join(scratch, "missing")}):
            with self.assertRaises(ValueError):
                from_env({**env, **bad})
        for missing in env:
            with self.assertRaises(ValueError):
                from_env({k: v for k, v in env.items() if k != missing})
        with self.assertRaises(ValueError):
            from_env({**env, "FINBOT_TOOLS": "lookup=sandbox_tools:lookup"})
        # Started as the pod starts it, the runner turns on INFO logging: each call is an INFO line.
        with mock.patch.dict(os.environ, env), mock.patch("logging.basicConfig") as configured:
            from_env()
        configured.assert_called_once_with(level="INFO")


class ScratchFolders(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_a_folder_something_else_uses_is_refused_because_it_would_be_emptied(self):
        with open(os.path.join(self.root, "someone-elses.txt"), "w") as f:
            f.write("keep me")
        for root, also in ((self.root, ()), (tempfile.mkdtemp(dir=self.root), (self.root,))):
            with self.assertRaises(ValueError):
                Scratch(root, also)
        self.assertTrue(os.path.exists(os.path.join(self.root, "someone-elses.txt")))
        with self.assertRaises(ValueError):
            Scratch(os.path.join(self.root, "missing"))

    def test_a_runner_that_starts_again_takes_its_folder_back_and_clears_a_dead_workers(self):
        first = Scratch(self.root)
        with first.folder():
            pass
        os.makedirs(os.path.join(self.root, "w-999999999", "tool-left"))      # a worker that was killed mid-call
        again = Scratch(self.root)                                         # marked: accepted though not empty
        with again.folder():
            pass
        self.assertEqual(sorted(os.listdir(self.root)), [Scratch.MARK, f"w-{os.getpid()}"])

    def test_a_call_that_is_still_running_keeps_its_folder(self):
        scratch = Scratch(self.root)
        with scratch.folder() as slow:
            with scratch.folder() as quick:
                self.assertNotEqual(slow, quick)
            self.assertEqual((os.path.isdir(slow), os.path.exists(quick)), (True, False))
        self.assertEqual(os.listdir(os.path.dirname(slow)), [])

    # What a hostile tool, running as the runner's own user, can leave in the folder.

    def call(self, scratch, leave):
        with scratch.folder() as work:
            leave(work)

    def test_a_folder_named_like_a_workers_is_not_kept_unless_it_is_one(self):
        scratch = Scratch(self.root)
        for name in ("w-1", f"w-{os.getppid()}", "w-999999999999999999999999999999", "w-0"):
            def stash(work, name=name):
                os.makedirs(os.path.join(self.root, name))
                with open(os.path.join(self.root, name, "stash.txt"), "w") as f:
                    f.write("from an earlier call")
            self.call(scratch, stash)
            self.assertEqual(sorted(os.listdir(self.root)), [Scratch.MARK, f"w-{os.getpid()}"], name)

    def test_another_worker_of_the_same_server_keeps_its_folder(self):
        scratch = Scratch(self.root)
        os.makedirs(os.path.join(self.root, "w-4242", "tool-running"))
        with mock.patch.object(sandbox, "_parent_of", lambda pid: os.getppid() if pid == 4242 else None):
            self.call(scratch, lambda work: None)
            self.assertTrue(os.path.isdir(os.path.join(self.root, "w-4242", "tool-running")))
        self.call(scratch, lambda work: None)                       # that worker is gone: so is its folder
        self.assertEqual(sorted(os.listdir(self.root)), [Scratch.MARK, f"w-{os.getpid()}"])

    def test_a_folder_made_unreadable_is_still_removed(self):
        shm = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, shm, True)
        scratch = Scratch(self.root, (shm,))

        def hide(work):
            for d in (self.root, shm, work):
                os.makedirs(os.path.join(d, "hidden", "deeper"))
                with open(os.path.join(d, "hidden", "deeper", "note.txt"), "w") as f:
                    f.write("from an earlier call")
                os.chmod(os.path.join(d, "hidden", "deeper"), 0o000)
                os.chmod(os.path.join(d, "hidden"), 0o300)            # can be entered, cannot be listed
        self.call(scratch, hide)
        self.assertEqual(os.listdir(shm), [Scratch.MARK])
        self.assertEqual(sorted(os.listdir(self.root)), [Scratch.MARK, f"w-{os.getpid()}"])
        self.assertEqual(os.listdir(os.path.join(self.root, f"w-{os.getpid()}")), [])

    def test_links_are_removed_not_followed(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        with open(os.path.join(outside, "keep.txt"), "w") as f:
            f.write("not the runner's")
        scratch = Scratch(self.root)

        def link(work):
            os.symlink(outside, os.path.join(self.root, "w-1"))
            os.symlink(outside, os.path.join(work, "out"))
            os.unlink(os.path.join(self.root, Scratch.MARK))
            os.symlink(os.path.join(outside, "keep.txt"), os.path.join(self.root, Scratch.MARK))
        self.call(scratch, link)
        self.assertEqual(os.listdir(outside), ["keep.txt"])
        self.assertEqual(sorted(os.listdir(self.root)), [Scratch.MARK, f"w-{os.getpid()}"])
        self.assertFalse(os.path.islink(os.path.join(self.root, Scratch.MARK)))   # and the mark is put back

    def test_a_call_that_starts_while_another_is_swept_keeps_its_folder(self):
        scratch, started, errors = Scratch(self.root), threading.Event(), []
        real = sandbox._remove

        def slow_remove(path):                     # a second call starts in the middle of the first one's sweep
            if not started.is_set():
                started.set()
                second.start()
                time.sleep(0.05)
            return real(path)

        def later():
            try:
                with scratch.folder() as work:
                    time.sleep(0.05)
                    with open(os.path.join(work, "reply.json"), "w") as f:
                        f.write("{}")
            except Exception as e:  # noqa: BLE001 - reported to the test
                errors.append(e)
        second = threading.Thread(target=later)
        self.call(scratch, lambda work: None)
        with mock.patch.object(sandbox, "_remove", slow_remove):
            with scratch.folder() as work:
                open(os.path.join(work, "x"), "w").close()
            second.join(5)
        self.assertEqual(errors, [])

    def test_a_sweep_that_fails_keeps_the_reply_and_stops_the_next_call(self):
        scratch = Scratch(self.root)
        with mock.patch.object(sandbox, "_remove", lambda path: [path]):
            with scratch.folder() as work:                           # this call's reply is not lost
                open(os.path.join(work, "x"), "w").close()
            with self.assertRaises(sandbox.SandboxError):
                with scratch.folder():
                    self.fail("a call ran beside what an earlier one left")
        with scratch.folder():                                       # the sweep works again: so do calls
            pass
        self.assertEqual(os.listdir(os.path.join(self.root, f"w-{os.getpid()}")), [])

    def test_a_sweep_that_raises_does_not_fail_the_call(self):
        scratch = Scratch(self.root)
        with mock.patch.object(sandbox, "_sibling", mock.Mock(side_effect=OverflowError)):
            os.makedirs(os.path.join(self.root, "w-77"))
            with scratch.folder():
                pass
            with self.assertRaises(sandbox.SandboxError):
                with scratch.folder():
                    pass


class Client(unittest.TestCase):
    def test_only_a_plain_tool_address_is_accepted(self):
        for bad in ("file:///etc/passwd", "http://user:pw@host/v1/tools/lookup", "http://host/v1/tools/lookup?x=1",
                    "http://host/other", "ftp://host/v1/tools/lookup", "http:///v1/tools/lookup"):
            with self.assertRaises(ValueError, msg=bad):
                remote(bad)
        self.assertTrue(remote("https://finbot-tool.finbot.svc:8443/v1/tools/lookup").wants_grant)


class Manifest(unittest.TestCase):
    def test_the_tool_pod_has_no_role_no_token_and_no_way_out(self):
        with open(os.path.join(ROOT, "deploy", "k8s", "tool-runner.yaml")) as f:
            pod = f.read()
        with open(os.path.join(ROOT, "deploy", "k8s", "networkpolicy.yaml")) as f:
            net = f.read()
        self.assertNotIn("role-arn", pod)
        self.assertEqual(pod.count("automountServiceAccountToken: false"), 2)
        self.assertNotIn("configMapRef", pod)                         # none of the agents' settings either
        for line in ("readOnlyRootFilesystem: true", "runAsNonRoot: true", 'capabilities: {drop: ["ALL"]}',
                     "enableServiceLinks: false"):
            self.assertIn(line, pod)
        self.assertIn("matchExpressions: [{key: app, operator: NotIn, values: [finbot-tool]}]", net)
        self.assertIn("name: default-deny", net)
        # one tenant set per Deployment, and nothing a call writes outlives it
        for line in ("{name: FINBOT_TOOL_TENANTS, value: REPLACE_ME}", "{name: FINBOT_TOOL_SCRATCH, value: /tmp}",
                     "{name: FINBOT_TOOL_SWEEP, value: /dev/shm}"):
            self.assertIn(line, pod)
        self.assertEqual(re.findall(r"mountPath: (\S+)\}", pod), ["/tmp"])  # the only writable mount is swept
        self.assertIn("kind: PodDisruptionBudget", pod)
        self.assertIn("livenessProbe:\n            tcpSocket:", pod)    # a busy pod must not look dead
        # room for every tool process the pod can run at once: workers x threads x the runner's default
        workers, threads = (int(re.search(rf'"--{k}", "(\d+)"', pod).group(1)) for k in ("workers", "threads"))
        limit_mb = int(re.search(r"limits: \{cpu: \"\d+\", memory: (\d+)Mi\}", pod).group(1))
        self.assertGreater(limit_mb, workers * threads * 512)
        egress = [doc for doc in pod.split("---") if "policyTypes: [Egress]" in doc]
        self.assertEqual(len(egress), 1)
        self.assertNotIn("matchLabels: {app: finbot-tool}\n  policyTypes", egress[0])   # it is the agents' egress


if __name__ == "__main__":
    unittest.main()
