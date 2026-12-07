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
    once      a write tool call is journaled before it runs, under its place in the message. If
              the message is run again (a lost lease, a lost commit), that place answers from the
              journal and the tool is not called a second time, whatever its first outcome
    fence     every run of a turn has its own id, and that id holds the lease. The journal is
              written only by the run that holds it: a run that was taken over cannot claim a
              write, start one or record its outcome, and stops with 409
    key       the journal's id for a write is handed to the tool (agentkit.write_key) as an
              idempotency key for the system that makes the change, and kept, so that system
              can be asked what became of a write whose outcome was lost (Tool.outcome)

Stored state is sealed per tenant and session by the store. A session id names its tenant; a
caller from another tenant, or the right tenant but another person, is told it does not exist.
"""
from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import json
import logging
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from .agentkit import Agent, AgentSession, Interrupted, Once, Platform, SpecError, writing
from .crypto import session_tenant
from .dlp import scan
from .http_api import SECURITY_HEADERS, STATUS, HttpError, _body, _str, _token
from .ratelimit import RateLimited
from .security import AuthError, Forbidden, Principal
from .service import MSG_ID, BadRequest
from .store import LeaseHeld, SessionExpired, StaleWrite
from .tenancy import tenant_scope

log = logging.getLogger("finbot.agents")
SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]{8,128}$")
AGENT = r"([a-z][a-z0-9_]{1,39})"
ROUTES = {"sessions": re.compile(rf"^/v1/agents/{AGENT}/sessions$"),
          "messages": re.compile(rf"^/v1/agents/{AGENT}/sessions/([A-Za-z0-9_.-]{{8,128}})/messages$"),
          "handoff": re.compile(rf"^/v1/agents/{AGENT}/sessions/([A-Za-z0-9_.-]{{8,128}})/handoff$")}


class NotFound(Exception):
    """No such agent or session for this caller. Also the answer for another tenant's or another
    person's session: it must look exactly like one that does not exist."""


def _as_tenant(method: Callable[..., Any]) -> Callable[..., Any]:
    """An operation called with the caller's token: the token is verified once, and everything
    the operation reads or writes in the store is done inside that caller's tenant scope
    (finbot/tenancy.py), so tenant-scoped storage serves it with that tenant's credentials and
    refuses anything else. The method itself receives the verified caller in place of the token."""
    @functools.wraps(method)
    def run(self: AgentService, token: str, *args: Any, **kwargs: Any) -> Any:
        who = self._who(token)
        with tenant_scope(who.tenant_id):
            return method(self, who, *args, **kwargs)
    return run


