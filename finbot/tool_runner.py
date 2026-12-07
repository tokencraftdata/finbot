"""A tool in a pod of its own.

finbot/sandbox.py limits a tool's process but leaves it on the agent's machine, as the agent's
OS user. For a tool the agent should not trust at all, run it somewhere else:

    agent pod                                    tool pod (deploy/k8s/tool-runner.yaml)
    Tool(..., remote("http://finbot-tool:8080/v1/tools/lookup"))
        POST {"caller", "args"} + the grant  ->  ToolRunner: check the grant, run the tool in
                                                  a sandboxed process, return its result

What the tool pod has: the tool's code and the PUBLIC half of the grant key. What it does not
have: a cloud role, a service account token, a route out (not even DNS), the session store, the
model, any signing key. It can check a grant; it cannot make one.

The runner trusts nothing but the grant. A call runs only if the grant is signed by the agent
platform's key, is for this agent's tool set, names this tenant, session and person, has not
expired, and carries the scope this tool needs. So a pod that can reach the runner still cannot
call a tool, and an agent cannot use a grant for one tenant to read another's data. The tool is
given only what the grant proves: tenant, subject, session, agent and scopes.

Every call and every refused grant is logged with the tool, tenant, session, agent and grant
id; arguments and results are not.

Not covered: the call travels as plain HTTP inside the cluster, and a grant can be used again
until it expires (five minutes), by whoever holds it. Both ends are the platform's own pods.

Calls in one pod. Every call runs as the pod's one OS user, so the pod keeps them apart in two
ways. A pod serves only the tenants it is started for (FINBOT_TOOL_TENANTS): a grant for any
other tenant is refused, so a Deployment per tenant is enforced by the runner and not left to
routing. And a call's files do not outlive it (FINBOT_TOOL_SCRATCH, sandbox.Scratch): its
working folder, and anything it left in the folders the pod can write to, are removed when it
ends.

Still not separated: two calls running at the same moment in one pod can see each other's
files, and a tool process can read the memory of another process of its user where the kernel
lets it. Both stay inside the tenants the pod serves. A tool that must not carry anything
between two people of one tenant needs a pod, or a microVM, per call.
"""
from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Any
from urllib.parse import urlsplit

from .agent_identity import GrantDenied, GrantIssuer
from .http_api import SECURITY_HEADERS, STATUS, HttpError, _body, _token
from .keys import PublicKeyVerifier
from .sandbox import MAX_REPLY_BYTES, SandboxError, Scratch, sandboxed, write_key, writing
from .security import AuthError

log = logging.getLogger("finbot.tools")
ROUTE = re.compile(r"^/v1/tools/([a-z][a-z0-9_]{1,39})$")
SCOPE = re.compile(r"^[a-z][a-z0-9_]{1,31}:(read|write)$")
Send = Callable[[bytes, str], tuple[int, bytes]]


