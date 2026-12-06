"""Agents as a service: stored sessions and an HTTP API for every agent on a Platform.

    GET  /v1/agents                                   the agents the caller's role may use
    POST /v1/agents/<agent>/sessions                  start a session         -> {"session_id"}
    POST /v1/agents/<agent>/sessions/<id>/messages    {"msg_id", "text"}      -> the turn's result
    POST /v1/agents/<agent>/sessions/<id>/handoff     {"msg_id", "to"}        -> {"session_id", "agent"}

A turn is durable the same way the support bot's is, because it uses the same session store
(finbot/store.py locally, finbot/store_dynamo.py in production):

    load      the session is read from the store, so it survives a restart and any pod can serve it
    lease     one worker runs a session at a time; a second request gets 409 and resends. The
              lease is renewed before each model call; a turn that has lost it stops with 409
    journal   a turn is recorded as started before the model is called
    commit    state, answer and the turn are written together, only if nobody else wrote first
    resend    the same msg_id returns the stored answer and runs nothing
    outage    a turn that could not reach the model is not committed, so a resend runs it; unless
              a write tool had already run, when it is committed with a fixed answer instead
    once      a write tool call is journaled before it runs, under the message it belongs to. If
              the message is run again (a lost lease, a lost commit), the same call is not made
              twice; a call whose outcome is unknown is never repeated

Stored state is sealed per tenant and session by the store. A session id names its tenant; a
caller from another tenant, or the right tenant but another person, is told it does not exist.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable
from typing import Any

from .agentkit import Agent, AgentSession, Platform, SpecError
from .crypto import session_tenant
from .http_api import SECURITY_HEADERS, STATUS, HttpError, _body, _str, _token
from .ratelimit import RateLimited
from .security import AuthError, Forbidden, Principal
from .service import MSG_ID, BadRequest
from .store import LeaseHeld, SessionExpired, StaleWrite

log = logging.getLogger("finbot.agents")
SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]{8,128}$")
AGENT = r"([a-z][a-z0-9_]{1,39})"
ROUTES = {"sessions": re.compile(rf"^/v1/agents/{AGENT}/sessions$"),
          "messages": re.compile(rf"^/v1/agents/{AGENT}/sessions/([A-Za-z0-9_.-]{{8,128}})/messages$"),
          "handoff": re.compile(rf"^/v1/agents/{AGENT}/sessions/([A-Za-z0-9_.-]{{8,128}})/handoff$")}


class NotFound(Exception):
    """No such agent or session for this caller. Also the answer for another tenant's or another
    person's session: it must look exactly like one that does not exist."""


