"""Security: who is calling, and what they may touch.

    Principal       identity from a VERIFIED token: subject, tenant, groups, role, scopes.
                    The request body never supplies tenant, role or scopes.
    TokenVerifier   strategy: HmacJwtVerifier (HS256 shared secret; dev/tests) or
                    JwksJwtVerifier (adapter for an OIDC provider such as Cognito,
                    Okta or Entra ID; needs PyJWT). Both check signature, exp, iss, aud,
                    and the revocation list (token id `jti`, or every token of a subject).
    Key rotation    HS256 keys are a key ring addressed by the header's `kid`: new tokens
                    are signed with the current key, tokens signed with a previous key still
                    verify until that key is removed. JWKS rotates at the identity provider.
    Revocations     store-backed deny list shared by every API pod (control record
                    "revocations"), cached for a few seconds.
    Authorizer      deny-by-default policy:
                      chat        role in {support, merchant}; session.tenant == principal.tenant
                      control     role == admin (drain/restore models, change routing)
                      review      role in {support, admin} (read the human review queue)

Every denial raises Forbidden; the service layer turns it into a 403 without
revealing whether the session exists (no tenant enumeration).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

CHAT_ROLES = {"support", "customer", "merchant"}  # "merchant" is a legacy alias of "customer"


class AuthError(Exception):
    """Token missing, malformed, expired or not signed by a trusted issuer (401)."""


class Forbidden(Exception):
    """Authenticated, but not allowed to do this (403)."""


TENANT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SCOPE = re.compile(r"^[a-z_]{1,40}:[a-z_*]{1,40}$")
OIDC_SCOPES = frozenset({"openid", "profile", "email", "address", "phone", "offline_access"})
NO_SCOPES = "none:none"     # a scope claim that grants nothing; matches no tool's scope
MAX_TOKEN_TTL_S = 24 * 3600   # no token outlives this (check_lifetime), so no revocation needs to either
LEEWAY_S = 30                 # clock difference tolerated between the issuer and this service


@dataclass(frozen=True)
class Principal:
    subject: str
    tenant_id: str
    role: str
    groups: tuple[str, ...] = field(default_factory=tuple)
    # OAuth scopes from the token's "scope" claim. Empty: the role's defaults
    # (finbot/agent_identity.py ROLE_SCOPES). A token can narrow a role, never widen it.
    scopes: tuple[str, ...] = field(default_factory=tuple)
    token_id: str = ""      # jti, for revocation
    issued_at: float = 0.0  # iat and exp, so work queued for this caller can be checked again
    expires_at: float = 0.0  # when it runs (queue.py)

    @classmethod
    def from_claims(cls, c: dict) -> Principal:
        """Claims are checked, never coerced: str(None) is "None", and a token with `sub: null`
        would become a real user of that name that every such token shares."""
        for name in ("sub", "tenant_id", "role"):
            if name not in c:
                raise AuthError(f"token missing claim {name}")
            if not isinstance(c[name], str):
                raise AuthError(f"claim {name} must be a string")
        if not TENANT_ID.match(c["tenant_id"]):      # it becomes part of session ids and store keys
            raise AuthError("claim tenant_id is not a valid tenant id")
        if not c["role"] or len(c["sub"]) > 256:
            raise AuthError("claim role or sub is not valid")
        groups = c.get("groups", [])
        if not isinstance(groups, (list, tuple)) or not all(isinstance(g, str) for g in groups):
            raise AuthError("claim groups must be a list of strings")
        jti = c.get("jti", "")
        if not isinstance(jti, str):
            raise AuthError("claim jti must be a string")
        return cls(c["sub"], c["tenant_id"], c["role"], tuple(groups), _scopes(c), jti,
                   _when(c, "iat"), _when(c, "exp"))


def _when(c: dict, name: str) -> float:
    v = c.get(name, 0)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0.0


def _scopes(c: dict) -> tuple[str, ...]:
    """Scopes from `scope` (a space-separated string, RFC 8693) or `scp` (a list, some providers).

    No scope claim: () and the role's defaults apply. A claim that carries only OpenID Connect
    identity scopes ("openid profile") says nothing about finbot, so the defaults apply too. Any
    other claim narrows: its "<resource>:<action>" scopes, or NO_SCOPES when it has none, so an
    empty or unrecognised scope never widens to the role's defaults."""
    if "scope" not in c and "scp" not in c:
        return ()
    raw = c["scope"] if "scope" in c else c["scp"]
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, (list, tuple)) or not all(isinstance(x, str) for x in raw):
        raise AuthError("claim scope must be a string or a list of strings")
    if raw and all(x in OIDC_SCOPES for x in raw):
        return ()
    return tuple(x for x in raw if SCOPE.match(x)) or (NO_SCOPES,)


