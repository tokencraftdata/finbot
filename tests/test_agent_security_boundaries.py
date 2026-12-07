"""Regressions for agent-service DLP, complete tool schemas, and in-flight identity expiry."""
import dataclasses
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_agentkit import Script, calls, text
from test_layers import Clock

from finbot.agent_identity import GrantDenied, GrantIssuer
from finbot.agent_service import AgentService
from finbot.agentkit import AgentSession, AgentSpec, Platform, SpecError, Tool
from finbot.security import Forbidden, HmacJwtVerifier
from finbot.security_gateway import _check_args
from finbot.store import SessionStore
from finbot.store_dynamo import DynamoSessionStore, InMemoryDynamo

EMPTY = {"type": "object", "additionalProperties": False, "properties": {}}
NESTED = {
    "type": "object", "additionalProperties": False,
    "required": ["enabled", "filter", "label", "ids"],
    "properties": {
        "enabled": {"type": "boolean"},
        "filter": {"type": "object", "additionalProperties": False, "required": ["limit"],
                   "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 5}}},
        "label": {"type": "string", "minLength": 1, "maxLength": 3},
        "ids": {"type": "array", "minItems": 1, "maxItems": 2, "uniqueItems": True,
                "items": {"type": "integer"}},
    },
}
VALID = {"enabled": False, "filter": {"limit": 3}, "label": "ok", "ids": [1, 2]}


class BoundaryCase(unittest.TestCase):
    def make(self, model=None, schema=None, handler=None, writes=False, approver=None, dynamo=False):
        self.clock = Clock()
        self.model = model or Script(text("I can help."))
        self.seen = []

        def read(caller, args):
            self.seen.append(args)
            return {"status": "found", "data": {}}

        scope = "records:write" if writes else "records:read"
        spec = AgentSpec("probe", "Look up the requested record.",
                         (Tool("lookup", "Lookup", schema or EMPTY, scope, handler or read),),
                         {"analyst": frozenset({scope})})
        self.platform = Platform(clock=self.clock)
        self.agent = self.platform.register(spec, self.model, approver=approver)
        self.store = (DynamoSessionStore(InMemoryDynamo(), clock=self.clock) if dynamo
                      else SessionStore(clock=self.clock))
        if hasattr(self.store, "close"):
            self.addCleanup(self.store.close)
        self.verifier = HmacJwtVerifier("synthetic-regression-key-at-least-32-characters", clock=self.clock)
        self.token = self.verifier.issue({"sub": "alice", "tenant_id": "tenant_a", "role": "analyst"}, ttl_s=60)
        self.service = AgentService(self.platform, self.store, self.verifier, lease_s=300)
        self.sid = self.service.start(self.token, "probe")
        self.who = self.verifier.verify(self.token)

    def send(self, message="Look up the record", msg_id="message1"):
        return self.service.send(self.token, "probe", self.sid, msg_id, message)

    def slow_model(self, advance, on_call=1):
        real = self.model.create
        count = 0

        def create(*args):
            nonlocal count
            count += 1
            if count == on_call:
                self.clock.t += advance
            return real(*args)
        self.model.create = create


class InputDlp(BoundaryCase):
    def test_secrets_are_masked_before_model_history_and_journal_on_both_stores(self):
        for dynamo in (False, True):
            with self.subTest(dynamo=dynamo):
                self.make(dynamo=dynamo)
                secrets = [self.token, "-----BEGIN PRIVATE KEY-----\nSYNTHETIC\n-----END PRIVATE KEY-----"]
                journaled = []
                real = self.store.begin_turn

                def begin(sid, msg, worker, user_text):
                    journaled.append(user_text)
                    return real(sid, msg, worker, user_text)
                self.store.begin_turn = begin
                reply = self.send("Please inspect these values: " + " ".join(secrets))
                surfaces = [json.dumps(self.model.seen), json.dumps(self.store.load(self.sid)[1]),
                            " ".join(journaled), json.dumps(reply)]
                self.assertTrue(self.model.seen)
                for surface in surfaces:
                    self.assertNotIn(self.token, surface)
                    self.assertNotIn("SYNTHETIC", surface)
                self.assertIn("[REDACTED]", journaled[0])

    def test_direct_sdk_input_and_unavailable_turn_are_also_masked(self):
        self.make(model=Script(TimeoutError("offline")))
        session = self.agent.new_session(self.who)
        turn = self.agent.ask(session, "Check this value: " + self.token, self.who)
        self.assertEqual(turn.blocked_by, "unavailable")
        self.assertNotIn(self.token, json.dumps(self.model.seen))
        self.assertNotIn(self.token, json.dumps(session.dump()))

    def test_ordinary_input_is_preserved(self):
        self.make()
        self.send("Please inspect the record")
        self.assertEqual(self.model.seen[0]["messages"][0]["content"], "Please inspect the record")


class ToolSchemas(BoundaryCase):
    def test_invalid_nested_arguments_never_reach_handler(self):
        variants = [
            {"enabled": "false"}, {"filter": {"limit": 999}}, {"filter": {"limit": 3, "extra": True}},
            {"filter": {}}, {"filter": []}, {"label": "too-long"}, {"label": ""},
            {"ids": "not-an-array"}, {"ids": ["wrong-type"]}, {"ids": [1, 1]}, {"ids": [1, 2, 3]},
        ]
        for changes in variants:
            with self.subTest(changes=changes):
                self.make(model=Script(calls(("lookup", {**VALID, **changes})), text("Done.")), schema=NESTED)
                self.send()
                self.assertEqual(self.seen, [])
                self.assertEqual(self.agent.spec.tools[0].input_schema, NESTED)

    def test_valid_nested_arguments_reach_handler(self):
        self.make(model=Script(calls(("lookup", VALID)), text("Done.")), schema=NESTED)
        self.send()
        self.assertEqual(self.seen, [VALID])

    def test_combined_constraints_and_local_references(self):
        schema = {**EMPTY, "$defs": {"level": {"type": "integer", "minimum": 1, "maximum": 5, "enum": [1, 3]}},
                  "properties": {"level": {"$ref": "#/$defs/level"},
                                 "name": {"allOf": [{"type": "string"}, {"maxLength": 3}]}}}
        self.assertEqual(_check_args(schema, {"level": 3, "name": "abc"}), [])
        self.assertTrue(_check_args(schema, {"level": 2}))
        self.assertTrue(_check_args(schema, {"name": "abcd"}))

    def test_bad_or_external_schema_is_rejected_at_registration(self):
        for prop in ({"type": "unknown"}, {"$ref": "https://example.invalid/schema"}):
            with self.subTest(prop=prop), self.assertRaises(SpecError):
                self.make(schema={**EMPTY, "properties": {"value": prop}})

    def test_unresolvable_reference_fails_closed_at_execution(self):
        self.assertEqual(_check_args({**EMPTY, "properties": {"value": {"$ref": "#/$defs/missing"}}},
                                     {"value": 1}), ["invalid_schema"])


class InFlightExpiry(BoundaryCase):
    def test_expiry_during_model_call_blocks_tool(self):
        self.make(model=Script(calls(("lookup", {})), text("Done.")))
        self.slow_model(100)
        reply = self.send()
        self.assertEqual((reply["blocked_by"], reply["reasons"], self.seen), ("identity", ["token_expired"], []))

    def test_expiry_between_tools_stops_next_tool(self):
        def handler(who, args):
            self.seen.append(args)
            self.clock.t += 60
            return {"status": "found", "data": {}}
        self.make(model=Script(calls(("lookup", {}), ("lookup", {})), text("Done.")), handler=handler)
        reply = self.send()
        self.assertEqual(reply["blocked_by"], "identity")
        self.assertEqual(len(self.seen), 1)

    def test_expiry_during_answer_generation_withholds_answer(self):
        self.make(model=Script(text("The record is safe.")))
        self.slow_model(60)
        reply = self.send()
        self.assertEqual(reply["blocked_by"], "identity")
        self.assertNotIn("The record is safe.", json.dumps(reply))
        self.assertNotIn("The record is safe.", json.dumps(self.store.load(self.sid)[1]))

    def test_expiry_during_approval_blocks_write(self):
        def approve(*args):
            self.clock.t += 60
            return True
        self.make(model=Script(calls(("lookup", {})), text("Done.")), writes=True, approver=approve)
        reply = self.send()
        self.assertEqual(reply["blocked_by"], "identity")
        self.assertEqual(self.seen, [])

    def test_expiry_during_commit_withholds_response(self):
        self.make()
        real = self.store.commit_turn

        def commit(*args):
            result = real(*args)
            self.clock.t += 60
            return result
        self.store.commit_turn = commit
        with self.assertRaises(Forbidden):
            self.send()

    def test_refresh_uses_current_token_lifetime(self):
        self.make()
        self.clock.t += 61
        self.token = self.verifier.issue({"sub": "alice", "tenant_id": "tenant_a", "role": "analyst"}, ttl_s=300)
        self.assertIsNone(self.send()["blocked_by"])
        saved = AgentSession.load(self.store.load(self.sid)[1])
        self.assertEqual(saved.caller.principal().expires_at, self.clock() + 300)

    def test_timestamp_roundtrip_and_legacy_session(self):
        self.make()
        session = self.agent.new_session(self.who)
        restored = AgentSession.load(session.dump())
        self.assertEqual(restored.caller.principal().expires_at, self.who.expires_at)
        self.assertEqual(restored.caller.principal().issued_at, self.who.issued_at)
        old = session.dump()
        del old["caller"]["expires_at"]
        del old["caller"]["issued_at"]
        old_session = AgentSession.load(old)
        self.assertIsNone(self.agent.ask(old_session, "hello", self.who).blocked_by)
        self.assertEqual(old_session.caller.expires_at, self.who.expires_at)

    def test_linked_agent_retains_token_expiry(self):
        self.make(model=Script(calls(("ask_target", {"question": "look up the record"})), text("Done.")))
        target_model = Script(calls(("target_lookup", {})), text("Done."))
        target_seen = []
        target = AgentSpec("target", "Look up records.",
                           (Tool("target_lookup", "Lookup", EMPTY, "records:read",
                                 lambda *a: target_seen.append(1) or {"status": "found", "data": {}}),),
                           {"analyst": frozenset({"records:read"})})
        self.platform.register(target, target_model)
        self.platform.link("probe", "target", roles=["analyst"])
        self.sid = self.service.start(self.token, "probe")
        real = target_model.create

        def slow(*args):
            self.clock.t += 60
            return real(*args)
        target_model.create = slow
        self.assertEqual(self.send()["blocked_by"], "identity")
        self.assertEqual(target_seen, [])

    def test_handoff_retains_caller_timestamps(self):
        self.make()
        spec = dataclasses.replace(self.agent.spec, name="target", tools=(
            dataclasses.replace(self.agent.spec.tools[0], name="target_lookup"),))
        self.platform.register(spec, Script(text("Done.")))
        new = self.platform.hand_off(self.agent.new_session(self.who), "target", self.who)
        self.assertEqual(new.caller.principal().expires_at, self.who.expires_at)


class GrantLifetime(unittest.TestCase):
    def test_grant_is_capped_and_invalid_at_exact_expiry(self):
        clock = Clock()
        issuer = GrantIssuer(clock=clock, ttl_s=300)
        expiry = clock() + 10
        token = issuer.mint("alice", "tenant_a", "session", ["payments:read"], expires_at=expiry)
        def verify():
            return issuer.verify(token, tool="get_transaction", tenant_id="tenant_a", session_id="session")
        self.assertEqual(verify().expires_at, expiry)
        clock.t = expiry
        with self.assertRaises(GrantDenied):
            verify()

    def test_expired_nonfinite_or_long_lifetimes(self):
        clock = Clock()
        issuer = GrantIssuer(clock=clock, ttl_s=300)
        for expiry in (clock(), clock() - 1, float("nan"), float("inf")):
            with self.subTest(expiry=expiry), self.assertRaises(GrantDenied):
                issuer.mint("alice", "tenant_a", "session", ["payments:read"], expires_at=expiry)
        token = issuer.mint("alice", "tenant_a", "session", ["payments:read"], expires_at=clock() + 1000)
        self.assertEqual(issuer.verify(token, tool="get_transaction", tenant_id="tenant_a",
                                       session_id="session").expires_at, clock() + 300)