class AgentService:
    def __init__(self, platform: Platform, store: Any, verifier: Any, limiter: Any = None,
                 worker_id: str = "", lease_s: float = 60):
        self.platform, self.store, self.verifier, self.limiter = platform, store, verifier, limiter
        self.worker_id, self.lease_s = worker_id or f"a_{uuid.uuid4().hex[:8]}", lease_s

    # ------------------------------------------------------------------ helpers

    def _who(self, token: str) -> Principal:
        who = self.verifier.verify(token)              # AuthError -> 401 (signature, expiry, revocation)
        if self.limiter is not None:
            self.limiter.check(who.subject, who.tenant_id)
        return who

    def _agent(self, name: str, who: Principal) -> Agent:
        agent = self.platform.agents.get(name)
        if agent is None or not agent.spec.scopes_for(who.role, who.scopes or None):
            raise NotFound(name)                       # an agent you may not use is not listed either
        return agent

    def _open(self, agent: Agent, session_id: str, who: Principal) -> tuple[int, AgentSession]:
        """Claim and load a session for this caller, or NotFound."""
        if not SESSION_ID.match(session_id or "") or session_tenant(session_id) != who.tenant_id:
            raise NotFound("session")
        def owned() -> tuple[int, AgentSession | None]:
            try:
                version, state = self.store.load(session_id)
                ok = (state.get("kind") == "agentkit" and state.get("agent") == agent.spec.name
                      and state["caller"]["session_id"] == session_id)
                session = AgentSession.load(state) if ok else None
            except (KeyError, TypeError, AttributeError, SessionExpired):
                return 0, None
            mine = session is not None and (session.caller.tenant_id, session.caller.subject) == (
                who.tenant_id, who.subject)
            return version, session if mine else None

        if owned()[1] is None:                         # checked before the lease: a stranger cannot hold it
            raise NotFound("session")
        try:
            self.store.claim(session_id, self.worker_id, self.lease_s)      # LeaseHeld -> 409
        except (KeyError, SessionExpired):
            raise NotFound("session") from None
        version, session = owned()                     # read again under the lease
        if session is None:
            self.store.release(session_id, self.worker_id)
            raise NotFound("session")
        return version, session

    # ------------------------------------------------------------------ operations

    def agents(self, token: str) -> dict:
        who = self._who(token)
        return {"agents": [{"name": name, "tools": [t["name"] for t in a.visible_tools(a.new_session(who).caller)]}
                           for name, a in sorted(self.platform.agents.items())
                           if a.spec.scopes_for(who.role, who.scopes or None)]}

    def start(self, token: str, agent_name: str) -> str:
        who = self._who(token)
        return self._create(self._agent(agent_name, who).new_session(who))

    def _once(self, session_id: str, msg_id: str) -> Callable[[str, dict, Callable[[], Any]], Any]:
        """At most one run of each write tool call within one message, across workers and reruns."""
        def once(tool: str, args: dict, run: Callable[[], Any]) -> Any:
            self.store.claim(session_id, self.worker_id, self.lease_s)      # still ours, right before the change
            op = hashlib.sha256(json.dumps([session_id, msg_id, tool, args], sort_keys=True).encode()).hexdigest()[:48]
            seen = self.store.begin_action(op, session_id, msg_id, tool, {})     # no arguments are stored
            if seen == "succeeded":
                return {"status": "found", "source": tool, "data": {"already_done": True}}
            if seen not in ("new", "failed"):          # started and never finished: nobody knows
                return {"status": "error", "source": tool, "data": None}
            try:
                env = run()
            except Exception:
                self.store.finish_action(op, "unknown", {})
                raise
            done = isinstance(env, dict) and env.get("status") == "found"
            self.store.finish_action(op, "succeeded" if done else "failed", {})
            return env
        return once

    def _create(self, session: AgentSession) -> str:
        self.store.create(session.caller.session_id, session.caller.tenant_id, session.dump())
        return session.caller.session_id

    def send(self, token: str, agent_name: str, session_id: str, msg_id: str, text: str) -> dict:
        who = self._who(token)
        if not MSG_ID.match(msg_id or ""):
            raise BadRequest("msg_id must be 8-64 characters of A-Z a-z 0-9 _ -")
        if not isinstance(text, str):
            raise BadRequest("text must be a string")
        agent = self._agent(agent_name, who)
        version, session = self._open(agent, session_id, who)
        try:
            problem = agent.identity_problem(session, who)
            if problem:                                # role changed, revoked, expired: nothing is journaled
                agent.ask(session, text, who)          # records the refusal; changes no state
                raise Forbidden(problem)
            done = self.store.begin_turn(session_id, msg_id, self.worker_id, text)
            if done is not None:
                return done
            turn = agent.ask(session, text, who,
                             before_step=lambda: self.store.claim(session_id, self.worker_id, self.lease_s),
                             once=self._once(session_id, msg_id))
            meta = {"blocked_by": turn.blocked_by, "reasons": turn.reasons, "agent": agent.spec.name,
                    "tools": turn.tools_called, "steps": turn.steps}
            if turn.blocked_by == "unavailable":       # not committed: the same msg_id can be sent again
                return {"answer": turn.answer, **meta, "retry_after_s": 30, "deduplicated": False}
            new_version = self.store.commit_turn(session_id, msg_id, self.worker_id, version, session.dump(),
                                                 turn.answer, meta)       # StaleWrite -> 409
            return {"answer": turn.answer, **meta, "version": new_version, "deduplicated": False}
        finally:
            try:
                self.store.release(session_id, self.worker_id)
            except Exception as e:  # noqa: BLE001 - best effort; the lease expires anyway
                log.warning("lease release failed: %s", type(e).__name__)

    def hand_off(self, token: str, agent_name: str, session_id: str, msg_id: str, to: str) -> dict:
        """A session on agent `to`. Sending the same msg_id again returns the same session."""
        who = self._who(token)
        if not MSG_ID.match(msg_id or ""):
            raise BadRequest("msg_id must be 8-64 characters of A-Z a-z 0-9 _ -")
        agent = self._agent(agent_name, who)
        target = self._agent(to, who)                  # NotFound if this caller may not use the target
        _, source = self._open(agent, session_id, who)
        try:
            try:
                new = self.platform.hand_off(source, target.spec.name, who)     # PermissionError -> 403
            except SpecError:
                raise BadRequest("a request cannot be handed to an agent it has already passed through") from None
            # The new session's id follows from the request, so a resend finds the one already made.
            new_id = f"{who.tenant_id}.{uuid.uuid5(uuid.NAMESPACE_URL, f'{session_id}/{msg_id}/{target.spec.name}')}"
            new.caller = dataclasses.replace(new.caller, session_id=new_id)
            try:
                self._open(target, new_id, who)
                self.store.release(new_id, self.worker_id)
            except NotFound:
                self._create(new)
        finally:
            self.store.release(session_id, self.worker_id)
        return {"session_id": new_id, "agent": target.spec.name}


