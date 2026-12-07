"""Queue worker: run Workers behind a durable queue (SQS in production).

    API (ChatService) --enqueue--> SQS --receive--> QueueConsumer -> Worker.handle
                                                          |
                         answer committed -> ack; client polls / gets a push

Delivery is at-least-once, which is safe because the turn journal dedupes by
msg_id and the session commit is a compare-and-swap:

    outcome of handle()                 queue action
    ----------------------------------  -----------------------------------------
    committed (or deduplicated)         ack (delete)
    LeaseHeld (another worker owns it)  retry_later(short): it will be free soon
    dependency unavailable              retry_later(retry_after_s): same msg_id
    StaleWrite (superseded mid-turn)    ack: the newer owner finishes the turn
    process crash / OOM                 nothing: visibility timeout redelivers
    unexpected error                    retry_later; dead-letter after max_receives

The visibility timeout must exceed the turn deadline (turn_deadline_s) so a
healthy slow turn is not redelivered to a second worker while still running;
the lease + CAS commit is the backstop if it is.

Messages are authorized at the API before enqueue AND re-checked here
(tenant_id in the body must match the session), so a forged queue message
cannot cross tenants.

Access is the caller's as of the request, as on the direct path (service.py): the API
puts the verified token's role, groups and scopes in the body as "principal". A queue
body is not a verified token, so the worker never takes more from it than the session
already had: the role is the less privileged of the two, groups and scopes the
intersection. A principal naming another user is dead-lettered. A body without one
keeps the session's stored access, unless require_principal is set (the worker sets it).

That access was true when the request was accepted. It is checked again when the request
runs, on every delivery, because a queue can hold a message for minutes, and again while
it runs (before each model call, each tool call and the commit), because a turn can too:

    run_by passed                         the request waited too long, or the token expired
    token or user revoked                 the revocation list (security.Revocations)
    account gone, group or scope removed  `current_access`, where a directory is connected

A request that fails one of these is not run. It gets a fixed reply, committed like any
turn, so the client stops waiting and a resend gets the same reply. If the revocation list
or the directory cannot be read, the message stays on the queue and is tried again: a
request is never run because the check could not be made.

Only the text is masked at enqueue. Ids are left alone: an id that happens to look like a
card number would otherwise be rewritten, and the caller would wait for an answer filed
under a different id.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .pii import mask_pii
from .runtime import Worker
from .security import AuthError
from .store import LeaseHeld, SessionExpired, StaleWrite
from .tenancy import TenantViolation, tenant_scope

log = logging.getLogger("finbot.queue")


@dataclass
class Message:
    body: dict
    receive_count: int = 0
    handle: str = ""
    visible_at: float = 0.0


def queued(body: dict) -> dict:
    """The body as it goes on the queue: card data in the text masked, everything else as sent."""
    return {**body, "text": mask_pii(str(body.get("text", "")))[0]}


def dedup_id(body: dict) -> str:
    """SQS drops a repeat of this id for five minutes, across the whole queue. It covers the
    tenant and session as well as the message id, so one tenant sending guessable ids cannot
    make another tenant's messages disappear."""
    key = f"{body['tenant_id']}|{body['session_id']}|{body['msg_id']}"
    return hashlib.sha256(key.encode()).hexdigest()


def dlq_dedup_id(m: Message) -> str:
    """The same scope as `dedup_id`, for the dead-letter queue: the message id alone is the
    caller's to choose, so on its own it would let one tenant's dead letter be dropped as a
    repeat of another's. A body without those fields is told apart by its receipt handle."""
    b = m.body
    if all(isinstance(b.get(k), str) and b[k] for k in ("tenant_id", "session_id", "msg_id")):
        return "dlq-" + dedup_id(b)[:60]
    return "dlq-" + hashlib.sha256(f"handle|{m.handle}".encode()).hexdigest()[:60]


class InMemoryQueue:
    """Same semantics as SQS (visibility timeout, receive count, DLQ), for tests and local runs."""

    def __init__(self, visibility_s: float = 120, clock: Callable[[], float] = time.time):
        self.items: list[Message] = []
        self.dlq: list[tuple[Message, str]] = []
        self.visibility_s, self.clock = visibility_s, clock

    def send(self, body: dict) -> None:
        self.items.append(Message(queued(body), handle=str(len(self.items))))

    def receive(self, max_messages: int = 10) -> list[Message]:
        now = self.clock()
        out: list[Message] = []
        for m in self.items:
            if len(out) >= max_messages:
                break
            if m.visible_at <= now:
                m.receive_count += 1
                m.visible_at = now + self.visibility_s
                out.append(m)
        return out

    def ack(self, m: Message) -> None:
        self.items.remove(m)

    def retry_later(self, m: Message, delay_s: float) -> None:
        m.visible_at = self.clock() + delay_s

    def dead_letter(self, m: Message, reason: str) -> None:
        self.items.remove(m)
        self.dlq.append((m, reason))


