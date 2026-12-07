"""Agent kit: build another agent on the controls the support bot uses.

A team that wants its own agent writes two things, an AgentSpec and its Tools:

    lookup = Tool("get_alert", "Fetch one alert ...", schema, scope="alerts:read", handler=fetch)
    spec = AgentSpec("triage", "You triage security alerts ...", tools=(lookup,),
                     roles={"analyst": frozenset({"alerts:read"})})
    agent = Agent(spec, llm)
    session = agent.new_session(principal)
    turn = agent.ask(session, "what is alr_7H2K9QDM about?")

and gets, without writing any of it:

    identity      a session is bound to one verified Principal (tenant, subject, role, scopes);
                  every turn names its caller again, and a different person, tenant or role, a
                  wider scope set, a revoked token or user, or an expired session is refused
    least access  a role's scopes come from the spec; a token can narrow them, never widen them;
                  the model is shown only the tools the caller may use
    grants        every tool call needs a signed, short-lived grant for this tenant, session,
                  agent and scope (finbot/agent_identity.py). One agent's grant opens no other
                  agent's tools
    tenancy       a handler receives the Caller; the model cannot name a tenant
    arguments     checked against the tool's JSON schema before the handler runs
    writes        a tool that changes something runs only when an approver says yes
    data in       tool results are cut to the tool's field list, screened for planted
                  instructions, masked for card and personal data, size-capped and wrapped in
                  a per-turn delimiter
    data out      the answer is masked, and withheld if it repeats the instructions
    limits        steps and tool calls per turn, input size, history size, denials per session
    audit         one record per turn and one security event per refusal, without content

The turn pipeline of the support bot (evidence checks, typed memory, tickets) is not part of
the kit: it is specific to answering customers about financial records.
"""
from __future__ import annotations

import contextvars
import dataclasses
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import agent_evidence, auditlog
from .agent_identity import GrantDenied, GrantIssuer
from .dlp import scan
from .ports import LLMClient
from .sandbox import write_key, writing  # noqa: F401 - part of the kit: a write tool reads its key here
from .security import LEEWAY_S, Principal
from .security_gateway import SecurityEvents, _check_args, schema_problems
from .untrusted import SPOTLIGHT_RULE, USER_INPUT_CATEGORIES, ToolResultScreen, clean, leaks_prompt, screen_text

NAME = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
SCOPE = re.compile(r"^[a-z][a-z0-9_]{1,31}:(read|write)$")
ENVELOPE = {"found", "not_found", "error", "refused"}      # the statuses a tool result may carry
MAX_RESULT_CHARS = 20_000
MAX_CHAIN = 3                    # agents one request may pass through

REFUSED_INPUT = "I can't help with that request."
NO_ACCESS = "Your account has no access to this assistant."
SIGN_IN_AGAIN = "This session is no longer valid. Please sign in and start again."
LOCKED = "This session has been stopped after repeated refused requests. Please contact the platform team."
OVER_BUDGET = "I could not finish this within the limits for one request. Please ask a narrower question."
WITHHELD = "I can't share that."
NO_ANSWER = "I could not produce an answer for that."
NOT_CONFIRMED = "I can't answer that from the records I can read."
RECORDS_SAY = "I could not confirm an answer in my own words, so here is what the records say:\n"
REPAIR = ("Your draft was not sent. It states things that are not in this turn's tool results: {what}. Write "
          "the answer again using only what the tools returned. If the tools did not return something, say you "
          "do not have it.")
CHANGED_THEN_ENDED = ("A change was made, and then your sign-in ended. Please sign in again and check the record "
                      "before asking for the change again.")
PARTIAL = ("A change was made, but I could not finish my answer. Check the record before asking for the "
           "change again.")
RULES = (
    "- Use only the tools you are given. State facts only from tool results in this conversation.\n"
    "- If a tool returns not_found, refused or error, say so plainly; do not guess.\n"
    "- You cannot change anything unless a tool for it exists and its result says it was done.\n"
    + SPOTLIGHT_RULE)


class SpecError(ValueError):
    """The agent's definition is unsafe or inconsistent. Raised when it is built, not at run time."""


@dataclass(frozen=True)
class Caller:
    """Who a tool runs for. Built by the kit from the verified session, never from model output."""
    tenant_id: str
    subject: str
    role: str
    session_id: str
    agent: str
    scopes: frozenset[str]
    via: tuple[str, ...] = ()          # agents this request passed through before this one
    token_scopes: tuple[str, ...] = () # what the caller's token carried, kept so that another agent
    token_id: str = ""                 # asked on their behalf sees the same person, no wider
    token_expires: float = 0.0         # and for no longer: when that token ends (0: not known)

    def principal(self) -> Principal:
        return Principal(self.subject, self.tenant_id, self.role, scopes=self.token_scopes,
                         token_id=self.token_id, expires_at=self.token_expires)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    scope: str                                   # "<resource>:read" or "<resource>:write"
    handler: Callable[[Caller, dict], dict]      # returns {"status": ..., "source": ..., "data": ...}
    fields: frozenset[str] | None = None         # allow-list for a dict result; None keeps every field
    # Fields of the result that a third party writes (a file name, a free-text comment). The model
    # still sees them, screened. They are not evidence: an answer cannot rest a fact on them.
    untrusted: frozenset[str] = frozenset()
    # The field that identifies one record of the result ("alert_id"). With it, a sentence that
    # names a record is checked against that record, not against everything read this turn.
    key: str = ""
    link: bool = False                           # asks another agent (set by Platform.link, not by a spec)
    # For a write tool: ask the system that makes the change what became of the write with this
    # key (see write_key). Returns "succeeded", "failed", or None if it has no record of it.
    # With it, a write whose outcome was lost (a pod died mid-call) is settled, not left unknown.
    outcome: Callable[[Caller, str], str | None] | None = None

    @property
    def writes(self) -> bool:
        return self.scope.endswith(":write")

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema,
                "strict": True}


