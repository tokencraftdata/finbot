"""Regression tests for the security review findings (docs/security.md, "Security review").

Each test is the attack as it was reported, and asserts it now fails.
"""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finbot.agent_identity import allows, effective_scopes  # noqa: E402
from finbot.http_api import App  # noqa: E402
from finbot.security import (  # noqa: E402
    LEEWAY_S,
    MAX_TOKEN_TTL_S,
    NO_SCOPES,
    AuthError,
    Authorizer,
    Forbidden,
    HmacJwtVerifier,
    Principal,
    Revocations,
    b64url_encode,
    check_lifetime,
    hs256_sign,
)
from finbot.service import BadRequest  # noqa: E402
from finbot.store import SessionStore  # noqa: E402
from finbot.store_dynamo import DynamoSessionStore, InMemoryDynamo  # noqa: E402
from finbot.tickets import DONE, InMemoryTickets, TicketDesk, open_ticket  # noqa: E402
from tests.test_layers import SECRET, Clock, container  # noqa: E402
from tests.test_platform_security import call  # noqa: E402

CLAIMS = {"sub": "u1", "tenant_id": "m_100", "role": "customer"}


class Claims(unittest.TestCase):
    """Claims are checked, never coerced."""

    def test_null_and_non_string_identity_claims_are_refused(self):
        for bad in ({"sub": None}, {"tenant_id": None}, {"role": None}, {"sub": 7}, {"tenant_id": ["m_100"]},
                    {"tenant_id": ""}, {"role": ""}, {"tenant_id": "m_100.evil"}, {"tenant_id": "m#100"},
                    {"tenant_id": "a/b"}, {"groups": None}, {"groups": [{"x": 1}]}, {"groups": "support"},
                    {"scope": 5}, {"scope": [1]}, {"scp": {"a": 1}}, {"jti": 9}):
            with self.subTest(bad=bad), self.assertRaises(AuthError):
                Principal.from_claims({**CLAIMS, **bad})

    def test_two_tokens_without_a_user_are_not_the_same_user(self):
        # `sub: null` used to become the subject "None", shared by every such token.
        clock = Clock()
        c = container(clock)
        self.addCleanup(c.close)
        with self.assertRaises(AuthError):
            c.service.start(c.verifier.issue({**CLAIMS, "sub": None}))

    def test_missing_claims_still_say_which(self):
        with self.assertRaisesRegex(AuthError, "missing claim tenant_id"):
            Principal.from_claims({"sub": "u1", "role": "customer"})


class Scopes(unittest.TestCase):
    """A scope claim narrows a role; it never widens to the role's defaults."""

    def test_empty_scope_grants_nothing(self):
        for claim in ({"scope": ""}, {"scp": []}, {"scope": "bogus"}, {"scope": "admin"}):
            with self.subTest(claim=claim):
                p = Principal.from_claims({**CLAIMS, **claim})
                self.assertEqual(p.scopes, (NO_SCOPES,))
                self.assertEqual(effective_scopes(p.role, p.scopes), frozenset())

    def test_no_claim_and_identity_only_scopes_use_the_role_defaults(self):
        for claim in ({}, {"scope": "openid profile email"}, {"scp": ["openid"]}):
            with self.subTest(claim=claim):
                p = Principal.from_claims({**CLAIMS, **claim})
                self.assertEqual(p.scopes, ())
                self.assertTrue(allows(effective_scopes(p.role, p.scopes), "payments:read"))

    def test_finbot_scopes_are_kept_and_others_dropped(self):
        p = Principal.from_claims({**CLAIMS, "scope": "openid accounts:read"})
        self.assertEqual(p.scopes, ("accounts:read",))
        self.assertEqual(Principal.from_claims({**CLAIMS, "scp": ["payments:read"]}).scopes, ("payments:read",))

    def test_a_scope_without_a_colon_does_not_crash_a_turn(self):
        self.assertFalse(allows({"read:*"}, "openid"))
        self.assertEqual(effective_scopes("customer", ["openid", "profile"]), frozenset())