class SqsQueue:
    """Adapter for Amazon SQS (configure a redrive policy to a DLQ as well)."""

    def __init__(self, queue_url: str, dlq_url: str, region: str, visibility_s: int = 120):
        from .aws import client  # lazy: boto3 is optional
        self.sqs, self.url, self.dlq_url, self.visibility_s = client("sqs", region), \
            queue_url, dlq_url, visibility_s

    def send(self, body: dict) -> None:
        # FIFO queue keyed by session keeps one session's turns in order.
        # Masked at enqueue: the queue never holds card data, even for the seconds before a worker.
        self.sqs.send_message(QueueUrl=self.url, MessageBody=json.dumps(queued(body)),
                              MessageGroupId=body["session_id"], MessageDeduplicationId=dedup_id(body))

    def receive(self, max_messages: int = 10) -> list[Message]:
        r = self.sqs.receive_message(QueueUrl=self.url, MaxNumberOfMessages=max_messages, WaitTimeSeconds=20,
                                     VisibilityTimeout=self.visibility_s,
                                     MessageSystemAttributeNames=["ApproximateReceiveCount"])
        return [Message(json.loads(m["Body"]), int(m["Attributes"]["ApproximateReceiveCount"]), m["ReceiptHandle"])
                for m in r.get("Messages", [])]

    def ack(self, m: Message) -> None:
        self.sqs.delete_message(QueueUrl=self.url, ReceiptHandle=m.handle)

    def retry_later(self, m: Message, delay_s: float) -> None:
        self.sqs.change_message_visibility(QueueUrl=self.url, ReceiptHandle=m.handle,
                                           VisibilityTimeout=int(min(43200, max(0, delay_s))))

    def dead_letter(self, m: Message, reason: str) -> None:
        # A FIFO queue's DLQ must also be FIFO, and FIFO sends need a group and a dedup id.
        fifo = {"MessageGroupId": m.body.get("session_id", "dlq"),
                "MessageDeduplicationId": dlq_dedup_id(m)} if self.dlq_url.endswith(".fifo") else {}
        body = json.dumps({**queued(m.body), "dlq_reason": reason})
        self.sqs.send_message(QueueUrl=self.dlq_url, MessageBody=body, **fifo)
        self.ack(m)


@dataclass
class ConsumerStats:
    acked: int = 0
    retried: int = 0
    dead_lettered: int = 0
    # The last few results, for tests and a debugger. A worker runs for days: it keeps none
    # (worker_main passes keep_results=0) and delivers each through on_result.
    results: deque = field(default_factory=lambda: deque(maxlen=KEEP_RESULTS))


KEEP_RESULTS = 100
DIRECTORY_TIMEOUT_S = 5.0
DIRECTORY_WAITING = 4      # lookups allowed to be outstanding at once; past that, "unknown"

ROLE_RANK = {"support": 1, "customer": 0, "merchant": 0}   # chat roles, most privileged first


class PrincipalMismatch(Exception):
    """The message's principal is not the session's owner."""


def narrowed(stored: dict, given: dict) -> dict:
    """The access a queued message may use: never more than the session already had.

    stored: the session as saved (role, user_groups, scopes, subject).
    given:  the principal the API put in the message, from the caller's verified token."""
    owner, who = stored.get("subject") or "", given.get("subject")
    if who is not None and who != owner:
        raise PrincipalMismatch("message principal is not the session owner")
    s_role, g_role = stored.get("role", "customer"), given.get("role", "customer")
    if g_role not in ROLE_RANK:                  # unknown role: least privilege
        g_role = "customer"
    role = g_role if ROLE_RANK[g_role] <= ROLE_RANK.get(s_role, 0) else s_role
    s_groups = list(stored.get("user_groups") or [])
    g_groups = set(given.get("groups") or [])
    groups = [g for g in s_groups if g in g_groups]
    s_sc, g_sc = stored.get("scopes"), given.get("scopes")
    if s_sc is None:
        scopes = list(g_sc) if g_sc is not None else None
    elif g_sc is None:
        scopes = list(s_sc)
    else:
        scopes = [x for x in s_sc if x in set(g_sc)]
    return {"role": role, "groups": groups, "scopes": scopes}


