"""Approval that lasts: a person's yes for one change, kept in the ticket store.

The agent kit asks `approver(caller, tool, args)` before every write tool call. `TicketApprover`
answers from tickets (finbot/tickets.py), so an approval survives a restart, is given by a named
person at the ticket desk, and can be checked afterwards.

    held       the first time a change is asked for, a ticket is opened and the change is not made
    approved   someone else in the tenant, with the support or admin role, resolves the ticket
               "done" at the desk (TicketDesk.resolve); the person who asked cannot
    used       the next time that exact change is asked for in that session, it runs, once

What one approval covers, and nothing more:

    the change    the ticket is named after the tenant, session, agent, tool and a hash of the
                  arguments. Other arguments are another ticket, so an approval cannot be carried
                  over to a changed request
    the person    the session it was asked in, and the person that session belongs to
    the time      `ttl_s` seconds from the moment it was given; after that it is asked for again
    one run       using it is a compare-and-swap on the ticket, so two workers cannot both run on
                  one approval. Asking for the same change again opens the ticket again

A rejected ticket stays rejected for that session: a person said no.

The agent service (finbot/agent_service.py) asks the approver only for a call it is about to
make. A message that is run again answers from the write journal instead, so an approval that
was used by the first run is not asked for, or needed, a second time.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from .security_gateway import SecurityEvents
from .tickets import DONE, OPEN, REJECTED, Ticket, TicketStore, open_ticket

USED = "used"                  # an approval that has let its one call through


class TicketApprover:
    """`approver` for finbot.agentkit: True if this exact call has an unused, unexpired approval
    from someone other than the caller; otherwise the id of the ticket a person has to resolve."""

    def __init__(self, tickets: TicketStore, *, ttl_s: float = 900.0, events: SecurityEvents | None = None,
                 clock: Callable[[], float] = time.time):
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self.tickets, self.ttl_s, self.events, self.clock = tickets, ttl_s, events, clock

    def __call__(self, caller: Any, tool: str, args: dict) -> bool | str:
        kind = f"approval:{caller.agent}.{tool}"
        digest = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        t, _ = open_ticket(self.tickets, tenant_id=caller.tenant_id, session_id=caller.session_id,
                           role=caller.role, kind=kind, txn_id=digest,
                           text=f"Approve {tool} by the {caller.agent} agent",
                           facts={"agent": caller.agent, "tool": tool, "args": args},
                           policy_note=f"valid for {int(self.ttl_s)} s after approval, for one run",
                           clock=self.clock, requested_by=caller.subject)
        if (t.kind, t.tenant_id, t.session_id, t.txn_id, t.requested_by) != (
                kind, caller.tenant_id, caller.session_id, digest, caller.subject):
            self._note(caller, tool, t, "approval_ticket_mismatch", "high")     # another ticket has this id
            return False
        if t.status == REJECTED:
            self._note(caller, tool, t, "approval_rejected", "low")
            return False
        if t.status == USED or (t.status == DONE and self._stale(t)):
            # Spent or too old: the same change needs a new yes. Same ticket, open again.
            again = replace(t, status=OPEN, created=self.clock(), assignee="", outcome_note="", resolved=0.0)
            self._note(caller, tool, t, "approval_spent" if t.status == USED else "approval_expired", "low")
            return t.id if self.tickets.swap(t, again) else False
        if t.status != DONE:
            return t.id                                # open or claimed: still waiting for a person
        if not t.assignee or t.assignee == caller.subject:
            self._note(caller, tool, t, "approval_by_requester", "high")        # the desk forbids this; so do we
            return False
        if not self.tickets.swap(t, replace(t, status=USED)):                   # someone else just used it
            return False
        self._note(caller, tool, t, "approval_used", "info", approver=t.assignee)
        return True

    def _stale(self, t: Ticket) -> bool:
        return self.clock() - t.resolved > self.ttl_s

    def _note(self, caller: Any, tool: str, t: Ticket, reason: str, severity: str, **extra: Any) -> None:
        if self.events is not None:
            self.events.emit("approval", severity, tenant=caller.tenant_id, session_id=caller.session_id,
                             subject=caller.subject, resource=tool, decision=reason, reasons=[reason],
                             ticket=t.id, agent=caller.agent, **extra)
