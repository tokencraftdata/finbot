"""Agent identity: what the bot may do on a user's behalf, checked at every tool call.

The model never holds a credential. For each turn, code mints a short-lived delegation
grant (an OAuth token-exchange style token, RFC 8693):

    sub        the user the turn is for
    act.sub    the agent acting for them ("finbot-agent"), so logs show both
    tenant_id  from the user's verified token
    sid        the session; a grant from one session is refused in another
    scope      the user's scopes, cut to what the agent is allowed (never wider than either)
    exp        a few minutes: a leaked grant is soon useless

Every tool call then needs (1) the scope the tool declares in TOOL_SCOPES or its domain
plug-in, and (2) a grant that verifies for this tenant, session and scope. A tool with no
declared scope does not run (deny by default). A user token with scope "accounts:read"
lets the bot read accounts and nothing else, however the model is prompted.

Remote tool services (MCP servers, internal APIs) verify the same grant with
`GrantIssuer.verify`, so the check holds at the data owner too, not only in the bot.
Production signs with an asymmetric KMS key (finbot/keys.py, KmsGrantSigner: ES256 through
kms:Sign), so tool services verify with the public key and hold nothing that can mint a grant.
HS256 with an in-memory key (HmacSigner) is for development, tests and a single process.
"""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from .keys import HmacSigner, Signer
from .security import b64url_decode as _b64d
from .security import b64url_encode as _b64e

AGENT = "finbot-agent"
AUDIENCE = "finbot-tools"
ALL_READ = "read:*"

# Scope each non-domain tool needs. Domain plug-in tools need "<domain>:read".
TOOL_SCOPES: dict[str, str] = {
    "search_knowledge_base": "kb:read",
    "get_transaction": "payments:read",
    "search_transaction_logs": "payments:read",
    "get_routing_trace": "payments:read",
    "get_processor_health": "ops:read",        # platform-wide operations data: staff only
}

# Scopes "read:*" does not cover. They open data about the platform, not about the user's own
# records, so a role gets one only by having it listed, and a token cannot ask its way in.
STAFF_ONLY = frozenset({"ops:read"})

# A role's scopes when the token carries none. The agent may only ever read. This table is the
# role boundary: a role not listed here gets no tool at all.
ROLE_SCOPES: dict[str, frozenset[str]] = {
    "support": frozenset({ALL_READ, "ops:read"}),
    "customer": frozenset({ALL_READ}),
    "merchant": frozenset({ALL_READ}),
}
AGENT_CEILING = frozenset({ALL_READ, *STAFF_ONLY})   # nothing the agent does may write, whoever asks


class GrantDenied(Exception):
    pass


def scope_for_tool(tool: str) -> str | None:
    from .domains import by_tool
    if tool in TOOL_SCOPES:
        return TOOL_SCOPES[tool]
    d = by_tool(tool)
    return f"{d.name}:read" if d is not None else None


def allows(scopes: Iterable[str], needed: str) -> bool:
    """`needed` is "<resource>:<action>"; "read:*" grants every read except the STAFF_ONLY ones,
    which must be held by name."""
    have = set(scopes)
    _, sep, action = needed.partition(":")
    if not sep:                      # not "<resource>:<action>": it names nothing we grant
        return False
    return needed in have or (f"{action}:*" in have and needed not in STAFF_ONLY)


def effective_scopes(role: str, token_scopes: Iterable[str] | None) -> frozenset[str]:
    """The token's scopes (or the role's defaults), cut to what the role allows."""
    role_max = ROLE_SCOPES.get(role, frozenset())
    asked = frozenset(token_scopes) if token_scopes else role_max
    return frozenset(s for s in asked if allows(role_max, s))


def delegate(user_scopes: Iterable[str]) -> frozenset[str]:
    """Scopes the agent gets: the user's, never above the agent's ceiling."""
    return frozenset(s for s in user_scopes if s in AGENT_CEILING or allows(AGENT_CEILING, s))


@dataclass(frozen=True)
class Grant:
    grant_id: str
    subject: str
    actor: str
    tenant_id: str
    session_id: str
    scopes: frozenset[str]
    expires_at: float