@dataclass(frozen=True)
class AgentSpec:
    name: str
    instructions: str
    tools: tuple[Tool, ...]
    roles: Mapping[str, frozenset[str]]          # role -> scopes; a role not listed gets nothing
    max_steps: int = 6                           # model calls per turn
    max_calls: int = 12                          # tool calls per turn
    max_input_chars: int = 4000
    max_history_chars: int = 60_000
    max_denials: int = 5                         # refused tool calls before the session is stopped
    idle_s: float = 1800                         # a session unused this long is over
    lifetime_s: float = 8 * 3600                 # and it never outlives this, however busy
    # Fields with a fixed set of values, e.g. {"severity": {"low", "high"}}. A value word in an
    # answer must then be that field's value in a record read this turn (finbot/agent_evidence.py).
    vocabulary: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Every answer is checked against the turn's tool results. Turn it off only for an agent whose
    # answers state no facts (one that only chats, or only files requests).
    check_answers: bool = True

    def __post_init__(self) -> None:
        problems: list[str] = []
        if not NAME.match(self.name):
            problems.append(f"agent name {self.name!r} must match {NAME.pattern}")
        if not self.instructions.strip():
            problems.append("instructions are empty")
        if not self.tools:
            problems.append("an agent needs at least one tool")
        seen: set[str] = set()
        for t in self.tools:
            if not NAME.match(t.name):
                problems.append(f"tool name {t.name!r} must match {NAME.pattern}")
            if t.name in seen:
                problems.append(f"tool {t.name} is declared twice")
            seen.add(t.name)
            if not SCOPE.match(t.scope):
                problems.append(f"tool {t.name}: scope {t.scope!r} must be '<resource>:read' or ':write'")
            s = t.input_schema
            if s.get("type") != "object" or s.get("additionalProperties") is not False:
                problems.append(f"tool {t.name}: input_schema must be an object with additionalProperties false")
            problems += [f"tool {t.name}: {p}" for p in schema_problems(s)]
            if any(k in s.get("properties", {}) for k in ("tenant_id", "tenant", "subject", "role", "scopes")):
                problems.append(f"tool {t.name}: identity comes from the Caller, not from an argument")
        declared = {t.scope for t in self.tools}
        for role, scopes in self.roles.items():
            unknown = sorted(set(scopes) - declared)
            if unknown:
                problems.append(f"role {role}: scopes {unknown} belong to no tool (wildcards are not accepted)")
        if not self.roles:
            problems.append("no role may use this agent")
        if any(t.link for t in self.tools) and not all(t.name.startswith("ask_") and not t.writes
                                                       for t in self.tools if t.link):
            problems.append("only Platform.link may mark a tool as a link")
        if any(not f or not vs or any(not isinstance(v, str) or not v.strip() for v in vs)
               for f, vs in self.vocabulary.items()):
            problems.append("vocabulary needs a field name and at least one non-empty word per field")
        if min(self.max_steps, self.max_calls, self.max_input_chars, self.max_denials, self.idle_s,
               self.lifetime_s) < 1:
            problems.append("limits must be at least 1")
        if problems:
            raise SpecError("; ".join(problems))

    @property
    def ceiling(self) -> frozenset[str]:
        return frozenset(t.scope for t in self.tools)

    @property
    def audience(self) -> str:
        return f"{self.name}-tools"

    def scopes_for(self, role: str, token_scopes: Iterable[str] | None) -> frozenset[str]:
        """The role's scopes, cut to the token's when it carries any. Held by name only."""
        allowed = frozenset(self.roles.get(role, frozenset())) & self.ceiling
        return allowed & frozenset(token_scopes) if token_scopes else allowed


