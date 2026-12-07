"""How the API gets a turn run: in its own process (inline) or by a worker (queue).

    inline   ChatService calls Worker.handle. One process does everything: dev, tests, a single box.
    queue    the API never runs a turn and never calls a model. It returns the committed answer if
             the message already has one; otherwise it enqueues {session_id, msg_id, tenant_id,
             text, principal} on the FIFO turn queue (group = session, dedup = tenant, session
             and msg_id together) and polls the session
             store for the commit, up to `wait_s`. If no commit arrives in time it returns
             "pending" (HTTP 202) and the client resends the same msg_id later, which is safe:
             the queue deduplicates by msg_id and the worker's journal returns a committed turn
             instead of running it again.

Queue mode is what the production design (docs/design.md section 11) assumes: API pods need only
`sqs:SendMessage` and read access to session items, and an API pod that dies mid-request loses
nothing, because the turn lives in the queue, not in the pod.
"""
from __future__ import annotations

import time
from collections.abc import Callable

from .security import LEEWAY_S, AuthError


class InlineDispatcher:
    mode = "inline"

    def __init__(self, worker, revocations=None, clock: Callable[[], float] = time.time):
        self.worker, self.revocations, self.clock = worker, revocations, clock

    def run(self, tenant_id: str, session_id: str, msg_id: str, text: str,
            principal: dict | None = None) -> dict:
        # The token was verified, and checked against the revocation list, by the caller a
        # moment ago (service.py), so the access it names is current.
        access = None if principal is None else {k: principal.get(k) for k in ("role", "groups", "scopes")}
        return self.worker.handle(session_id, msg_id, text, principal=access,
                                  allowed=self._allowed(tenant_id, principal))

    def _allowed(self, tenant_id: str, principal: dict | None) -> Callable[[], str] | None:
        """As a queue worker does (queue.py): a token that is revoked or runs out while the
        turn runs stops it. The token is good for as long as the API would still accept it
        (its `exp` plus the clock leeway), and the turn for no longer."""
        if principal is None:
            return None
        claims = {"jti": principal.get("jti"), "sub": principal.get("subject"), "tenant_id": tenant_id,
                  "iat": principal.get("iat")}
        exp = principal.get("exp")
        until = exp + LEEWAY_S if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp else None
        if self.revocations is None and until is None:
            return None

        def allowed() -> str:
            if until is not None and self.clock() > until:
                return "authorization_expired"
            if self.revocations is None:
                return ""
            try:
                self.revocations.check(claims, fresh=True)
            except AuthError:
                return "revoked"
            return ""
        return allowed


class QueueDispatcher:
    mode = "queue"

    def __init__(self, queue, store, wait_s: float = 25.0, poll_s: float = 0.2,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 run_within_s: float = 900.0, wall: Callable[[], float] = time.time):
        self.queue, self.store, self.wait_s, self.poll_s = queue, store, wait_s, poll_s
        self.sleep, self.clock = sleep, clock
        # A queued request may run for this long after it was accepted, and never past the
        # caller's token (its `exp` plus the clock leeway). Later than that, before it starts or
        # while it runs, the worker answers "sign in again" (queue.py).
        self.run_within_s, self.wall = run_within_s, wall

    def run(self, tenant_id: str, session_id: str, msg_id: str, text: str,
            principal: dict | None = None) -> dict:
        done = self.store.reply(session_id, msg_id)
        if done is not None:                       # a resend of a committed turn: answer at once
            return {**done, "deduplicated": True}
        body: dict = {"session_id": session_id, "msg_id": msg_id, "tenant_id": tenant_id, "text": text}
        if principal is not None:      # the caller's verified access; the worker never takes more than this
            body["principal"] = principal
            run_by = self.wall() + self.run_within_s
            exp = principal.get("exp") or 0        # good for as long as the API would accept it
            body["run_by"] = min(run_by, exp + LEEWAY_S) if exp else run_by
        self.queue.send(body)
        end = self.clock() + self.wait_s
        while self.clock() < end:
            self.sleep(self.poll_s)
            done = self.store.reply(session_id, msg_id)
            if done is not None:
                return {**done, "deduplicated": False}
        return {"pending": True, "msg_id": msg_id, "retry_after_s": 2,
                "answer": None, "note": "still working on it; resend the same msg_id to get the answer"}