# ------------------------------------------------------------------ revocation

class Revocations:
    """Deny list kept in the session store's control table, so every pod sees a revocation
    within `cache_s`. Revoke one token by its jti (until it would have expired anyway), or
    every token of a subject issued before now (account compromise, offboarding)."""

    KEY = "revocations"

    def __init__(self, store, clock: Callable[[], float] = time.time, cache_s: float = 2.0,
                 max_ttl_s: float = MAX_TOKEN_TTL_S):
        self.store, self.clock, self.cache_s, self.max_ttl_s = store, clock, cache_s, max_ttl_s
        self._cached: tuple[float, dict] | None = None

    def _load(self, fresh: bool = False) -> dict:
        now = self.clock()
        if fresh or self._cached is None or now - self._cached[0] > self.cache_s:
            self._cached = (now, self.store.read_control(self.KEY) or {"jti": {}, "subjects": {}})
        return self._cached[1]

    def _update(self, change: Callable[[dict], None]) -> None:
        """Apply `change` to the stored list atomically. Two pods revoking at once must both
        land: a read, edit and blind write would let the second overwrite the first."""
        now = self.clock()

        def edit(doc: dict | None) -> dict:
            doc = doc or {"jti": {}, "subjects": {}}
            change(doc)
            # An entry is dropped only once no token it covers can still pass check_lifetime.
            # A token is accepted until exp + leeway inclusive, so an entry is kept that long.
            # A token revoked with its user at t may claim an issue time up to t + leeway
            # (check() counts that as "before"), live max_ttl from there, and be accepted for
            # one more leeway: t + max_ttl + twice the leeway.
            doc["jti"] = {j: exp for j, exp in doc["jti"].items() if exp + LEEWAY_S >= now}
            doc["subjects"] = {k: t for k, t in doc["subjects"].items()
                               if t + self.max_ttl_s + 2 * LEEWAY_S >= now}
            return doc
        self._cached = (now, self.store.update_control(self.KEY, edit))

    def revoke_token(self, jti: str, expires_at: float = 0, tenant_id: str = "") -> float:
        """Deny this token id until it would have expired. An unknown, past or absurd expiry is
        not trusted: the entry is then kept for the longest lifetime a token can have, so a
        revocation is never dropped the moment it is written. Returns when the entry lapses.

        With `tenant_id` the entry denies that tenant's token of this id only: token ids are
        issued per identity provider, so one tenant's admin must not be able to cancel a token
        of another tenant by naming its id."""
        now = self.clock()
        latest = now + self.max_ttl_s + LEEWAY_S       # issued up to the leeway ahead of our clock
        if not math.isfinite(expires_at) or not now < expires_at <= latest:
            expires_at = latest
        key = self._token_key(tenant_id, jti) if tenant_id else jti
        self._update(lambda doc: doc["jti"].__setitem__(key, expires_at))
        return expires_at

    @staticmethod
    def _token_key(tenant_id: str, jti: str) -> str:
        return f"{tenant_id}/{jti}"            # a tenant id cannot contain "/"

    def revoke_subject(self, subject: str, tenant_id: str) -> None:
        """Deny every token this user was issued before now. Users are named per tenant: the same
        `sub` in another tenant is another person and stays valid."""
        now = self.clock()
        self._update(lambda doc: doc["subjects"].__setitem__(self._subject_key(tenant_id, subject), now))

    @staticmethod
    def _subject_key(tenant_id: str, subject: str) -> str:
        return f"{tenant_id}/{subject}"       # a tenant id cannot contain "/"

    def check(self, claims: dict, fresh: bool = False) -> None:
        """Raise AuthError if these claims are revoked. `fresh` reads the list from the store
        instead of this process's copy, which can be `cache_s` old."""
        doc = self._load(fresh)
        sub, tenant = claims.get("sub"), claims.get("tenant_id")
        jti = claims.get("jti")
        # the bare id is how entries were written before they were scoped to a tenant
        if jti and (jti in doc["jti"] or (isinstance(tenant, str)
                                         and self._token_key(tenant, jti) in doc["jti"])):
            raise AuthError("token revoked")
        if not isinstance(sub, str) or not isinstance(tenant, str):
            return                                 # from_claims refuses the token next
        iat = claims.get("iat", 0)
        issued = float(iat) if isinstance(iat, (int, float)) and not isinstance(iat, bool) else 0.0
        # the bare-subject key is how entries were written before they were scoped to a tenant
        for key in (self._subject_key(tenant, sub), sub):
            before = doc["subjects"].get(key)
            # The leeway that lets a token be "issued" slightly ahead of our clock must not let
            # it claim to be newer than the revocation.
            if before is not None and issued <= before + LEEWAY_S:
                raise AuthError("token revoked")