class ToolRunner:
    """WSGI app that runs the named tools for one agent. `tools` maps a tool name to
    ("package.module:function", "<resource>:read|write"). `grants` only needs to verify."""

    def __init__(self, tools: dict[str, tuple[str, str]], grants: GrantIssuer, agent: str, *,
                 audience: str | None = None, root: str | None = None, timeout_s: float = 5.0,
                 memory_mb: int = 512, tenants: Iterable[str] | None = None, scratch: Scratch | None = None,
                 one_at_a_time: bool = False, wait_s: float = 3.0):
        """`tenants`: the only tenants this runner serves (None: any, for a tool that is trusted
        with all of them). `scratch`: where calls work, emptied after each one.
        `one_at_a_time`: this process runs one call at a time, so two calls never have files or
        a process running at the same moment; a call that has waited `wait_s` for its turn is
        answered 503. Run one worker process per pod with it (see deploy/k8s/tool-runner.yaml):
        the lock is this process's, and a second worker would have its own."""
        if not tools:
            raise ValueError("a tool runner needs at least one tool")
        self.tenants = None if tenants is None else frozenset(tenants)
        if self.tenants is not None and not self.tenants:
            raise ValueError("a tool runner bound to tenants needs at least one")
        kw: dict[str, Any] = {"timeout_s": timeout_s, "memory_mb": memory_mb, "scratch": scratch}
        if root is not None:
            kw["root"] = root
        self.tools: dict[str, tuple[Callable[[Any, dict], dict], str]] = {}
        for name, (target, scope) in tools.items():
            if not ROUTE.match(f"/v1/tools/{name}") or not SCOPE.match(scope):
                raise ValueError(f"tool {name!r} needs a plain name and a '<resource>:read|write' scope")
            self.tools[name] = (sandboxed(target, **kw), scope)
        self.grants, self.agent, self.audience = grants, agent, audience or f"{agent}-tools"
        self._turn = threading.Lock() if one_at_a_time else None
        self.wait_s = wait_s

    def __call__(self, environ: dict, start_response: Callable[..., Any]) -> Iterable[bytes]:
        rid = uuid.uuid4().hex
        extra: list[tuple[str, str]] = []
        try:
            code, payload = self._route(environ)
        except HttpError as e:
            code, payload, extra = e.code, {"error": e.message}, e.headers
        except AuthError:
            log.warning("no grant rid=%s path=%s", rid, str(environ.get("PATH_INFO", ""))[:80])
            code, payload = 401, {"error": "unauthorized"}
        except GrantDenied as e:                   # the reason goes to the log, not into the reply
            log.warning("grant refused rid=%s path=%s reason=%s", rid, str(environ.get("PATH_INFO", ""))[:80], e)
            code, payload = 403, {"error": "forbidden"}
        except Exception:  # noqa: BLE001 - never leak internals to the caller
            log.exception("unhandled rid=%s", rid)
            code, payload = 500, {"error": "internal error"}
        data = json.dumps(payload).encode()
        start_response(STATUS[code], [("Content-Type", "application/json"), ("Content-Length", str(len(data))),
                                      ("X-Request-Id", rid), *SECURITY_HEADERS, *extra])
        return [data]

    def _route(self, environ: dict) -> tuple[int, dict]:
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "")
        if path == "/healthz":
            return 200, {"ok": True}
        m = ROUTE.match(path)
        if m is None or m.group(1) not in self.tools:
            raise HttpError(404, "not found")
        if method != "POST":
            raise HttpError(405, "use POST", [("Allow", "POST")])
        name = m.group(1)
        handler, scope = self.tools[name]
        grant, body = _token(environ), _body(environ)
        who, args = body.get("caller"), body.get("args")
        if not isinstance(who, dict) or not isinstance(args, dict) or not all(
                isinstance(who.get(k), str) and who[k] for k in ("tenant_id", "subject", "session_id")):
            raise HttpError(400, "send caller (tenant_id, subject, session_id) and args")
        g = self.grants.verify(grant, tool=name, tenant_id=who["tenant_id"], session_id=who["session_id"],
                               needed=scope, actor=self.agent, audience=self.audience, exact=True)
        if g.subject != who["subject"]:
            raise GrantDenied("grant is for another person")
        if self.tenants is not None and g.tenant_id not in self.tenants:
            raise GrantDenied("this pod does not serve that tenant")     # a good grant, sent to the wrong pod
        proven = {"tenant_id": g.tenant_id, "subject": g.subject, "session_id": g.session_id,
                  "agent": g.actor, "scopes": sorted(g.scopes)}
        # For a write: the platform's key for this call, the same on every attempt. It is not
        # part of the grant and proves nothing; the handler reads it with write_key()
        # and passes it on as an idempotency key.
        key = body.get("key")
        key = key if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{1,64}", key) else ""
        # One line per call: who, for whom, under which grant. Never the arguments or the result.
        log.info("tool call tool=%s tenant=%s session=%s agent=%s grant=%s", name, g.tenant_id, g.session_id,
                 g.actor, g.grant_id)
        if self._turn is not None and not self._turn.acquire(timeout=self.wait_s):
            raise HttpError(503, "busy", [("Retry-After", "1")])
        try:
            with writing(key):
                return 200, handler(proven, args)
        except SandboxError as e:
            log.warning("tool failed tool=%s grant=%s: %s", name, g.grant_id, e)
            return 200, {"status": "error", "source": name, "data": None}
        finally:
            if self._turn is not None:
                self._turn.release()


NOT_RUN = {"status": "refused", "source": "platform", "data": None}