@dataclass
class AgentSession:
    caller: Caller
    history: list = field(default_factory=list)
    denials: int = 0
    turns: int = 0
    created: float = 0.0
    last_used: float = 0.0

    def dump(self) -> dict:
        """Plain JSON for the session store. The history already holds only masked, screened text."""
        c = self.caller
        return {"kind": "agentkit", "agent": c.agent, "history": self.history, "denials": self.denials,
                "turns": self.turns, "created": self.created, "last_used": self.last_used,
                "caller": {"tenant_id": c.tenant_id, "subject": c.subject, "role": c.role,
                           "session_id": c.session_id, "scopes": sorted(c.scopes), "via": list(c.via),
                           "token_scopes": list(c.token_scopes), "token_id": c.token_id,
                           "token_expires": c.token_expires}}

    @staticmethod
    def load(d: dict) -> AgentSession:
        c = d["caller"]
        caller = Caller(c["tenant_id"], c["subject"], c["role"], c["session_id"], d["agent"],
                        frozenset(c["scopes"]), tuple(c["via"]), tuple(c["token_scopes"]), c["token_id"],
                        float(c.get("token_expires", 0.0)))
        return AgentSession(caller, d["history"], d["denials"], d["turns"], d["created"], d["last_used"])


# (tool, n, args, run) -> the tool's result; n counts the write calls the model has asked for this turn
Once = Callable[[str, int, dict, Callable[[], Any]], Any]


class Interrupted(Exception):
    """The caller's `before_step` or `once` stopped the turn (the session's lease was lost, for
    example). Raised `from` the reason; the turn is undone and the reason is raised to the caller."""


@dataclass
class AgentTurn:
    answer: str
    blocked_by: str | None = None
    reasons: list[str] = field(default_factory=list)
    tools_called: list[dict] = field(default_factory=list)   # {"name", "status"}; no arguments, no data
    steps: int = 0
    changed: bool = False              # a write tool ran this turn: the turn must not be run again
    evidence: list[dict] = field(default_factory=list)       # this turn's tool calls, for the answer check
    asked: str = ""                    # the person's message, masked: ids in it may be repeated


def _block(b: Any, key: str, default: Any = None) -> Any:
    return b.get(key, default) if isinstance(b, dict) else getattr(b, key, default)


def _chars(history: list) -> int:
    return len(json.dumps(history, default=str))


@dataclass
class RequestBudget:
    """What one request may use in all, however many agents it passes through. Each agent has
    its own limits per turn (AgentSpec.max_steps, max_calls); without this, a request that asks
    another agent, which asks a third, gets every one of those budgets on top of each other.
    The first agent a request reaches makes the budget; an agent asked on the way draws on it."""
    steps: int                                   # model calls left
    calls: int                                   # tool calls left
    ends: float                                  # when the request must be over
    hold: Callable[[], None] | None = None       # the first agent's `before_step`, kept by them all

    def step(self, now: float) -> str:
        """Take one model call: "" if there is one, else why not."""
        if now > self.ends:
            return "request_deadline"
        if self.steps < 1:
            return "request_steps"
        self.steps -= 1
        return ""

    def call(self, now: float) -> bool:
        if now > self.ends or self.calls < 1:
            return False
        self.calls -= 1
        return True


_REQUEST: contextvars.ContextVar[RequestBudget | None] = contextvars.ContextVar("finbot_request", default=None)