class GrantIssuer:
    """Mints and verifies grants. `signer` is a finbot.keys Signer: KmsGrantSigner in production,
    HmacSigner in development. `previous` are verifiers for keys being retired (a grant lives
    minutes, so they are needed only briefly after a key change)."""

    def __init__(self, key: bytes | None = None, ttl_s: int = 300, clock: Callable[[], float] = time.time,
                 kid: str = "g1", signer: Signer | None = None, previous: Sequence[Signer] = ()):
        # No key and no signer: a random per-process key. Grants are then checked in-process only,
        # which is all a single worker needs; remote tool services need the KMS public key.
        self.signer: Signer = signer or HmacSigner(key if key else os.urandom(32), kid)
        self._verifiers = {v.kid: v for v in (*previous, self.signer)}
        self.ttl_s, self.clock = ttl_s, clock

    def _encode(self, claims: dict) -> str:
        head = _b64e(json.dumps({"alg": self.signer.alg, "typ": "JWT", "kid": self.signer.kid}).encode())
        payload = _b64e(json.dumps(claims, separators=(",", ":")).encode())
        return f"{head}.{payload}.{_b64e(self.signer.sign(f'{head}.{payload}'.encode()))}"

    def _decode(self, token: str) -> dict:
        try:
            head, payload, sig = token.split(".")
            header, claims = json.loads(_b64d(head)), json.loads(_b64d(payload))
            signature = _b64d(sig)
        except Exception:  # noqa: BLE001
            raise GrantDenied("malformed grant") from None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise GrantDenied("malformed grant")
        verifier = self._verifiers.get(str(header.get("kid", "")))
        # The algorithm is the verifier's, never the header's: no alg=none, no HS/ES confusion.
        if verifier is None or header.get("alg") != verifier.alg:
            raise GrantDenied("unknown grant key or algorithm")
        if not verifier.verify(f"{head}.{payload}".encode(), signature):
            raise GrantDenied("bad grant signature")
        return claims

    def mint(self, subject: str, tenant_id: str, session_id: str, scopes: Iterable[str], *,
             actor: str = AGENT, audience: str = AUDIENCE, exact: bool = False, via: Sequence[str] = (),
             expires_at: float | None = None) -> str:
        """`actor` is the agent the grant is for and `audience` the tool set it opens; the
        defaults are the support bot's. `exact`: the caller (finbot/agentkit.py) has already cut
        the scopes to its own agent's ceiling, so the support bot's ceiling is not applied.
        `via`: the agents this request passed through first, outermost last (RFC 8693 `act`)."""
        now = self.clock()
        expiry = now + self.ttl_s
        if expires_at is not None:
            if not math.isfinite(expires_at) or expires_at <= now:
                raise GrantDenied("caller token expired")
            expiry = min(expiry, expires_at)
        act: dict = {"sub": actor}
        inner = act
        for earlier in via:
            inner["act"] = {"sub": earlier}
            inner = inner["act"]
        granted = frozenset(scopes) if exact else delegate(scopes)
        claims = {"sub": subject or "anonymous", "act": act, "tenant_id": tenant_id, "sid": session_id,
                  "scope": " ".join(sorted(granted)), "aud": audience, "iat": now,
                  "exp": expiry, "jti": uuid.uuid4().hex}
        return self._encode(claims)

    def verify(self, token: str, *, tool: str, tenant_id: str, session_id: str, needed: str | None = None,
               actor: str = AGENT, audience: str = AUDIENCE, exact: bool = False) -> Grant:
        """The grant, if it lets this tool run for this tenant, session and agent; else GrantDenied.
        `needed` is the tool's scope when the caller knows it (an agent built on the kit declares
        it on the tool); otherwise it is looked up for the support bot's tools. `exact`: the
        scope must be held by name, with no "read:*" wildcard."""
        c = self._decode(token)
        expiry = c.get("exp")
        if (not isinstance(expiry, (int, float)) or isinstance(expiry, bool) or not math.isfinite(expiry)
                or c.get("aud") != audience or expiry <= self.clock()):
            raise GrantDenied("grant expired or not for these tools")
        if c.get("tenant_id") != tenant_id or c.get("sid") != session_id:
            raise GrantDenied("grant is for another tenant or session")
        act = c.get("act")
        if not isinstance(act, dict) or act.get("sub") != actor:
            raise GrantDenied("grant is for another agent")
        needed = needed or scope_for_tool(tool)
        scopes = frozenset(str(c.get("scope", "")).split())
        if needed is None or not (needed in scopes if exact else allows(scopes, needed)):
            raise GrantDenied(f"grant lacks scope {needed or 'for an undeclared tool'}")
        return Grant(c["jti"], c["sub"], act["sub"], c["tenant_id"], c["sid"], scopes, float(c["exp"]))