# ------------------------------------------------------------------ token verification

def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


b64url_decode, b64url_encode = _b64d, _b64e


def _time_claim(claims: dict, name: str) -> float:
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise AuthError(f"token needs a numeric {name}")
    return float(value)


def check_lifetime(claims: dict, now: float, leeway: float = LEEWAY_S, max_ttl_s: float = MAX_TOKEN_TTL_S) -> None:
    """A token says when it was issued and when it ends, was not issued in the future, and lives
    no longer than `max_ttl_s`. Revocations are kept for that long, so a token that could outlive
    its revocation is refused here, whoever signed it."""
    exp, iat = _time_claim(claims, "exp"), _time_claim(claims, "iat")
    if now > exp + leeway:
        raise AuthError("token expired")
    if iat > now + leeway:
        raise AuthError("token issued in the future")
    if exp - iat > max_ttl_s:
        raise AuthError("token lifetime too long")
    if "nbf" in claims and now + leeway < _time_claim(claims, "nbf"):
        raise AuthError("token not yet valid")


def _check_registered(claims: dict, issuer: str, audience: str, now: float, leeway: float = LEEWAY_S) -> None:
    check_lifetime(claims, now, leeway)
    if issuer and claims.get("iss") != issuer:
        raise AuthError("untrusted issuer")
    aud = claims.get("aud")
    if audience and audience not in (aud if isinstance(aud, list) else [aud]):
        raise AuthError("wrong audience")


def hs256_sign(key: bytes, kid: str, claims: dict) -> str:
    head = _b64e(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}).encode())
    payload = _b64e(json.dumps(claims, separators=(",", ":")).encode())
    sig = _b64e(hmac.new(key, f"{head}.{payload}".encode(), hashlib.sha256).digest())
    return f"{head}.{payload}.{sig}"