class Agent:
    """Runs one AgentSpec. `approver(caller, tool, args)` decides write calls: only `True` lets
    one run. Anything else holds it, and a string is given back as a reference (a ticket id) the
    person can quote; finbot/approvals.py is an approver that lasts. Without one every write is
    refused. `events` and `audit_path` share the support bot's audit streams."""

    def __init__(self, spec: AgentSpec, llm: LLMClient, *, grants: GrantIssuer | None = None,
                 events: SecurityEvents | None = None, screen: ToolResultScreen | None = None,
                 approver: Callable[[Caller, str, dict], bool | str] | None = None, audit_path: str | None = None,
                 revoked: Callable[[Principal], bool] | None = None, clock: Callable[[], float] = time.time,
                 request_steps: int = 12, request_calls: int = 24, request_s: float = 300):
        """`request_steps`, `request_calls`, `request_s`: model calls, tool calls and seconds
        for one whole request that starts at this agent, shared with every agent it asks.
        `revoked(principal)` is asked at the start of every turn, before every tool call and
        before any answer is returned
        and is yours to supply (for example a lookup of the token id and the user in the
        revocation list the API uses); if it cannot answer, the call is refused."""
        self.spec, self.llm, self.clock = spec, llm, clock
        self.grants = grants or GrantIssuer(clock=clock)
        self.events = events or SecurityEvents(audit_path, clock=clock)
        self.screen = screen or ToolResultScreen()
        self.approver, self.audit_path, self.revoked = approver, audit_path, revoked
        if min(request_steps, request_calls, request_s) < 1:
            raise SpecError("request limits must be at least 1")
        self.request = (request_steps, request_calls, request_s)
        self.tools = {t.name: t for t in spec.tools}
        self.system = f"{spec.instructions.strip()}\n\nRules:\n{RULES}"

    # ------------------------------------------------------------------ sessions

    def new_session(self, who: Principal, via: tuple[str, ...] = ()) -> AgentSession:
        """A session for one verified caller. `via` names the agents that handed the request on."""
        scopes = self.spec.scopes_for(who.role, who.scopes or None)
        if not who.tenant_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", who.tenant_id):
            raise ValueError("a session needs a verified tenant")
        if not who.subject or not who.subject.strip():
            raise ValueError("a session needs a named caller: no anonymous or shared identity")
        now = self.clock()
        return AgentSession(Caller(who.tenant_id, who.subject, who.role, f"{who.tenant_id}.{uuid.uuid4()}",
                                   self.spec.name, scopes, tuple(via), tuple(who.scopes), who.token_id,
                                   who.expires_at),
                            created=now, last_used=now)

    def identity_problem(self, session: AgentSession, who: Principal) -> str | None:
        """Why this caller may not continue this session, or None. The session was opened by one
        person with one role; the token presented now must still be that person, may not carry
        more than the session was opened with, and must not have ended or been revoked since."""
        c, now = session.caller, self.clock()
        if (who.tenant_id, who.subject) != (c.tenant_id, c.subject):
            return "another_caller"
        if who.role != c.role:
            return "role_changed"
        if not self.spec.scopes_for(who.role, who.scopes or None) >= c.scopes:
            return "scopes_narrowed"           # the new token allows less: start a session under it
        if now - session.last_used > self.spec.idle_s or now - session.created > self.spec.lifetime_s:
            return "session_expired"
        return self._ended(who) or None

    def _ended(self, who: Principal) -> str:
        """Why this caller's access is over now ("" if it is not): the token they came with has
        run out, or it or they were revoked. Asked at the start of a turn and again before each
        model round, each tool call and the answer, because a turn can outlast a token."""
        if who.expires_at and self.clock() > who.expires_at + LEEWAY_S:
            return "token_expired"
        if self.revoked is None:
            return ""
        try:
            return "revoked" if self.revoked(who) else ""
        except Exception:  # noqa: BLE001 - cannot tell: treat as revoked (fail closed)
            return "revoked"

    def visible_tools(self, caller: Caller) -> list[dict]:
        return [t.schema() for t in self.spec.tools if t.scope in caller.scopes]

    # ------------------------------------------------------------------ one turn

    def ask(self, session: AgentSession, user_text: str, who: Principal,
            before_step: Callable[[], None] | None = None, once: Once | None = None) -> AgentTurn:
        """One turn. `who` is the caller verified for THIS request, not remembered from the first.
        `before_step` runs before each model call; whatever it raises ends the turn and is raised
        here with the turn undone. A service uses it to keep its hold on a stored session.
        It also runs right before a write tool call.
        `once(tool, n, args, run)` wraps every write tool call (`n`: the n-th the model asked for
        in this turn, which a rerun may ask in another order): it calls `run()` or answers from an
        earlier run of the same request, so a request that is run again cannot repeat a change."""
        t0, caller = self.clock(), session.caller
        problem = self.identity_problem(session, who)
        if problem:
            self._event(caller, "authz", "high", "deny", [problem])
            turn = AgentTurn(SIGN_IN_AGAIN, "identity", [problem])
        else:
            # What the caller's token carries NOW. A tool that passes the request to another agent
            # speaks for this person as they are in this request, not as they were when the session
            # was opened: a token narrowed since then is narrow there too.
            session.caller = dataclasses.replace(caller, token_scopes=tuple(who.scopes), token_id=who.token_id,
                                                 token_expires=who.expires_at)
            budget = _REQUEST.get()
            started = None
            if budget is None:                         # this agent is where the request came in
                steps, calls, seconds = self.request
                started = _REQUEST.set(RequestBudget(steps, calls, t0 + seconds, before_step))
            try:
                turn = self._ask(session, user_text, who, before_step, once)
            finally:
                if started is not None:
                    _REQUEST.reset(started)
            session.last_used = self.clock()
        session.turns += 1
        auditlog.write(self.audit_path, "agent_turn", {
            "ts": t0, "agent": self.spec.name, "tenant": caller.tenant_id, "session": caller.session_id,
            "subject": caller.subject, "role": caller.role, "via": list(caller.via),
            "blocked_by": turn.blocked_by, "reasons": turn.reasons, "steps": turn.steps,
            "tools": turn.tools_called, "ms": int((self.clock() - t0) * 1000)})
        return turn

    def _ask(self, session: AgentSession, user_text: str, who: Principal,
             before_step: Callable[[], None] | None = None, once: Once | None = None) -> AgentTurn:
        caller = session.caller
        if session.denials >= self.spec.max_denials:
            return AgentTurn(LOCKED, "locked", ["denials"])
        if not caller.scopes:
            self._event(caller, "authz", "medium", "deny", ["no_scopes"])
            return AgentTurn(NO_ACCESS, "no_access", ["no_scopes"])
        if not isinstance(user_text, str) or not user_text.strip():
            return AgentTurn(REFUSED_INPUT, "input", ["empty"])
        if len(user_text) > self.spec.max_input_chars:
            return AgentTurn(REFUSED_INPUT, "input", ["too_long"])
        # Card data, bank details and credentials (a pasted token or private key) are masked
        # before the model, the history or a tool sees the text.
        text, found = scan(clean(user_text))
        secrets = sorted(k.split(":", 1)[1] for k in found.as_dict() if k.startswith("secret:"))
        if secrets:
            self._event(caller, "dlp", "medium", "mask", secrets)
        flagged = screen_text(text, USER_INPUT_CATEGORIES)
        if flagged:
            self._event(caller, "prompt_attack", "medium", "block", flagged)
            return AgentTurn(REFUSED_INPUT, "input_guard", flagged)

        tools = self.visible_tools(caller)
        nonce = ToolResultScreen.new_nonce()
        self._trim(session)
        before = len(session.history)                  # after trimming: this is where the turn starts
        session.history.append({"role": "user", "content": text})
        turn = AgentTurn("", asked=text)
        try:
            return self._loop(session, turn, tools, nonce, who, before_step, once)
        except Interrupted as stop:
            del session.history[before:]
            raise stop.__cause__ from None  # type: ignore[misc]
        except Exception as e:  # noqa: BLE001 - the model or a dependency failed: undo the turn
            del session.history[before:]
            if turn.changed:
                # A change was already made. Undoing the turn would let a resend make it again, so
                # the turn is kept, with a fixed answer in place of the one that was never written.
                session.history += [{"role": "user", "content": text}, {"role": "assistant", "content": PARTIAL}]
                turn.answer, turn.blocked_by, turn.reasons = PARTIAL, "partial", [type(e).__name__]
                return turn
            return AgentTurn("The assistant is unavailable right now. Please try again shortly.", "unavailable",
                             [type(e).__name__], turn.tools_called, turn.steps)

    def _loop(self, session: AgentSession, turn: AgentTurn, tools: list[dict], nonce: str,
              who: Principal, before_step: Callable[[], None] | None = None,
              once: Once | None = None) -> AgentTurn:
        caller, writes = session.caller, 0
        request = _REQUEST.get() or RequestBudget(self.request[0], self.request[1], self.clock() + self.request[2])
        if before_step is None:                        # asked by another agent: keep the first one's hold
            before_step = request.hold
        start = len(session.history) - 1               # this turn's question
        draft_at: int | None = None                    # where a refused draft sits in the history

        def hold() -> None:
            if before_step is not None:
                try:
                    before_step()
                except Exception as e:
                    raise Interrupted from e

        def drop_draft() -> None:
            if draft_at is not None:
                del session.history[draft_at:draft_at + 2]

        def ended_now(why: str) -> AgentTurn:
            """Access ended during the turn (`why`: revoked, or the token ran out). Nothing read
            so far is kept or returned: the turn's own messages are replaced by the question and
            a fixed reply. If the turn had already made a change, the reply and the record of the
            turn say so: asking again after signing in would otherwise make it twice."""
            self._event(caller, "authz", "high", "deny", [why])
            reply = CHANGED_THEN_ENDED if turn.changed else SIGN_IN_AGAIN
            del session.history[start:]
            session.history += [{"role": "user", "content": turn.asked}, {"role": "assistant", "content": reply}]
            turn.answer, turn.blocked_by, turn.reasons = reply, "identity", [why]
            return turn

        over = "max_steps"
        for _ in range(self.spec.max_steps):
            if why := request.step(self.clock()):      # the whole request's budget, not only this agent's
                over = why
                break
            hold()
            turn.steps += 1
            resp = self.llm.create(self.system, session.history, tools)
            blocks = list(_block(resp, "content", []) or [])
            calls = [b for b in blocks if _block(b, "type") == "tool_use"]
            if not calls:
                answer = "".join(_block(b, "text", "") or "" for b in blocks if _block(b, "type") == "text").strip()
                if why := self._ended(who):
                    # Nothing is released to a caller whose access ended while the answer was
                    # written: not this turn's records, and not what earlier turns left in the session.
                    return ended_now(why)
                unsupported = self._unsupported(turn, answer)
                if unsupported and draft_at is None and turn.steps < self.spec.max_steps:
                    # One guided repair. The draft and this note are removed again below: neither
                    # is part of the conversation that is kept.
                    self._event(caller, "answer_check", "low", "repair", unsupported)
                    draft_at = len(session.history)
                    session.history += [{"role": "assistant", "content": scan(answer)[0]},
                                        {"role": "user", "content": REPAIR.format(
                                            what=", ".join(r.split(":", 1)[-1][:60] for r in unsupported[:8]))}]
                    continue
                drop_draft()
                if unsupported:
                    return self._fall_back(session, turn, unsupported)
                return self._finish(session, turn, answer)
            session.history.append({"role": "assistant", "content": [self._plain(b) for b in blocks]})
            results = []
            # Access is checked again for each round of tool calls: a token or user revoked while
            # the model was thinking gets no further call, and a grant never outlives one round.
            if why := self._ended(who):
                return ended_now(why)
            grant = self.grants.mint(caller.subject, caller.tenant_id, caller.session_id, caller.scopes,
                                     actor=self.spec.name, audience=self.spec.audience, exact=True,
                                     via=caller.via,
                                     not_after=who.expires_at + LEEWAY_S if who.expires_at else 0)
            for n, c in enumerate(calls):
                if n and (why := self._ended(who)):  # ended by, or during, an earlier call of this round
                    return ended_now(why)
                if len(turn.tools_called) >= self.spec.max_calls or not request.call(self.clock()):
                    env = {"status": "refused", "source": "platform", "data": None, "note": "tool call limit reached"}
                else:
                    name = str(_block(c, "name", ""))
                    if name in self.tools and self.tools[name].writes:
                        hold()                       # still ours, right before a change
                        writes += 1
                    env = self._call(session, grant, name, _block(c, "input", None), once, writes,
                                     lambda: self._ended(who), hold)
                    # "refused" is the only status that says the handler changed nothing
                    turn.changed |= bool(name in self.tools and self.tools[name].writes and env["status"] != "refused")
                    turn.tools_called.append({"name": name[:40], "status": env["status"]})
                    if why := self._ended(who):      # it ended while the tool, or its approval, ran
                        return ended_now(why)
                    tool = self.tools.get(name)
                    carried: Any = env.pop("_evidence", None)
                    turn.evidence += agent_evidence.entry(name, _block(c, "input", None), env, carried,
                                                          bool(tool and tool.link),
                                                          tool.untrusted if tool else frozenset(),
                                                          tool.key if tool else "")
                results.append({"type": "tool_result", "tool_use_id": _block(c, "id", ""),
                                "content": ToolResultScreen.wrap(env, nonce)})
            session.history.append({"role": "user", "content": results})
            if session.denials >= self.spec.max_denials:
                self._event(caller, "session_locked", "high", "block", ["denials"])
                drop_draft()
                turn.answer, turn.blocked_by, turn.reasons = LOCKED, "locked", ["denials"]
                session.history.append({"role": "assistant", "content": LOCKED})
                return turn
        drop_draft()
        if over != "max_steps":
            self._event(caller, "request_budget", "medium", "block", [over])
        turn.answer, turn.blocked_by, turn.reasons = OVER_BUDGET, "budget", [over]
        session.history.append({"role": "assistant", "content": OVER_BUDGET})
        return turn

    def _unsupported(self, turn: AgentTurn, answer: str) -> list[str]:
        """What the answer states that this turn's tool results do not support, or []."""
        if not self.spec.check_answers or not answer:
            return []
        known = {self.spec.name, *self.tools, *(t.name[4:] for t in self.tools.values() if t.link)}
        return agent_evidence.check(scan(answer)[0], turn.evidence, turn.asked, known, self.spec.vocabulary)

    def _fall_back(self, session: AgentSession, turn: AgentTurn, unsupported: list[str]) -> AgentTurn:
        """The answer failed the check twice. Code states the records; with none, it says so."""
        self._event(session.caller, "answer_check", "medium", "block", unsupported)
        stated = agent_evidence.state_records(
            [c for c in turn.evidence if c["name"] in self.tools and not self.tools[c["name"]].link])
        turn.answer = scan(RECORDS_SAY + stated)[0] if stated else NOT_CONFIRMED
        turn.blocked_by, turn.reasons = "evidence", unsupported[:12]
        session.history.append({"role": "assistant", "content": turn.answer})
        return turn

    def _finish(self, session: AgentSession, turn: AgentTurn, answer: str) -> AgentTurn:
        masked, report = scan(answer)
        if not answer:
            turn.answer, turn.blocked_by = NO_ANSWER, "empty"
        elif leaks_prompt(answer, self.system):
            self._event(session.caller, "prompt_leak", "high", "block", ["system_prompt"])
            turn.answer, turn.blocked_by, turn.reasons = WITHHELD, "output_guard", ["system_prompt"]
        else:
            turn.answer = masked
            if report.as_dict():
                turn.reasons = sorted(f"masked:{k}" for k in report.as_dict())
                self._event(session.caller, "egress_leak", "high", "mask", report.as_dict())
        session.history.append({"role": "assistant", "content": turn.answer})
        return turn

    # ------------------------------------------------------------------ one tool call

    def _call(self, session: AgentSession, grant: str, name: str, args: Any, once: Once | None = None,
              n: int = 0, ended: Callable[[], str] | None = None,
              hold: Callable[[], None] | None = None) -> dict:
        """Run one tool call for this session, or refuse it. Never raises; never returns content
        the screens have not seen."""
        caller, tool = session.caller, self.tools.get(name)

        def deny(reason: str, event: str = "authz") -> dict:
            session.denials += 1
            self._event(caller, event, "medium", "deny", [reason], resource=name[:40])
            return {"status": "refused", "source": "platform", "data": None, "note": "not permitted"}

        if tool is None or tool.scope not in caller.scopes:      # unknown, or not shown to this caller
            return deny("tool_not_available")
        if not isinstance(args, dict):
            return deny("invalid_arguments", "invalid_arguments")
        bad = _check_args(tool.input_schema, args)
        if bad:
            return deny(bad[0].split(":", 1)[0], "invalid_arguments")
        try:
            self.grants.verify(grant, tool=name, tenant_id=caller.tenant_id, session_id=caller.session_id,
                               needed=tool.scope, actor=self.spec.name, audience=self.spec.audience, exact=True)
        except GrantDenied:
            return deny("grant")
        held: list[dict] = []

        def approve() -> dict | None:
            """None if a person has approved this exact call; else the refusal to give the model."""
            try:
                answer = self.approver(caller, name, dict(args)) if self.approver else False
            except Exception:  # noqa: BLE001 - an approver that fails has not approved
                answer = False
            if answer is True:
                return None
            ref = f" (reference {answer[:40]})" if isinstance(answer, str) and answer else ""
            if not ref:
                session.denials += 1                   # waiting on a ticket is not a strike; a flat no is
            self._event(caller, "held_for_approval", "low" if ref else "medium", "deny", ["not_approved"],
                        resource=name)
            held.append({"status": "refused", "source": "platform", "data": None,
                         "note": f"this change needs a person's approval and was not made{ref}"})
            return held[0]

        def run() -> Any:
            # Approval is asked for only when the call is about to be made: a call that `once`
            # answers from an earlier run needs no second approval.
            if tool.writes and (refusal := approve()) is not None:
                return refusal
            # An approval can take as long as a person takes. If the caller's access ended while
            # it was waited for, the change is not made (the turn then ends, see _loop).
            if tool.writes and ended is not None and ended():
                held.append({"status": "refused", "source": "platform", "data": None, "note": "not permitted"})
                return held[0]
            # Nor if another run took the session meanwhile: the lease was last checked before
            # the approval was asked for. This raises Interrupted and the turn stops.
            if tool.writes and hold is not None:
                hold()
            # A handler that sends the call elsewhere (finbot/tool_runner.py) takes the grant too,
            # so the far side can check it for itself.
            if getattr(tool.handler, "wants_grant", False):
                return tool.handler(caller, dict(args), grant)     # type: ignore[call-arg]
            return tool.handler(caller, dict(args))

        try:
            env = once(name, n, dict(args), run) if once is not None and tool.writes else run()
        except Interrupted:
            raise                                      # the session was lost: stop, do not carry on
        except Exception as e:  # noqa: BLE001 - a tool's failure is a result, not a crash; no internals leak
            self._event(caller, "tool_error", "low", "error", [type(e).__name__], resource=name)
            return {"status": "error", "source": name, "data": None, "note": "the tool failed; nothing is known"}
        if held and env is held[0]:
            return env                                 # the platform's own refusal, note and all
        out = self._clean_result(caller, tool, env)
        if tool.link and out["status"] == "found" and isinstance(env, dict) and isinstance(env.get("evidence"), list):
            out["_evidence"] = env["evidence"]         # for the answer check only; removed before the model sees it
        return out

    def _clean_result(self, caller: Caller, tool: Tool, env: Any) -> dict:
        if not isinstance(env, dict) or env.get("status") not in ENVELOPE:
            self._event(caller, "tool_error", "low", "error", ["bad_envelope"], resource=tool.name)
            return {"status": "error", "source": tool.name, "data": None, "note": "the tool returned no usable result"}
        out = {"status": env["status"], "source": str(env.get("source") or tool.name)[:80], "data": env.get("data")}
        if out["status"] != "found":
            out["data"] = None                       # a miss or a refusal carries no payload
            return out
        try:
            out = json.loads(json.dumps(out))        # plain JSON only: no objects, no callables
        except (TypeError, ValueError):
            return {"status": "error", "source": tool.name, "data": None, "note": "the tool returned no usable result"}
        if tool.fields is not None:
            data = out["data"]
            rows = data if isinstance(data, list) else [data]
            kept = [{k: v for k, v in r.items() if k in tool.fields} for r in rows if isinstance(r, dict)]
            out["data"] = kept if isinstance(data, list) else (kept[0] if kept else None)
        out = self.screen.sanitize(tool.name, out)
        if out.get("screened"):
            self._event(caller, "injection_in_tool_result", "medium", "sanitize", ["screened"], resource=tool.name)
        out, report = scan(out)
        if report.as_dict():
            self._event(caller, "egress_leak", "medium", "mask", report.as_dict(), resource=tool.name)
        if len(json.dumps(out)) > MAX_RESULT_CHARS:
            return {"status": "error", "source": tool.name, "data": None,
                    "note": "the result was too large to use; ask for less"}
        return out

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _plain(b: Any) -> dict:
        if _block(b, "type") == "tool_use":
            args = _block(b, "input", {})
            return {"type": "tool_use", "id": _block(b, "id", ""), "name": str(_block(b, "name", "")),
                    "input": args if isinstance(args, dict) else {}}
        return {"type": "text", "text": scan(str(_block(b, "text", "") or ""))[0]}

    def _trim(self, session: AgentSession) -> None:
        """Drop the oldest whole turns until the history fits. A turn starts at a user text."""
        while session.history and _chars(session.history) > self.spec.max_history_chars:
            starts = [i for i, m in enumerate(session.history)
                      if m["role"] == "user" and isinstance(m["content"], str)]
            if len(starts) < 2:
                session.history.clear()
                return
            del session.history[:starts[1]]

    def _event(self, caller: Caller, event: str, severity: str, decision: str, reasons: Iterable[str],
               resource: str = "") -> None:
        self.events.emit(event, severity, tenant=caller.tenant_id, session_id=caller.session_id,
                         subject=caller.subject, resource=resource, decision=decision, reasons=reasons,
                         agent=self.spec.name)