class AgentService:
    def __init__(self, platform: Platform, store: Any, verifier: Any, limiter: Any = None,
                 worker_id: str = "", lease_s: float = 60, tenant_turns: int = 8):
        """`tenant_turns`: turns one tenant may have running in this process at once. The
        limiter bounds how often a tenant asks; this bounds how much of the process its slow
        turns can hold, so the others still get served. Past it: 429, try again."""
        self.platform, self.store, self.verifier, self.limiter = platform, store, verifier, limiter
        self.worker_id, self.lease_s = worker_id or f"a_{uuid.uuid4().hex[:8]}", lease_s
        # A lease is held by one run of one request, not by the worker: `_run_id` names it. Two
        # requests, in one process or two, then never share a lease, and a run that lost its
        # lease cannot pass for the one that took it. `_busy` answers the common case, a second
        # request for a session this process is already serving, without a store call.
        self._busy: set[str] = set()
        self._busy_lock = threading.Lock()
        if tenant_turns < 1:
            raise ValueError("tenant_turns must be at least 1")
        self.tenant_turns = tenant_turns
        self._running: dict[str, int] = {}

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

    def _owned(self, agent: Agent, session_id: str, who: Principal) -> tuple[int, AgentSession | None]:
        """The stored session if it is live, on this agent and this caller's; else (0, None).
        Takes no lease."""
        if not SESSION_ID.match(session_id or "") or session_tenant(session_id) != who.tenant_id:
            return 0, None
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

    def _run_id(self) -> str:
        return f"{self.worker_id}:{uuid.uuid4().hex[:12]}"

    def _open(self, agent: Agent, session_id: str, who: Principal) -> tuple[int, AgentSession, str]:
        """Claim and load a session for this caller, or NotFound. The third value is this run's
        id: the lease is its, and everything it writes is written under it."""
        run = self._run_id()
        if self._owned(agent, session_id, who)[1] is None:     # before the lease: a stranger cannot hold it
            raise NotFound("session")
        with self._busy_lock:
            if session_id in self._busy:
                raise LeaseHeld(f"{session_id} is running in this worker")  # -> 409, like another worker's lease
            self._busy.add(session_id)
        try:
            self.store.claim(session_id, run, self.lease_s)                 # LeaseHeld -> 409
            version, session = self._owned(agent, session_id, who)          # read again under the lease
        except (KeyError, SessionExpired):
            self._busy.discard(session_id)
            raise NotFound("session") from None
        except BaseException:
            self._busy.discard(session_id)
            raise
        if session is None:
            self._release(session_id, run)
            raise NotFound("session")
        return version, session, run

    def _release(self, session_id: str, run: str) -> None:
        """Give a session back: the store's lease first, then this process's own mark."""
        try:
            self.store.release(session_id, run)
        except Exception as e:  # noqa: BLE001 - best effort; the lease expires anyway
            log.warning("lease release failed: %s", type(e).__name__)
        finally:
            self._busy.discard(session_id)

    # ------------------------------------------------------------------ operations

    def agents(self, token: str) -> dict:
        who = self._who(token)
        return {"agents": [{"name": name, "tools": [t["name"] for t in a.visible_tools(a.new_session(who).caller)]}
                           for name, a in sorted(self.platform.agents.items())
                           if a.spec.scopes_for(who.role, who.scopes or None)]}

    @_as_tenant
    def start(self, who: Principal, agent_name: str) -> str:
        return self._create(self._agent(agent_name, who).new_session(who))

    def _once(self, agent: Agent, session: AgentSession, msg_id: str, run_id: str) -> Once:
        """Each write tool call of one message runs at most once, across workers and reruns.

        A call is journaled before it runs, in one record whose id is a hash of the session,
        the message, the tool, its arguments and how many times this run has asked for exactly
        that call. The id does not depend on the order the model asks in. When the message is
        run again, the same call finds the same record and is answered from the journal: done,
        not done, or unknown. The handler is not called a second time, wherever in the rerun the
        call comes. A rerun may first repeat what earlier runs of the message asked for; until
        it has asked for every one of them again, anything else it asks for is refused, so it
        cannot make a different change in place of one already made. After that it may go on
        (an earlier run that stopped half way is finished, not abandoned). Every answer the
        journal gives in place of the tool is a security event. The tool's result is not
        stored, so a replayed call says that it was done, not what it returned.

        The journal is written as `run_id`, and only while that run holds the lease (the store
        checks both in one transaction). A run that has been taken over is stopped here, before
        the tool, with the store's StaleWrite. The check and the tool call cannot be one step,
        so the journal's id for the write is also the tool's idempotency key (write_key): the
        system that makes the change is what finally refuses a second one.

        A write whose outcome was lost stays "unknown" and is not repeated. If its tool can ask
        the system of record (Tool.outcome), a later run asks: done, not done, or never
        received, and only in the last case is the call made again, under the same key."""
        who, session_id = session.caller, session.caller.session_id

        def op(*parts: Any) -> str:
            return hashlib.sha256(json.dumps([session_id, msg_id, *parts], sort_keys=True).encode()).hexdigest()[:48]

        def note(event: str, severity: str, tool: str, reason: str) -> None:
            self.platform.events.emit(event, severity, tenant=who.tenant_id, session_id=session_id,
                                      subject=who.subject, resource=tool, decision="replay", reasons=[reason],
                                      agent=agent.spec.name)

        def journal(write: Callable[[], Any]) -> Any:
            try:
                return write()
            except (StaleWrite, LeaseHeld, SessionExpired) as e:   # this run no longer owns the session
                raise Interrupted from e

        def record(place: str, tool: str, outcome: str) -> None:
            """Say how a call that has just been made ended. If the journal cannot be written,
            the call was still made: that is an unknown outcome, said loudly, and the turn
            stops. It is not "the tool failed"."""
            try:
                journal(lambda: self.store.finish_action(place, outcome, {}, run_id))
            except Interrupted:
                note("write_outcome_unknown", "high", tool, "journal_lost")
                raise
            except Exception as e:
                note("write_outcome_unknown", "high", tool, "journal_failed")
                raise Interrupted from e

        def make(place: str, tool: str, run: Callable[[], Any]) -> Any:
            """Call the tool, under its key, and record what became of it."""
            try:
                with writing(place):
                    env = run()
            except Interrupted:
                # Stopped before the tool was called (the session was taken while an approval
                # was waited for). This run may no longer write the journal; the run that took
                # over already holds the action as unknown and asks the system of record.
                raise
            except Exception:
                note("write_outcome_unknown", "high", tool, "tool_raised")
                record(place, tool, "unknown")
                raise
            status = env.get("status") if isinstance(env, dict) else None
            # "refused" is the only status that says the handler changed nothing
            outcome = {"found": "succeeded", "refused": "failed"}.get(str(status), "unknown")
            # If the lease was lost while the tool ran, the action is already "unknown" and
            # stays so: the change may have been made, and this run may not say which.
            record(place, tool, outcome)
            if outcome == "unknown":
                note("write_outcome_unknown", "high", tool, f"status_{status}"[:40])
            return env

        def settled(place: str, tool: str, was: str) -> str:
            """An unknown write, after asking the system that makes the change: "succeeded",
            "failed", "none" (it never received it) or "unknown" (it cannot be asked)."""
            ask = agent.tools[tool].outcome if tool in agent.tools else None
            if ask is None:
                return "unknown"
            try:
                found = ask(who, place)
            except Exception:  # noqa: BLE001 - not being able to ask leaves it unknown
                return "unknown"
            if found not in ("succeeded", "failed", None):
                return "unknown"
            if found is not None:
                journal(lambda: self.store.finish_action(place, found, {"settled": True}, run_id, was=was))
                note("write_outcome_settled", "low", tool, found)
            return found or "none"

        asked: dict[str, int] = {}       # this run: how many times each exact call was asked
        earlier: set[str] | None = None  # records of this message that runs before this one left
        repeated: set[str] = set()

        def once(tool: str, n: int, args: dict, run: Callable[[], Any]) -> Any:
            # `n`, the call's position, is not part of the record: a rerun may ask in another
            # order. Only hashes are stored.
            nonlocal earlier
            if earlier is None:
                earlier = {a["op_id"] for a in self.store.actions_of(session_id, msg_id)}
            call = op("call", tool, args)
            asked[call] = asked.get(call, 0) + 1
            place = op("write", tool, args, asked[call])
            if place not in earlier and earlier - repeated:
                note("write_not_repeated", "medium", tool, "different_call")     # not what the earlier run asked
                return {"status": "refused", "source": "platform", "data": None}
            seen = journal(lambda: self.store.begin_action(place, session_id, msg_id, tool, {"call": call}, run_id))
            repeated.add(place)
            if seen == "new":
                return make(place, tool, run)
            if seen in ("unknown", "pending"):
                # "pending" here is unknown too: its run stopped without recording an outcome,
                # or lost the lease and may still be inside the tool. Either way this run does
                # not know, and asks the system that makes the change.
                was, seen = seen, settled(place, tool, seen)
                if seen == "none":                     # never received: make it now, under the same key
                    journal(lambda: self.store.finish_action(place, "pending", {}, run_id, was=was))
                    note("write_made_after_unknown", "medium", tool, "no_record")
                    return make(place, tool, run)
            if seen == "failed":                       # the first run's call changed nothing; nor does this
                note("write_not_repeated", "low", tool, "not_made")
                return {"status": "refused", "source": "platform", "data": None}
            if seen == "succeeded":
                note("write_not_repeated", "low", tool, "already_done")
                return {"status": "found", "source": tool, "data": {"already_done": True}}
            note("write_not_repeated", "high", tool, "outcome_unknown")     # started, never finished
            return {"status": "error", "source": tool, "data": None}
        return once

    def unknown_writes(self, session_id: str) -> list[dict]:
        """Writes of this session whose outcome nobody recorded: for each, the key the tool was
        given (`op_id`), the tool (`kind`) and the message (`msg_id`). An operator, or a job,
        takes the key to the system that makes the change."""
        return self.store.unknown_actions(session_id)

    def _exists(self, session_id: str) -> bool:
        """Whether the store has this session, live or expired."""
        try:
            self.store.tenant_of(session_id)
        except KeyError:
            return False
        except SessionExpired:
            pass
        return True

    def _create(self, session: AgentSession) -> str:
        self.store.create(session.caller.session_id, session.caller.tenant_id, session.dump())
        return session.caller.session_id

    @_as_tenant
    def send(self, who: Principal, agent_name: str, session_id: str, msg_id: str, text: str) -> dict:
        if not MSG_ID.match(msg_id or ""):
            raise BadRequest("msg_id must be 8-64 characters of A-Z a-z 0-9 _ -")
        if not isinstance(text, str):
            raise BadRequest("text must be a string")
        agent = self._agent(agent_name, who)
        text = scan(text)[0]                           # the journal holds no pasted credential either
        with self._tenant_slot(who.tenant_id):
            return self._send(agent, who, session_id, msg_id, text)

    @contextlib.contextmanager
    def _tenant_slot(self, tenant_id: str) -> Iterator[None]:
        with self._busy_lock:
            if self._running.get(tenant_id, 0) >= self.tenant_turns:
                raise RateLimited("tenant_turns", 1)
            self._running[tenant_id] = self._running.get(tenant_id, 0) + 1
        try:
            yield
        finally:
            with self._busy_lock:
                left = self._running[tenant_id] - 1
                if left:
                    self._running[tenant_id] = left
                else:
                    del self._running[tenant_id]     # nothing is kept for a tenant that is idle

    def _send(self, agent: Agent, who: Principal, session_id: str, msg_id: str, text: str) -> dict:
        version, session, run = self._open(agent, session_id, who)
        try:
            problem = agent.identity_problem(session, who)
            if problem:                                # role changed, revoked, expired: nothing is journaled
                agent.ask(session, text, who)          # records the refusal; changes no state
                raise Forbidden(problem)
            done = self.store.begin_turn(session_id, msg_id, run, text)
            if done is not None:
                return done
            # renew, not claim: a run that lost the session is never let back in, even after
            # the run that took over has finished and released it
            turn = agent.ask(session, text, who,
                             before_step=lambda: self.store.renew(session_id, run, self.lease_s, version),
                             once=self._once(agent, session, msg_id, run))
            meta = {"blocked_by": turn.blocked_by, "reasons": turn.reasons, "agent": agent.spec.name,
                    "tools": turn.tools_called, "steps": turn.steps}
            if turn.blocked_by == "unavailable":       # not committed: the same msg_id can be sent again
                return {"answer": turn.answer, **meta, "retry_after_s": 30, "deduplicated": False}
            new_version = self.store.commit_turn(session_id, msg_id, run, version, session.dump(),
                                                 turn.answer, meta)       # StaleWrite -> 409
            return {"answer": turn.answer, **meta, "version": new_version, "deduplicated": False}
        finally:
            self._release(session_id, run)

    @_as_tenant
    def hand_off(self, who: Principal, agent_name: str, session_id: str, msg_id: str, to: str) -> dict:
        """A session on agent `to`. Sending the same msg_id again returns the same session."""
        if not MSG_ID.match(msg_id or ""):
            raise BadRequest("msg_id must be 8-64 characters of A-Z a-z 0-9 _ -")
        agent = self._agent(agent_name, who)
        target = self._agent(to, who)                  # NotFound if this caller may not use the target
        # The new session's id follows from the request, so a resend finds the one already made.
        new_id = f"{who.tenant_id}.{uuid.uuid5(uuid.NAMESPACE_URL, f'{session_id}/{msg_id}/{target.spec.name}')}"
        made = {"session_id": new_id, "agent": target.spec.name}

        def resent() -> bool:
            """True if this hand-off was already made. No lease is taken, so a session that is
            busy answering can still be named; one that has expired, or is not this caller's,
            is not found."""
            if not self._exists(new_id):
                return False
            if self._owned(target, new_id, who)[1] is None:
                raise NotFound("session")
            return True

        if resent():                                   # nothing is checked or recorded a second time
            return made
        _, source, run = self._open(agent, session_id, who)
        try:
            if resent():                               # made while we waited for the source session
                return made
            try:
                new = self.platform.hand_off(source, target.spec.name, who)     # PermissionError -> 403
            except SpecError:
                raise BadRequest("a request cannot be handed to an agent it has already passed through") from None
            new.caller = dataclasses.replace(new.caller, session_id=new_id)
            self._create(new)
        finally:
            self._release(session_id, run)
        return made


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