def hs256_decode(token: str, keys: dict[str, bytes], default_kid: str) -> dict:
    """Claims of an HS256 token signed by a key in `keys` (chosen by the header's kid).
    Checks the signature only; the caller checks exp, iss, aud and its own claims."""
    try:
        head, payload, sig = token.split(".")
        header = json.loads(_b64d(head))
        claims = json.loads(_b64d(payload))
        signature = _b64d(sig)
    except Exception:  # noqa: BLE001
        raise AuthError("malformed token") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AuthError("malformed token")
    if header.get("alg") != "HS256":  # blocks alg=none and algorithm confusion
        raise AuthError("unsupported algorithm")
    key = keys.get(str(header.get("kid", default_kid)))
    if key is None:
        raise AuthError("unknown signing key")
    want = hmac.new(key, f"{head}.{payload}".encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(want, signature):
        raise AuthError("bad signature")
    return claims


def parse_key_ring(spec: str) -> dict[str, str]:
    """"kid:secret,kid:secret" -> {kid: secret} (previous signing keys still accepted)."""
    pairs = [p.split(":", 1) for p in spec.split(",") if p.strip()]
    if any(len(p) != 2 for p in pairs):
        raise ValueError("expected kid:secret[,kid:secret...]")
    return {k.strip(): v for k, v in pairs}


class HmacJwtVerifier:
    """HS256 JWTs signed with a shared secret. For dev and tests; production should
    use asymmetric keys from the identity provider (JwksJwtVerifier)."""

    def __init__(self, secret: str, issuer: str = "", audience: str = "finbot",
                 clock: Callable[[], float] = time.time, kid: str = "k1",
                 previous: dict[str, str] | None = None, revocations: Revocations | None = None):
        for s in (secret, *(previous or {}).values()):
            if len(s) < 32:
                raise ValueError("FINBOT_AUTH_SECRET must be at least 32 characters")
        self.kid, self.issuer, self.audience, self.clock = kid, issuer, audience, clock
        self.keys = {**{k: v.encode() for k, v in (previous or {}).items()}, kid: secret.encode()}
        self.revocations = revocations

    def issue(self, claims: dict, ttl_s: int = 900) -> str:
        """Mint a token (tests / local CLI only)."""
        import uuid
        now = int(self.clock())
        body = {"iat": now, "exp": now + ttl_s, "aud": self.audience, "jti": uuid.uuid4().hex,
                **({"iss": self.issuer} if self.issuer else {}), **claims}
        return hs256_sign(self.keys[self.kid], self.kid, body)

    def verify(self, token: str) -> Principal:
        claims = hs256_decode(token, self.keys, self.kid)
        _check_registered(claims, self.issuer, self.audience, self.clock())
        if self.revocations is not None:
            self.revocations.check(claims)
        return Principal.from_claims(claims)


class S3Jwks:
    """The identity provider's public keys from the S3 mirror (infra/cdk: JwksMirror), for pods with
    no route to the internet. Refreshed every `refresh_s`, and at once (at most every 30 s) when a
    token names a key the cached set lacks, which is what an identity provider key rotation looks
    like. Public keys only; nothing here is secret."""

    def __init__(self, url: str, loader: Callable[[], dict] | None = None, clock: Callable[[], float] = time.time,
                 refresh_s: float = 300):
        bucket, _, key = url[len("s3://"):].partition("/")
        if not bucket or not key:
            raise ValueError("FINBOT_AUTH_JWKS_URL must be s3://bucket/key or https://...")
        self._load = loader or self._s3_loader(bucket, key)
        self.clock, self.refresh_s = clock, refresh_s
        self._keys: dict[str, Any] = {}
        self._fetched = self._missed = float("-inf")

    @staticmethod
    def _s3_loader(bucket: str, key: str) -> Callable[[], dict]:
        from .aws import client
        s3 = client("s3")
        return lambda: json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read(65536))

    def _refresh(self) -> None:
        import jwt  # lazy: pip install pyjwt[crypto]
        doc = self._load()
        self._keys = {k.key_id: k.key for k in jwt.PyJWKSet.from_dict(doc).keys if k.key_id}
        self._fetched = self.clock()

    def key_for(self, token: str) -> Any:
        import jwt
        kid = jwt.get_unverified_header(token).get("kid")
        now = self.clock()
        if now - self._fetched > self.refresh_s:
            self._refresh()
        if kid not in self._keys and now - self._missed > 30:
            self._missed = now
            self._refresh()
        if kid not in self._keys:
            raise AuthError("unknown signing key")
        return self._keys[kid]