# ---------------------------------------------------------------------- several agents

class Platform:
    """The agents one deployment runs, sharing one grant issuer and one event stream. A hand-off
    from one agent to another keeps the user's identity and can only narrow what is allowed."""

    def __init__(self, grants: GrantIssuer | None = None, events: SecurityEvents | None = None,
                 audit_path: str | None = None, revoked: Callable[[Principal], bool] | None = None,
                 clock: Callable[[], float] = time.time):
        self.grants = grants or GrantIssuer(clock=clock)
        self.events = events or SecurityEvents(audit_path, clock=clock)
        self.audit_path, self.revoked, self.clock = audit_path, revoked, clock
        self.agents: dict[str, Agent] = {}

    def register(self, spec: AgentSpec, llm: LLMClient, **kw: Any) -> Agent:
        if spec.name in self.agents:
            raise SpecError(f"agent {spec.name} is already registered")
        taken = {t.name: a for a, ag in self.agents.items() for t in ag.spec.tools}
        clash = sorted(t.name for t in spec.tools if t.name in taken)
        if clash:
            raise SpecError(f"tool name(s) {clash} already belong to another agent")
        agent = Agent(spec, llm, grants=self.grants, events=self.events, audit_path=self.audit_path,
                      revoked=self.revoked, clock=self.clock, **kw)
        self.agents[spec.name] = agent
        return agent

    def link(self, source: str, target: str, roles: Iterable[str], max_question_chars: int = 500) -> None:
        """Let agent `source` ask agent `target` a question while it works, for callers in `roles`.
        The source gets a tool `ask_<target>` under the scope `<target>:read`. The question runs on
        the target as the same person, under the target's own role table, with the chain of agents
        in the grant, and with the target's read scopes only: a question never changes anything on
        the target. The reply comes back as tool data, screened like any other. A chain cannot
        revisit an agent, so two linked agents cannot call each other in a loop."""
        src, dst = self.agents[source], self.agents[target]
        if source == target:
            raise SpecError("an agent cannot be linked to itself")
        scope, name = f"{target}:read", f"ask_{target}"

        def ask(caller: Caller, args: dict) -> dict:
            if (target == caller.agent or target in caller.via or len(caller.via) >= MAX_CHAIN
                    or len(args["question"]) > max_question_chars):
                return {"status": "refused", "source": target}
            who = caller.principal()
            asked = dst.new_session(who, via=(caller.agent, *caller.via))
            # A question is a read. Whatever the person may change on the target, an agent asking
            # on their behalf may not: text in a tool result could otherwise steer a change there.
            asked.caller = dataclasses.replace(asked.caller, scopes=frozenset(
                s for s in asked.caller.scopes if s.endswith(":read")))
            try:
                turn = dst.ask(asked, args["question"], who)
            except Exception as e:                 # the first agent's hold on the session was lost
                raise Interrupted from e
            if turn.blocked_by in ("no_access", "identity", "locked"):
                return {"status": "refused", "source": target}
            if turn.blocked_by:
                return {"status": "error", "source": target}
            sentences = [p.strip() for p in re.split(r"(?<=[.!?])\s+", turn.answer) if p.strip()]
            # The answer goes to the asking model as data. The records behind it go to the asking
            # agent's answer check, so what is repeated from this answer is checked against records.
            return {"status": "found", "source": target, "data": {"agent": target, "answer": sentences},
                    "evidence": [c for c in turn.evidence if c["result"].get("status") == "found"]}

        tool = Tool(name, f"Ask the {target} agent a question. {dst.spec.instructions.split('.')[0]}.",
                    {"type": "object", "additionalProperties": False, "required": ["question"],
                     "properties": {"question": {"type": "string", "maxLength": max_question_chars}}},
                    scope, ask, link=True)
        unknown = sorted(set(roles) - set(src.spec.roles))
        if unknown:
            raise SpecError(f"role(s) {unknown} do not exist on agent {source}")
        new_roles = {r: (frozenset({*s, scope}) if r in set(roles) else s) for r, s in src.spec.roles.items()}
        src.spec = dataclasses.replace(src.spec, tools=(*src.spec.tools, tool), roles=new_roles)
        src.tools[name] = tool

    def hand_off(self, source: AgentSession, to: str, who: Principal) -> AgentSession:
        """A session on agent `to` for the same person. It gets what that person's role allows on
        the target agent and nothing more; the chain of agents is recorded in the grant."""
        if to not in self.agents:
            raise KeyError(to)
        if to == source.caller.agent or to in source.caller.via:
            raise SpecError("an agent cannot hand a request back into its own chain")
        if len(source.caller.via) >= MAX_CHAIN:
            raise SpecError(f"a request can pass through at most {MAX_CHAIN + 1} agents")
        if (who.tenant_id, who.subject, who.role) != (source.caller.tenant_id, source.caller.subject,
                                                      source.caller.role):
            raise PermissionError("a hand-off keeps the same person, tenant and role")
        if self.agents[source.caller.agent].identity_problem(source, who):
            raise PermissionError("the source session is no longer valid for this caller")
        return self.agents[to].new_session(who, via=(source.caller.agent, *source.caller.via))