class Revocation(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.c = container(self.clock)
        self.addCleanup(self.c.close)
        self.app = App(self.c.service)
        self.admin = self.c.verifier.issue({"sub": "ops", "tenant_id": "internal", "role": "admin"})

    def _jti(self, token):
        import base64
        import json
        return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))["jti"]

    def test_revoking_a_token_without_an_expiry_takes_effect(self):
        # It used to be stored with expiry 0, pruned in the same write, and answered 200.
        stolen = self.c.verifier.issue(CLAIMS)
        r = call(self.app, "POST", "/v1/admin/revocations", {"jti": self._jti(stolen)}, self.admin)
        self.assertEqual(r["status"], 200)
        self.assertGreater(r["body"]["revoked"]["until"], self.clock())
        self.clock.t += 3                                  # past the revocation cache
        self.assertEqual(call(self.app, "POST", "/v1/sessions", {}, stolen)["status"], 401)

    def test_a_tenant_admin_revokes_a_token_id_in_their_own_tenant_only(self):
        # Token ids were one list for all tenants: an admin of one could cancel another's token.
        victim = self.c.verifier.issue({**CLAIMS, "tenant_id": "m_100"})
        other_admin = self.c.verifier.issue({"sub": "boss", "tenant_id": "m_200", "role": "admin"})
        r = call(self.app, "POST", "/v1/admin/revocations", {"jti": self._jti(victim)}, other_admin)
        self.assertEqual((r["status"], r["body"]["revoked"]["tenant_id"]), (200, "m_200"))
        self.clock.t += 3
        self.assertEqual(call(self.app, "POST", "/v1/sessions", {}, victim)["status"], 201)
        own_admin = self.c.verifier.issue({"sub": "boss", "tenant_id": "m_100", "role": "admin"})
        call(self.app, "POST", "/v1/admin/revocations", {"jti": self._jti(victim)}, own_admin)
        self.clock.t += 3
        self.assertEqual(call(self.app, "POST", "/v1/sessions", {}, victim)["status"], 401)

    def test_a_past_or_absurd_expiry_does_not_drop_the_revocation(self):
        r = Revocations(SessionStore(clock=self.clock), self.clock)
        self.addCleanup(r.store.close)
        for exp in (0, self.clock() - 1, float("nan"), float("inf"), self.clock() + 10 ** 9):
            with self.subTest(exp=exp):
                self.assertAlmostEqual(r.revoke_token(f"j-{exp}", exp), self.clock() + r.max_ttl_s + LEEWAY_S)
                with self.assertRaises(AuthError):
                    r.check({"jti": f"j-{exp}", "sub": "u", "tenant_id": "t"})

    def test_a_revocation_outlasts_a_token_issued_at_the_edge_of_the_leeway(self):
        # Issued 30 s ahead of our clock (accepted), living the longest allowed, accepted for
        # 30 s past its end: the revocation was dropped one minute before the token stopped working.
        for how in ("token", "user"):
            with self.subTest(revoked=how):
                r = Revocations(SessionStore(clock=self.clock), self.clock)
                self.addCleanup(r.store.close)
                t = self.clock()
                claims = {"jti": "edge-0001", "sub": "u9", "tenant_id": "m_100", "iat": t + LEEWAY_S,
                          "exp": t + LEEWAY_S + MAX_TOKEN_TTL_S}
                check_lifetime(claims, t)                                  # a token we accept
                if how == "token":
                    r.revoke_token("edge-0001", claims["exp"], "m_100")
                else:
                    r.revoke_subject("u9", "m_100")
                self.clock.t = claims["exp"] + LEEWAY_S                    # the last second it is accepted
                check_lifetime(claims, self.clock())
                r.revoke_token("another", 0)                               # any write prunes the list
                with self.assertRaises(AuthError):
                    r.check(claims, fresh=True)
                self.clock.t += 1
                with self.assertRaises(AuthError):
                    check_lifetime(claims, self.clock())                   # now the token itself is refused
                self.clock.t = t

    def test_expires_at_must_be_a_finite_number(self):
        for bad in ("soon", True, -1):
            with self.subTest(bad=bad):
                r = call(self.app, "POST", "/v1/admin/revocations", {"jti": "abcdefgh", "expires_at": bad}, self.admin)
                self.assertEqual(r["status"], 400)
        raw = b'{"jti": "abcdefgh", "expires_at": NaN}'    # json.loads accepts NaN
        self.assertEqual(call(self.app, "POST", "/v1/admin/revocations", token=self.admin, raw=raw)["status"], 400)

    def test_a_subject_is_revoked_in_one_tenant_only(self):
        alice_100 = self.c.verifier.issue({**CLAIMS, "sub": "alice"})
        alice_200 = self.c.verifier.issue({**CLAIMS, "sub": "alice", "tenant_id": "m_200"})
        self.c.service.revoke(self.admin, subject="alice", tenant_id="m_100")
        self.clock.t += 3
        with self.assertRaises(AuthError):
            self.c.service.start(alice_100)
        self.c.service.start(alice_200)                    # another person with the same name

    def test_subject_revocation_never_guesses_the_tenant(self):
        with self.assertRaisesRegex(BadRequest, "tenant_id"):
            self.c.service.revoke(self.admin, subject="alice")

    def test_a_tenants_admin_cannot_revoke_or_control_outside_it(self):
        tenant_admin = self.c.verifier.issue({"sub": "boss", "tenant_id": "m_100", "role": "admin"})
        with self.assertRaises(Forbidden):
            self.c.service.revoke(tenant_admin, subject="alice", tenant_id="m_200")
        self.c.service.revoke(tenant_admin, subject="alice", tenant_id="m_100")     # their own users
        with self.assertRaises(Forbidden):
            self.c.service.models_status(tenant_admin)     # models are shared by every tenant
        self.c.service.models_status(self.admin)

    def test_revocations_are_rate_limited(self):
        c = container(self.clock, rate_user_per_min=2)
        self.addCleanup(c.close)
        admin = c.verifier.issue({"sub": "ops", "tenant_id": "internal", "role": "admin"})
        from finbot.ratelimit import RateLimited
        with self.assertRaises(RateLimited):
            for i in range(6):
                c.service.revoke(admin, jti=f"token-{i:04d}")

    def test_old_revocations_of_a_subject_are_dropped_after_the_longest_token_lifetime(self):
        r = Revocations(SessionStore(clock=self.clock), self.clock)
        self.addCleanup(r.store.close)
        r.revoke_subject("alice", "m_100")
        self.clock.t += r.max_ttl_s + 1
        r.revoke_subject("carol", "m_100")                 # a token may still be inside the clock leeway
        self.assertIn("m_100/alice", r.store.read_control(r.KEY)["subjects"])
        self.clock.t += 60
        r.revoke_subject("bob", "m_100")
        self.assertEqual(sorted(r.store.read_control(r.KEY)["subjects"]), ["m_100/bob", "m_100/carol"])

    def token(self, **claims):
        """Signed by the right key, with exactly these time claims."""
        v = self.c.verifier
        now = int(self.clock())
        body = {"aud": v.audience, "iat": now, "exp": now + 900, "jti": "tok-life-0001", **CLAIMS, **claims}
        return hs256_sign(v.keys[v.kid], v.kid, {k: x for k, x in body.items() if x is not None})

    def test_a_token_must_say_when_it_was_issued_and_when_it_ends(self):
        now = int(self.clock())
        self.c.service.start(self.token())
        for bad in ({"exp": None}, {"iat": None}, {"exp": "soon"}, {"iat": "today"}, {"exp": True},
                    {"exp": float("inf")}, {"exp": float("nan")}, {"nbf": "later"},
                    {"iat": now + 3600, "exp": now + 4000},            # issued in the future
                    {"exp": now + MAX_TOKEN_TTL_S + 1},                 # lives longer than a revocation is kept
                    {"iat": now - 10 * 365 * 86400, "exp": now + 900}):
            with self.subTest(bad=bad), self.assertRaises(AuthError):
                self.c.service.start(self.token(**bad))
        # the documented leeway, on both sides
        self.c.service.start(self.token(iat=now + 30, exp=now + 900))
        self.c.service.start(self.token(iat=now - 900, exp=now - 30))
        with self.assertRaises(AuthError):
            self.c.service.start(self.token(iat=now + 31, exp=now + 900))
        with self.assertRaises(AuthError):
            self.c.service.start(self.token(iat=now - 900, exp=now - 31))

    def test_a_revocation_is_kept_for_as_long_as_any_token_it_covers_can_pass(self):
        now = int(self.clock())
        longest = self.token(sub="alice", jti="tok-long-0001", exp=now + MAX_TOKEN_TTL_S)
        self.c.service.revoke(self.admin, jti="tok-long-0001", expires_at=now + MAX_TOKEN_TTL_S)
        self.c.service.revoke(self.admin, subject="alice", tenant_id="m_100")
        for step in (3, MAX_TOKEN_TTL_S - 10, 30):         # up to the last second the token could pass
            self.clock.t += step
            admin = self.c.verifier.issue({"sub": "ops", "tenant_id": "internal", "role": "admin"})
            self.c.service.revoke(admin, jti=f"other-{step:08d}")        # each write prunes the list
            self.clock.t += 3
            with self.assertRaises(AuthError):
                self.c.service.start(longest)

    def test_a_token_issued_in_the_future_does_not_escape_a_subject_revocation(self):
        late = self.token(sub="alice", iat=int(self.clock()) + 20)       # inside the leeway
        self.c.service.revoke(self.admin, subject="alice", tenant_id="m_100")
        self.clock.t += 3
        with self.assertRaises(AuthError):
            self.c.service.start(late)