class AgentApp:
    """WSGI app. Same error mapping and response headers as the support bot's API."""

    def __init__(self, service: AgentService):
        self.service = service

    def __call__(self, environ: dict, start_response: Callable[..., Any]) -> Iterable[bytes]:
        rid = uuid.uuid4().hex
        extra: list[tuple[str, str]] = []
        try:
            code, payload = self._route(environ)
        except HttpError as e:
            code, payload, extra = e.code, {"error": e.message}, e.headers
        except AuthError:
            code, payload, extra = 401, {"error": "unauthorized"}, [("WWW-Authenticate", 'Bearer realm="finbot"')]
        except (NotFound, SessionExpired):
            code, payload = 404, {"error": "not found"}
        except (Forbidden, PermissionError):
            code, payload = 403, {"error": "forbidden"}
        except BadRequest as e:
            code, payload = 400, {"error": str(e)}
        except RateLimited as e:
            code, payload, extra = 429, {"error": "rate limited"}, [("Retry-After", str(int(e.retry_after_s)))]
        except (LeaseHeld, StaleWrite):
            code, payload, extra = 409, {"error": "this session is busy; resend the same msg_id"}, \
                [("Retry-After", "1")]
        except Exception:  # noqa: BLE001 - never leak internals to the caller
            log.exception("unhandled rid=%s", rid)
            code, payload = 500, {"error": "internal error"}
        if code == 200 and payload.get("blocked_by") == "unavailable":
            code, extra = 503, [("Retry-After", "30")]
        data = json.dumps({**payload, "request_id": rid} if code >= 400 else payload).encode()
        start_response(STATUS[code], [("Content-Type", "application/json"), ("Content-Length", str(len(data))),
                                      ("X-Request-Id", rid), *SECURITY_HEADERS, *extra])
        return [data]

    def _route(self, environ: dict) -> tuple[int, dict]:
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "")
        if path == "/healthz":
            return 200, {"ok": True}
        if environ.get("QUERY_STRING"):
            raise HttpError(400, "query parameters are not accepted")
        if path == "/v1/agents":
            if method != "GET":
                raise HttpError(405, "use GET", [("Allow", "GET")])
            return 200, self.service.agents(_token(environ))
        if method != "POST":
            raise HttpError(405, "use POST", [("Allow", "POST")])
        if m := ROUTES["sessions"].match(path):
            return 201, {"session_id": self.service.start(_token(environ), m.group(1)), "agent": m.group(1)}
        if m := ROUTES["messages"].match(path):
            token, body = _token(environ), _body(environ)
            return 200, self.service.send(token, m.group(1), m.group(2), _str(body, "msg_id"), _str(body, "text"))
        if m := ROUTES["handoff"].match(path):
            token, body = _token(environ), _body(environ)
            return 201, self.service.hand_off(token, m.group(1), m.group(2), _str(body, "msg_id"), _str(body, "to"))
        raise HttpError(404, "not found")