class AccessUnknown(Exception):
    """Whether the caller may still run this request could not be established."""


def _within(access: dict, now: dict, owner: str) -> dict:
    """`access` ({"role", "groups", "scopes"}) cut down to what the user has `now`."""
    return narrowed({"subject": owner, "role": access["role"], "user_groups": access["groups"],
                     "scopes": access["scopes"]}, {**now, "subject": owner})


class QueueConsumer:
    def __init__(self, source, worker: Worker, max_receives: int = 5,
                 on_result: Callable[[dict, dict], None] | None = None, require_principal: bool = False,
                 revocations=None, current_access: Callable[[str, str], dict | None] | None = None,
                 clock: Callable[[], float] = time.time, keep_results: int = KEEP_RESULTS,
                 directory_timeout_s: float = DIRECTORY_TIMEOUT_S):
        self.source, self.worker, self.max_receives = source, worker, max_receives
        self.require_principal = require_principal
        # revocations: security.Revocations, the list the API checks tokens against.
        # current_access(tenant_id, subject): the user's access now, from a directory, as
        # {"role", "groups", "scopes"}; None when the account is disabled or gone.
        self.revocations, self.current_access, self.clock = revocations, current_access, clock
        self.on_result = on_result or (lambda body, result: None)  # e.g. push to a websocket / write to a table
        self.rng = random.Random()
        self.stats = ConsumerStats(results=deque(maxlen=max(0, keep_results)))
        self.directory_timeout_s = directory_timeout_s
        self._lookups = threading.BoundedSemaphore(DIRECTORY_WAITING)

    def _jitter(self, delay_s: float) -> float:
        """Spread retries between half and the full delay, so workers that all saw the same
        outage don't all come back at the same second."""
        return delay_s * self.rng.uniform(0.5, 1.0)

    def poll_once(self) -> int:
        msgs = list(self.source.receive())
        for m in msgs:
            self._process(m)
        return len(msgs)

    def _waited_too_long(self, b: dict) -> bool:
        run_by = b.get("run_by")
        if isinstance(run_by, (int, float)) and not isinstance(run_by, bool):
            return self.clock() > run_by
        return self.require_principal                 # no stated limit: not ours to run

    def _ask_directory(self, lookup: Callable[[str, str], dict | None], tenant_id: str,
                       owner: str) -> dict | None:
        """`current_access`, with a limit on the wait. The lookup is the deployment's own code
        and is called before every model call, tool call and commit, so one that hangs would
        hold the turn past its deadline and the message past its visibility. A lookup that has
        not answered in time is abandoned (its thread ends when it does) and the answer is
        "unknown"; so is asking while several earlier lookups are still out."""
        if not self._lookups.acquire(blocking=False):
            raise TimeoutError("directory lookups are not returning")
        box: list = []
        scope = contextvars.copy_context()   # the tenant scope goes with the call

        def ask() -> None:
            try:
                box.append((True, scope.run(lookup, tenant_id, owner)))
            except BaseException as e:  # noqa: BLE001 - handed to the caller below
                box.append((False, e))
            finally:
                self._lookups.release()

        t = threading.Thread(target=ask, name="finbot-directory", daemon=True)
        t.start()
        t.join(self.directory_timeout_s)
        if not box:
            raise TimeoutError(f"directory lookup took over {self.directory_timeout_s:g}s")
        ok, value = box[0]
        if not ok:
            raise value
        return value

    def _ended(self, b: dict, given: dict, owner: str) -> tuple[str, dict | None]:
        """Why the caller may no longer run this request ("" if they may), and their access as
        it is now where a directory is connected. The revocation list is read from the store,
        not from this process's copy: the answer is about now. Raises AccessUnknown if it
        cannot be established."""
        try:
            if self.revocations is not None:
                self.revocations.check({"jti": given.get("jti"), "sub": owner, "tenant_id": b["tenant_id"],
                                        "iat": given.get("iat")}, fresh=True)
            if self.current_access is None:
                return "", None
            now = self._ask_directory(self.current_access, b["tenant_id"], owner)
        except AuthError:
            return "revoked", None
        except Exception as e:  # noqa: BLE001 - any failure to check is "unknown", never "allowed"
            raise AccessUnknown(type(e).__name__) from e
        return ("", now) if now is not None else ("account_disabled", None)

    def _still_allowed(self, b: dict, given: dict, owner: str, using: dict) -> Callable[[], str]:
        """The check a running turn makes before each model call, tool call and its commit:
        the same as before it started, plus that the access it runs with has not been cut.
        `run_by` is the end of what the caller's token allows, so a turn does not outlive it."""
        def allowed() -> str:
            if self._waited_too_long(b):
                return "authorization_expired"
            ended, now = self._ended(b, given, owner)
            if ended or now is None:
                return ended
            return "" if _within(using, now, owner) == using else "access_reduced"
        return allowed

    def _give_back(self, b: dict) -> None:
        try:
            self.worker.store.release(b["session_id"], self.worker.id)
        except Exception as e:  # noqa: BLE001 - best effort; the lease expires anyway
            log.warning("lease release after a failed turn did not work: %s", type(e).__name__)

    def _process(self, m: Message) -> None:
        b = m.body
        if m.receive_count > self.max_receives:
            self.source.dead_letter(m, f"failed {m.receive_count - 1} deliveries")
            self.stats.dead_lettered += 1
            return
        try:
            with tenant_scope(str(b.get("tenant_id") or "")):   # data access only for the message's tenant
                if self.worker.store.tenant_of(b["session_id"]) != b["tenant_id"]:
                    log.warning("queue message refused: tenant mismatch for session %s", b.get("session_id"))
                    self.source.dead_letter(m, "tenant mismatch")  # forged or corrupted message: never process
                    self.stats.dead_lettered += 1
                    return
                principal = None
                if isinstance(b.get("principal"), dict):
                    stored = self.worker.store.load(b["session_id"])[1].get("session", {})
                    principal = narrowed(stored, b["principal"])
                    owner = stored.get("subject") or ""
                    ended, now = ("authorization_expired", None) if self._waited_too_long(b) else \
                        self._ended(b, b["principal"], owner)
                    if now is not None:           # never more than the user has today either
                        principal = _within(principal, now, owner)
                    allowed = self._still_allowed(b, b["principal"], owner, principal)
                elif self.require_principal:
                    self.source.dead_letter(m, "no principal")
                    self.stats.dead_lettered += 1
                    return
                else:
                    ended, allowed = "", None
                if ended:
                    log.warning("queued request not run for session %s: %s", b.get("session_id"), ended)
                    r = self.worker.refuse(b["session_id"], b["msg_id"], b["text"], ended)
                else:
                    r = self.worker.handle(b["session_id"], b["msg_id"], b["text"],   # handle() masks card data
                                           principal=principal, allowed=allowed)
        except AccessUnknown as e:
            # Fail closed and keep the job: it runs once the check can be made again.
            log.warning("queued request held for session %s: access check failed (%s)", b.get("session_id"), e)
            self._give_back(b)            # it may have stopped mid-turn: free the lease for the retry
            self.source.retry_later(m, self._jitter(min(300, 10 * 2 ** m.receive_count)))
            self.stats.retried += 1
            return
        except PrincipalMismatch:
            log.warning("queue message refused: principal is not the owner of session %s", b.get("session_id"))
            self.source.dead_letter(m, "principal mismatch")
            self.stats.dead_lettered += 1
            return
        except TenantViolation as e:
            self.source.dead_letter(m, f"tenant violation: {e}")
            self.stats.dead_lettered += 1
            return
        except (KeyError, SessionExpired) as e:
            self.source.dead_letter(m, f"session gone: {type(e).__name__}")
            self.stats.dead_lettered += 1
            return
        except LeaseHeld:
            self.source.retry_later(m, self._jitter(5))
            self.stats.retried += 1
            return
        except StaleWrite:
            self.source.ack(m)  # a newer owner has (or will) finish this turn
            self.stats.acked += 1
            return
        except Exception:  # noqa: BLE001 - keep the consumer alive; redeliver, then DLQ
            log.exception("turn failed for session %s msg %s", b.get("session_id"), b.get("msg_id"))
            # This process is alive, so give the lease back: left held, every redelivery bounces
            # off it (LeaseHeld) until the message is dead-lettered without one real retry.
            self._give_back(b)
            self.source.retry_later(m, self._jitter(min(300, 10 * 2 ** m.receive_count)))
            self.stats.retried += 1
            return
        if r.get("blocked_by") == "unavailable":
            self.source.retry_later(m, self._jitter(r.get("retry_after_s", 30)))
            self.stats.retried += 1
            return
        self.on_result(b, r)
        self.stats.results.append(r)
        self.source.ack(m)
        self.stats.acked += 1