class ConcurrentRevocation(unittest.TestCase):
    """Two pods revoking at once: both must land (it was a read, an edit and a blind write)."""

    def _race(self, store, clock):
        pods = [Revocations(store, clock) for _ in range(8)]
        threads = [threading.Thread(target=p.revoke_token, args=(f"jti-{i}", clock() + 600))
                   for i, p in enumerate(pods)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return set(store.read_control(Revocations.KEY)["jti"])

    def test_sqlite(self):
        clock = Clock()
        store = SessionStore(clock=clock)
        self.addCleanup(store.close)
        self.assertEqual(self._race(store, clock), {f"jti-{i}" for i in range(8)})

    def test_dynamodb_retries_on_a_lost_race(self):
        clock = Clock()

        class Racy(InMemoryDynamo):
            """Lets another writer in between this writer's read and its conditional put."""
            def __init__(self):
                super().__init__()
                self.interleave = []

            def get(self, pk, sk):
                item = super().get(pk, sk)
                while self.interleave:
                    self.interleave.pop()()
                return item

        table = Racy()
        store = DynamoSessionStore(table, clock=clock)
        other = Revocations(store, clock)
        mine = Revocations(store, clock)
        mine.revoke_token("first", clock() + 600)
        table.interleave.append(lambda: other.revoke_token("theirs", clock() + 600))
        mine.revoke_token("mine", clock() + 600)
        self.assertEqual(set(store.read_control(Revocations.KEY)["jti"]), {"first", "theirs", "mine"})


class MalformedTokens(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.c = container(self.clock)
        self.addCleanup(self.c.close)
        self.app = App(self.c.service)

    def test_a_bad_signature_encoding_is_401_not_500(self):
        head, payload, _ = self.c.verifier.issue(CLAIMS).split(".")
        for sig in ("a", "é", "!!!!", ""):
            with self.subTest(sig=sig):
                r = call(self.app, "POST", "/v1/sessions", {}, f"{head}.{payload}.{sig}")
                self.assertEqual(r["status"], 401)

    def test_odd_but_signed_claims_are_401_not_500(self):
        for bad in ({"groups": None}, {"scope": 5}, {"tenant_id": ""}, {"groups": [{"a": 1}]}):
            with self.subTest(bad=bad):
                token = self.c.verifier.issue({**CLAIMS, **bad})
                self.assertEqual(call(self.app, "POST", "/v1/sessions", {}, token)["status"], 401)

    def test_identity_scopes_from_a_real_provider_do_not_break_the_bot(self):
        token = self.c.verifier.issue({**CLAIMS, "scope": "openid profile"})
        sid = call(self.app, "POST", "/v1/sessions", {}, token)["body"]["session_id"]
        r = call(self.app, "POST", f"/v1/sessions/{sid}/messages", {"msg_id": "msg-0001", "text": "hello"}, token)
        self.assertEqual(r["status"], 200)

    def test_alg_none_is_still_refused(self):
        import json
        head = b64url_encode(json.dumps({"alg": "none", "kid": "k1"}).encode())
        payload = self.c.verifier.issue(CLAIMS).split(".")[1]
        self.assertEqual(call(self.app, "POST", "/v1/sessions", {}, f"{head}.{payload}.")["status"], 401)


class TicketDeskIsolation(unittest.TestCase):
    """The desk was open to any support or admin user of any tenant."""

    def setUp(self):
        self.store = InMemoryTickets()
        self.desk = TicketDesk(self.store, Authorizer("internal"))
        self.t100, _ = open_ticket(self.store, tenant_id="m_100", session_id="m_100.s1", role="support",
                                   kind="approval:get_transaction", txn_id="h1", text="approve", facts={},
                                   requested_by="agent-1")
        self.t200, _ = open_ticket(self.store, tenant_id="m_200", session_id="m_200.s1", role="customer",
                                   kind="approval:get_transaction", txn_id="h2", text="approve", facts={},
                                   requested_by="carol")

    def test_support_sees_and_resolves_only_its_own_tenants_tickets(self):
        support = Principal("agent-2", "m_100", "support")
        self.assertEqual([t.id for t in self.desk.list(support)], [self.t100.id])
        for act in (lambda: self.desk.get(support, self.t200.id), lambda: self.desk.claim(support, self.t200.id),
                    lambda: self.desk.resolve(support, self.t200.id, DONE, "ok")):
            with self.assertRaises(Forbidden):
                act()
        self.assertEqual(self.store.get(self.t200.id).status, "open")
        self.assertEqual(self.desk.resolve(support, self.t100.id, DONE, "checked the request").status, DONE)

    def test_nobody_approves_the_call_their_own_session_is_waiting_on(self):
        me = Principal("agent-1", "m_100", "support")
        for act in (lambda: self.desk.claim(me, self.t100.id), lambda: self.desk.resolve(me, self.t100.id, DONE, "ok")):
            with self.assertRaisesRegex(Forbidden, "opened it"):
                act()
        self.assertEqual(self.store.get(self.t100.id).status, "open")

    def test_operator_staff_work_every_tenant(self):
        staff = Principal("staff-9", "internal", "support")
        self.assertEqual({t.id for t in self.desk.list(staff)}, {self.t100.id, self.t200.id})
        self.assertEqual(self.desk.resolve(staff, self.t200.id, DONE, "verified with the customer").status, DONE)

    def test_without_an_operator_tenant_nobody_crosses_tenants(self):
        desk = TicketDesk(self.store)                      # FINBOT_PLATFORM_TENANT unset
        with self.assertRaises(Forbidden):
            desk.resolve(Principal("staff-9", "internal", "admin"), self.t200.id, DONE, "ok")

    def test_a_missing_ticket_and_a_foreign_one_look_the_same(self):
        support = Principal("agent-2", "m_100", "support")
        errors = []
        for tid in (self.t200.id, "TCK-00000000"):
            with self.assertRaises(Forbidden) as e:
                self.desk.get(support, tid)
            errors.append(str(e.exception))
        self.assertEqual(errors[0], errors[1])

    def test_the_gateway_records_who_asked(self):
        clock = Clock()
        c = container(clock, tool_policy_path="")
        self.addCleanup(c.close)
        cs = c.chatbot.new_session("m_100", [], "support")
        cs.session.subject = "agent-1"
        d = c.chatbot.security._approval(cs, "get_transaction", {"txn_id": "txn_ABCDEF12"}, "rule:x", "held")
        self.assertEqual(c.tickets.get(d.ticket).requested_by, "agent-1")


class CardDisguises(unittest.TestCase):
    """A card number typed with other spacing or look-alike characters went through unmasked."""

    PAN = "4111111111111111"

    def test_reformatted_cards_are_masked(self):
        from finbot import dlp
        from finbot.pii import mask_pii
        four = [self.PAN[i:i + 4] for i in range(0, 16, 4)]
        shapes = [" ".join(self.PAN), "-".join(self.PAN), " ".join(self.PAN[i:i + 2] for i in range(0, 16, 2)),
                  "   ".join(four), "00000" + self.PAN,
                  "".join(chr(0x245f + int(d)) if d != "0" else "0" for d in self.PAN)]      # circled digits
        shapes += [sep.join(four) for sep in (",", ":", "+", "x", "\u00a0", "\u2013", "\u2011", "\u202c",
                                              "\u180e", "\u034f", "\ufe0f", "\u2009")]
        for text in shapes:
            with self.subTest(text=text.encode("unicode_escape")):
                masked, reasons = mask_pii(f"my card is {text} ok")
                self.assertIn("[CARD ••••1111]", masked)
                self.assertEqual(reasons, ["pii:card"])
                self.assertTrue(dlp.scan(text)[1].pci)
        self.assertEqual(mask_pii("cvv 1 2 3")[1], ["pii:cvv"])
        self.assertEqual(mask_pii("ssn 123 45 6789")[1], ["pii:ssn"])

    def test_ordinary_numbers_are_left_alone(self):
        from finbot.pii import mask_pii
        for text in ("order 12345 on 2026-12-05 at 12:34:56 for 1,200.50 and 3,400.00", "ids 10 20 30 40 50 60 70 80",
                     "1 2 3 4 5 6 7 8 9 10 11 12 13 14", "ref 123456789012345678901234",
                     "call 1-800-555-0199 or 415 555 0100", "txn TXN-20261205-000123 amount 45.00 USD"):
            self.assertEqual(mask_pii(text), (text, []))

    def test_masking_cost_grows_with_length_not_its_cube(self):
        import time

        from finbot.pii import mask_pii
        start = time.perf_counter()
        for unit in ("111 ", "1 ", "11 "):
            mask_pii(unit * (16000 // len(unit)))      # 16 KB of short digit groups: was about a minute
        self.assertLess(time.perf_counter() - start, 2.0)


class QueueBodies(unittest.TestCase):
    def test_ids_are_not_rewritten_and_text_is_masked(self):
        from finbot.queue import InMemoryQueue
        q = InMemoryQueue()
        q.send({"session_id": "m_100.4111111111111111", "msg_id": "4111111111111111", "tenant_id": "m_100",
                "text": "card 4111 1111 1111 1111"})
        body = q.items[0].body
        self.assertEqual((body["msg_id"], body["session_id"]), ("4111111111111111", "m_100.4111111111111111"))
        self.assertEqual(body["text"], "card [CARD ••••1111]")

    def test_one_tenant_cannot_use_up_anothers_message_ids(self):
        from finbot.queue import dedup_id
        a = {"tenant_id": "m_100", "session_id": "m_100.s1", "msg_id": "msg-0001"}
        self.assertNotEqual(dedup_id(a), dedup_id({**a, "tenant_id": "m_200", "session_id": "m_200.s1"}))
        self.assertEqual(dedup_id(a), dedup_id(dict(a)))        # a resend is still a duplicate
        self.assertLessEqual(len(dedup_id(a)), 128)             # the SQS limit

    def test_the_api_sends_the_callers_access_with_the_message(self):
        from finbot.dispatch import QueueDispatcher
        from finbot.queue import InMemoryQueue

        class NoReply:
            def reply(self, session_id, msg_id):
                return None
        q = InMemoryQueue()
        who = {"subject": "u1", "role": "customer", "groups": [], "scopes": None}
        QueueDispatcher(q, NoReply(), wait_s=0).run("m_100", "m_100.s1", "msg-00001", "hi", principal=who)
        self.assertEqual(q.items[0].body["principal"], who)


class Approvals(unittest.TestCase):
    def test_an_unrelated_resolved_ticket_does_not_approve_a_call(self):
        from finbot.security_gateway import _h
        from finbot.tickets import Ticket, ticket_id
        c = container(Clock(), tool_policy_path="")
        self.addCleanup(c.close)
        cs = c.chatbot.new_session("m_100", [], "customer")
        args = {"txn_id": "txn_ABCDEF12"}
        tid = ticket_id("m_100", cs.session.session_id, "approval:get_transaction", _h(args))
        self.assertEqual(len(tid), len("TCK-") + 16)            # was 8 hex digits: searchable in hours
        # The worst case: a resolved ticket of another kind already sits under this id.
        c.tickets.put(Ticket(tid, "m_100", cs.session.session_id, "customer", "refund_request", None, "refund", {},
                             status=DONE))
        d = c.chatbot.security._approval(cs, "get_transaction", args, "rule:x", "held")
        self.assertEqual((d.effect, d.reasons), ("deny", ["approval_ticket_mismatch"]))

    def test_integer_arguments_are_bounded(self):
        from finbot.security_gateway import _check_args
        schema = {"properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["limit"]}
        self.assertEqual(_check_args(schema, {"limit": 20}), [])
        for bad in (0, 51, 10 ** 30, -1):
            self.assertEqual(_check_args(schema, {"limit": bad}), ["out_of_range:limit"])
        self.assertEqual(_check_args({"properties": {"n": {"type": "integer"}}}, {"n": 10 ** 30}), ["out_of_range:n"])

    def test_two_reviewers_cannot_both_claim_one_ticket(self):
        from finbot.tickets import DynamoTickets
        for store in (InMemoryTickets(), DynamoTickets(InMemoryDynamo())):
            t, _ = open_ticket(store, tenant_id="m_100", session_id="m_100.s1", role="customer", kind="refund_request",
                               txn_id="txn_1", text="refund", facts={}, requested_by="carol")
            desk = TicketDesk(store, Authorizer())
            stale = store.get(t.id)                              # what the second reviewer's screen shows
            desk.claim(Principal("agent-1", "m_100", "support"), t.id)
            self.assertFalse(store.swap(stale, stale))           # their write, based on the old copy, is refused
            self.assertEqual(store.get(t.id).assignee, "agent-1")


class StoredValues(unittest.TestCase):
    def test_production_refuses_to_read_unencrypted_values(self):
        from unittest import mock

        from finbot.config import Settings
        from tests.test_keys import BASE_PROD
        env = {k: v for k, v in BASE_PROD.items() if k != "FINBOT_ENCRYPTION_REQUIRED"}
        with mock.patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ValueError, "ENCRYPTION_REQUIRED"):
            Settings()


class Ingestion(unittest.TestCase):
    def test_a_redirect_may_not_leave_the_allowed_hosts(self):
        import urllib.request

        from finbot.ingestion.sources import _SafeRedirects
        req = urllib.request.Request("https://docs.example.com/a")
        with self.assertRaisesRegex(ValueError, "another host"):
            _SafeRedirects().redirect_request(req, None, 302, "Found", {}, "https://internal.example.net/admin")
        with self.assertRaisesRegex(ValueError, "another host"):
            _SafeRedirects({"docs.example.com"}).redirect_request(req, None, 302, "Found", {},
                                                                  "https://169.254.169.254/latest/")

    def test_a_crafted_page_cannot_stall_parsing(self):
        import time

        from finbot.ingestion.sources import _main_content
        from finbot.knowledge import HEADING, TAG
        self.assertEqual(_main_content("<nav>n</nav><main id='m'>Hello <script>x()</script>world<footer>f</footer>!"
                                       "</main>tail"), "Hello world!")
        start = time.perf_counter()
        for junk in ("<h1>", "<main>", "<nav>", "<", "<title>"):
            page = junk * (200_000 // len(junk))                 # 100 KB of "<h1>" took 9 seconds
            list(HEADING.finditer(page))
            TAG.sub(" ", page)
            _main_content(page)
        self.assertLess(time.perf_counter() - start, 3.0)


class DemoServer(unittest.TestCase):
    def _get(self, app, **env):
        seen = []
        b"".join(app({"PATH_INFO": "/", "REQUEST_METHOD": "GET", **env}, lambda status, headers: seen.append(status)))
        return seen[0]

    def test_a_remote_caller_cannot_pass_as_localhost(self):
        from finbot.demo import DemoApp
        app = DemoApp(8765, public_host="finbot-demo.example.app")
        local = {"HTTP_HOST": "127.0.0.1:8765"}
        self.assertEqual(self._get(app, **local, REMOTE_ADDR="127.0.0.1"), "200 OK")
        self.assertEqual(self._get(app, **local, REMOTE_ADDR="203.0.113.9"), "403 Forbidden")
        self.assertEqual(self._get(app, **local, REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_FOR="203.0.113.9"),
                         "403 Forbidden")                        # passed on by a proxy on this machine

    def test_the_per_caller_cap_ignores_a_header_the_caller_wrote(self):
        from finbot.demo import DemoApp
        direct = {"REMOTE_ADDR": "203.0.113.9", "HTTP_X_FORWARDED_FOR": "198.51.100.1"}
        self.assertEqual(DemoApp(8765)._client(direct), "203.0.113.9")
        fronted = DemoApp(8765, public_host="finbot-demo.example.app")
        self.assertEqual(fronted._client({"REMOTE_ADDR": "10.0.0.2", "HTTP_X_FORWARDED_FOR": "6.6.6.6, 203.0.113.9"}),
                         "203.0.113.9")


class LongConversations(unittest.TestCase):
    def test_a_thread_that_outgrows_the_window_rolls_over_instead_of_refusing_forever(self):
        """The thread fitted when a turn began, and the turn's own tool results pushed it over.
        The old thread was then put back, so every later turn failed the same way."""
        import json
        with open(os.path.join(os.path.dirname(__file__), "..", "data", "transactions.jsonl")) as f:
            txn = next(r["txn_id"] for r in map(json.loads, f)
                       if r["tenant_id"] == "m_100" and r["status"] == "declined")
        from finbot.context import estimate_tokens
        from finbot.orchestrator import SYSTEM_PROMPT
        c = container(Clock(), max_turns_per_thread=1000, max_history_chars=10 ** 9)
        self.addCleanup(c.close)
        cs = c.chatbot.new_session("m_100", [], "customer")
        self.assertIsNone(c.chatbot.ask(cs, f"why did {txn} fail?").blocked_by)
        # Fill the thread to just under the limit: the next question fits, its tool result does not.
        room = c.chatbot._context_budget().input_limit - estimate_tokens(
            SYSTEM_PROMPT, cs.history, c.toolbox.schemas())
        cs.history += [{"role": "user", "content": "x" * (room - 2500)}, {"role": "assistant", "content": "ok"}]
        blocked = [c.chatbot.ask(cs, f"why did {txn} fail?").blocked_by for _ in range(3)]
        self.assertEqual(blocked, [None, None, None])
        self.assertTrue(cs.memory.recap)                         # it rolled over, and kept the requests
        self.assertEqual(cs.memory.focus, txn)


class RoleAndContextBoundaries(unittest.TestCase):
    def test_platform_data_is_for_staff_and_a_token_cannot_ask_for_it(self):
        self.assertTrue(allows(effective_scopes("support", None), "ops:read"))
        for role in ("customer", "merchant"):
            self.assertFalse(allows(effective_scopes(role, None), "ops:read"))
            self.assertFalse(allows(effective_scopes(role, ["ops:read"]), "ops:read"))
            self.assertFalse(allows(effective_scopes(role, ["read:*"]), "ops:read"))
            self.assertTrue(allows(effective_scopes(role, None), "payments:read"))
        self.assertEqual(effective_scopes("auditor", None), frozenset())      # an unlisted role gets nothing

    def test_the_model_is_shown_only_the_tools_the_caller_may_use(self):
        from finbot.agent_identity import scope_for_tool
        from finbot.tools import Session
        c = container(Clock())
        self.addCleanup(c.close)
        names = lambda role, scopes=None: {s["name"] for s in c.toolbox.schemas(   # noqa: E731
            Session("m_100.s1", "m_100", [], role, "u1", scopes))}
        everything = {s["name"] for s in c.toolbox.schemas()}
        self.assertEqual(names("support"), everything)
        staff_only = {n for n in everything if scope_for_tool(n) == "ops:read"}
        self.assertEqual(names("customer"), everything - staff_only)
        self.assertEqual(names("customer", ["kb:read"]), {"search_knowledge_base"})
        self.assertEqual(names("admin"), set())
        run = c.toolbox.handler(Session("m_100.s1", "m_100", [], "customer", "u1", None))
        for tool in staff_only:                                               # and the call itself is refused
            self.assertEqual(run(tool, {})["source"], "authz")

    def test_state_stored_under_another_sessions_key_is_refused(self):
        from finbot.tenancy import TenantViolation, tenant_scope
        c = container(Clock())
        self.addCleanup(c.close)
        with tenant_scope("m_100"):
            theirs = c.worker.start_session("m_100", [], "support", "agent-1", None)
            _, state = c.store.load(theirs)
            c.store.create("m_100.copied", "m_100", state)       # a support session's state under a new key
            with self.assertRaises(TenantViolation):
                c.worker.handle("m_100.copied", "msg-00001", "hello")
            self.assertIn("answer", c.worker.handle(theirs, "msg-00002", "hello"))


class HmacVerifierStillWorks(unittest.TestCase):
    def test_normal_tokens_verify(self):
        v = HmacJwtVerifier(SECRET, clock=Clock())
        p = v.verify(v.issue({**CLAIMS, "groups": ["a"], "scope": "accounts:read"}))
        self.assertEqual((p.subject, p.tenant_id, p.groups, p.scopes), ("u1", "m_100", ("a",), ("accounts:read",)))


if __name__ == "__main__":
    unittest.main()