def remote(url: str, *, timeout_s: float = 15.0, send: Send | None = None) -> Callable[..., dict]:
    """A handler for finbot.agentkit.Tool that sends the call to a ToolRunner at `url`
    (http://host:port/v1/tools/<name>) with the grant the kit made for this round of calls.
    `send(body, grant) -> (status, reply bytes)` replaces the network in tests.

    A runner that says it did not run the call (401, 403, or 503 "busy") is a refusal: nothing
    was changed, and a write is recorded as not made. Anything else that is not a reply leaves
    the outcome unknown. `timeout_s` must be longer than the runner's wait for its turn plus the
    tool's own time limit (3 s and 5 s by default), or a call given up on here could still run."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query \
            or not ROUTE.match(parts.path):
        raise ValueError("url must be http(s)://host[:port]/v1/tools/<name>")
    secure, host, port, path = parts.scheme == "https", parts.hostname, parts.port, parts.path

    def post(body: bytes, grant: str) -> tuple[int, bytes]:
        conn = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(host, port, timeout=timeout_s)
        try:
            conn.request("POST", path, body, {"Content-Type": "application/json", "Authorization": f"Bearer {grant}"})
            reply = conn.getresponse()             # a redirect is an answer here, never followed
            return reply.status, reply.read(MAX_REPLY_BYTES + 1)
        finally:
            conn.close()

    def handler(caller: Any, args: dict, grant: str) -> dict:
        who = caller if isinstance(caller, dict) else asdict(caller)
        body = json.dumps({"caller": {k: who[k] for k in ("tenant_id", "subject", "session_id")},
                           "args": args, "key": write_key()}).encode()
        try:
            status, raw = (send or post)(body, grant)
        except (OSError, http.client.HTTPException):
            raise SandboxError("unreachable") from None
        if status in (401, 403) or (status == 503 and b"busy" in raw[:200]):
            return dict(NOT_RUN)
        if status != 200:
            raise SandboxError("failed")
        if len(raw) > MAX_REPLY_BYTES:
            raise SandboxError("reply too large")
        try:
            reply = json.loads(raw)
        except ValueError:
            raise SandboxError("reply was not JSON") from None
        if not isinstance(reply, dict):
            raise SandboxError("reply was not an object")
        return reply

    handler.wants_grant = True                     # type: ignore[attr-defined]
    handler.__name__ = f"remote_{path.rsplit('/', 1)[-1]}"
    return handler


def from_env(env: dict[str, str] | None = None) -> ToolRunner:
    """The runner a tool pod starts: `gunicorn "finbot.tool_runner:from_env()"`.

        FINBOT_TOOLS               name=package.module:function@resource:read, comma separated
        FINBOT_TOOL_AGENT          the agent these tools belong to
        FINBOT_TOOL_ROOT           folder the tool modules are imported from
        FINBOT_GRANT_PUBLIC_DER    the grant key's public half (base64 DER, from kms get-public-key)
        FINBOT_GRANT_KID           its key id, as the agent's grants name it
        FINBOT_TOOL_TENANTS        the tenants this pod serves, comma separated. "*" serves all
                                   of them, and says the tool is trusted not to mix them up
        FINBOT_TOOL_SCRATCH        optional: an empty folder of the pod's own where calls work;
                                   it is emptied after every call
        FINBOT_TOOL_SWEEP          optional, with FINBOT_TOOL_SCRATCH: other folders the pod's
                                   user can write to (/dev/shm), comma separated, emptied too
        FINBOT_TOOL_ONE_AT_A_TIME  optional, "1": this process runs one call at a time (run one
                                   worker process per pod with it); a call that waits 3 s is 503
        LOG_LEVEL                  optional, default INFO: each call is one INFO line

    There is no shared-secret mode: a pod that could check a grant with a secret could also make one."""
    e = os.environ if env is None else env
    if env is None:            # the pod's own start: without this the per-call INFO lines are dropped
        logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    missing = [k for k in ("FINBOT_TOOLS", "FINBOT_TOOL_AGENT", "FINBOT_TOOL_ROOT", "FINBOT_GRANT_PUBLIC_DER",
                           "FINBOT_GRANT_KID", "FINBOT_TOOL_TENANTS") if not e.get(k)]
    if missing:
        raise ValueError(f"tool runner needs {', '.join(missing)}")
    tools: dict[str, tuple[str, str]] = {}
    for item in e["FINBOT_TOOLS"].split(","):
        name, _, rest = item.strip().partition("=")
        target, _, scope = rest.partition("@")
        if not name or not target or not scope:
            raise ValueError("FINBOT_TOOLS entries are name=package.module:function@resource:read")
        tools[name] = (target, scope)
    verifier = PublicKeyVerifier(base64.b64decode(e["FINBOT_GRANT_PUBLIC_DER"]), e["FINBOT_GRANT_KID"])
    named = {t.strip() for t in e["FINBOT_TOOL_TENANTS"].split(",") if t.strip()}
    if not named or ("*" in named and len(named) > 1):
        raise ValueError('FINBOT_TOOL_TENANTS is a list of tenants, or "*" alone')
    sweep = tuple(d.strip() for d in e.get("FINBOT_TOOL_SWEEP", "").split(",") if d.strip())
    if sweep and not e.get("FINBOT_TOOL_SCRATCH"):
        raise ValueError("FINBOT_TOOL_SWEEP needs FINBOT_TOOL_SCRATCH")
    scratch = Scratch(e["FINBOT_TOOL_SCRATCH"], sweep) if e.get("FINBOT_TOOL_SCRATCH") else None
    return ToolRunner(tools, GrantIssuer(signer=verifier), e["FINBOT_TOOL_AGENT"], root=e["FINBOT_TOOL_ROOT"],
                      tenants=None if named == {"*"} else named, scratch=scratch,
                      one_at_a_time=e.get("FINBOT_TOOL_ONE_AT_A_TIME") == "1")