class JwksJwtVerifier:
    """Adapter for an OIDC identity provider (RS256/ES256 keys from its JWKS). The keys come from
    the provider's https URL, or from the S3 mirror (s3://...) when pods have no internet route."""

    def __init__(self, jwks_url: str, issuer: str, audience: str, revocations: Revocations | None = None,
                 s3_loader: Callable[[], dict] | None = None, clock: Callable[[], float] = time.time):
        import jwt  # lazy: pip install pyjwt[crypto]
        self._jwt = jwt
        if jwks_url.startswith("s3://"):
            self._key_for = S3Jwks(jwks_url, loader=s3_loader).key_for
        else:
            client = jwt.PyJWKClient(jwks_url, cache_keys=True)
            self._key_for = lambda token: client.get_signing_key_from_jwt(token).key
        self.issuer, self.audience, self.revocations, self.clock = issuer, audience, revocations, clock

    def verify(self, token: str) -> Principal:
        try:
            key = self._key_for(token)
            claims = self._jwt.decode(token, key, algorithms=["RS256", "ES256"],
                                      audience=self.audience, issuer=self.issuer, leeway=LEEWAY_S,
                                      options={"require": ["exp", "iat"]})
        except Exception as e:  # noqa: BLE001
            raise AuthError(f"invalid token: {type(e).__name__}") from None
        check_lifetime(claims, self.clock())       # the library does not bound a token's lifetime
        if self.revocations is not None:
            self.revocations.check(claims)
        return Principal.from_claims(claims)


def make_verifier(settings, clock: Callable[[], float] = time.time, revocations: Revocations | None = None):
    if settings.auth_mode == "jwks":
        return JwksJwtVerifier(settings.auth_jwks_url, settings.auth_issuer, settings.auth_audience, revocations)
    if settings.auth_mode == "hmac":
        return HmacJwtVerifier(settings.auth_secret, settings.auth_issuer, settings.auth_audience, clock,
                               kid=settings.auth_kid, previous=parse_key_ring(settings.auth_previous_secrets),
                               revocations=revocations)
    raise ValueError(f"unknown FINBOT_AUTH mode {settings.auth_mode!r}")


# ------------------------------------------------------------------ authorization

class Authorizer:
    """Who may do what. Roles come from the verified token.

    `platform_tenant` (FINBOT_PLATFORM_TENANT) names the tenant the operator's own staff sign in
    under. When it is set, only its admins reach the control plane (model drains and routing are
    shared by every tenant) and only its staff act across tenants; a tenant's own admin or
    support user is kept to that tenant. Unset means a deployment whose only admins are the
    operator's: role alone then decides, but acting on another tenant's users or tickets is
    still refused, because nothing says who would be allowed to."""

    def __init__(self, platform_tenant: str = ""):
        self.platform_tenant = platform_tenant

    def is_operator(self, p: Principal) -> bool:
        return bool(self.platform_tenant) and hmac.compare_digest(p.tenant_id, self.platform_tenant)

    def _same_tenant_or_operator(self, p: Principal, tenant_id: str) -> bool:
        return hmac.compare_digest(p.tenant_id, tenant_id) or self.is_operator(p)

    def can_chat(self, p: Principal) -> None:
        if p.role not in CHAT_ROLES:
            raise Forbidden("role may not chat")

    def can_use_session(self, p: Principal, session_tenant: str) -> None:
        self.can_chat(p)
        if not hmac.compare_digest(p.tenant_id, session_tenant):
            raise Forbidden("not your session")

    def can_control(self, p: Principal) -> None:
        if p.role != "admin" or (self.platform_tenant and not self.is_operator(p)):
            raise Forbidden("control plane requires an operator admin")

    def can_revoke(self, p: Principal, tenant_id: str | None = None) -> None:
        """Admins revoke tokens of their own tenant's users; operator admins, of any tenant."""
        if p.role != "admin":
            raise Forbidden("revoking tokens requires admin")
        if tenant_id is not None and not self._same_tenant_or_operator(p, tenant_id):
            raise Forbidden("revoking another tenant's tokens requires an operator admin")

    def can_review(self, p: Principal, tenant_id: str | None = None) -> None:
        """Support and admins work their own tenant's tickets; operator staff, any tenant's."""
        if p.role not in ("support", "admin"):
            raise Forbidden("review queue requires support or admin")
        if tenant_id is not None and not self._same_tenant_or_operator(p, tenant_id):
            raise Forbidden("ticket not found or not yours")
