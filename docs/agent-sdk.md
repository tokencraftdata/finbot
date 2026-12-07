# Agent kit: building another agent on the same controls

`finbot/agentkit.py` is the part of finbot that is not about customer support. A team that
wants its own agent writes an `AgentSpec` and its `Tool`s; identity, least access, grants,
tenancy, screening, masking, limits and audit come with it.

Two agents are built on it in `finbot/agents/secops.py`, with synthetic data:

| Agent | What it does | Tools | Roles |
|---|---|---|---|
| `triage` | Reads a security alert, the alerts around it and the asset, and says what to check first. Can file a verdict | `get_alert`, `list_related_alerts`, `get_asset`, `add_triage_note` (a write) | `analyst` (all), `on_call` (read only), `auditor` (alerts only) |
| `access_review` | Says what an identity is entitled to | `get_identity_access` | `analyst` |

Run both offline:

```bash
python scripts/secops_demo.py
```

## Writing an agent

```python
from finbot.agentkit import AgentSpec, Platform, Tool

def fetch(caller, args):                      # caller.tenant_id comes from the verified session
    row = db.get(caller.tenant_id, args["alert_id"])
    return {"status": "found", "source": "alert_queue", "data": row} if row else {"status": "not_found"}

spec = AgentSpec(
    name="triage",
    instructions="You help a security analyst triage alerts ...",
    tools=(Tool("get_alert", "Fetch one alert by id.",
                {"type": "object", "additionalProperties": False, "required": ["alert_id"],
                 "properties": {"alert_id": {"type": "string", "pattern": "^alr_[A-Z0-9]{8}$"}}},
                scope="alerts:read", handler=fetch, fields=frozenset({"alert_id", "rule", "severity"})),),
    roles={"analyst": frozenset({"alerts:read"})})

platform = Platform(revoked=is_revoked, audit_path="audit.jsonl")   # is_revoked(principal) -> bool, yours
agent = platform.register(spec, llm)
session = agent.new_session(principal)        # principal: a verified finbot.security.Principal
turn = agent.ask(session, "what is alr_7H2K9QDM about?", principal)
```

`llm` is any `finbot.ports.LLMClient` (Claude on Bedrock, the Claude API, or a scripted model).

## What the kit does for every agent

| Control | Behaviour |
|---|---|
| Definition checks | An unsafe spec is refused when it is built: wildcard scopes, a schema that accepts extra arguments, a tool that takes `tenant_id` or `role` as an argument, duplicate tool names, a role scope no tool declares |
| Role boundary | A role's scopes are listed in the spec and held by name. A token can narrow them, never widen them. The model is shown only the tools the caller may use; a call to any other tool is refused |
| Tenant boundary | A handler receives the `Caller`. The model cannot name a tenant, and a record in another tenant is "not found" |
| Grants | Each round of tool calls gets a signed, short-lived grant for this tenant, session, agent and scope set. A grant for one agent opens no other agent's tools, and the support bot's grant opens none of them |
| Writes | A `:write` tool runs only when the approver returns `True`. No approver, any other answer, or an approver that fails all mean the change is not made. `finbot/approvals.py` is an approver that keeps approvals in the ticket store |
| Arguments | Checked against the whole JSON schema before the handler runs: types (string, integer, number, boolean, array, object), `enum`, `pattern`, `minLength`/`maxLength`, `minimum`/`maximum`, `minItems`/`maxItems`, `required`, and the same inside every nested object and list item. An argument the schema does not name is refused at any depth. A schema that uses a keyword outside that list (`format`, `oneOf`, `const`, ...) is refused when the tool is registered, so no constraint is declared and then skipped |
| The caller's message | Card data, bank details and credentials (a pasted bearer token or private key) are masked before the model, the session history, the turn journal or a tool sees the text; a masked credential is a `dlp` event that names the kind, never the value |
| Tool results | Cut to the tool's field list, screened for planted instructions, masked for card and personal data, size-capped, wrapped in a per-turn delimiter. A miss or refusal carries no payload. A handler that raises becomes "error" with no internals |
| Answer check | What the answer states must be in what the tools returned this turn: identifiers, numbers, dates, money, links and the spec's value words. One guided rewrite; after that code states the records, or says it cannot answer (see "The answer check") |
| Answer | Masked; withheld if it repeats the instructions |
| Limits | Model calls and tool calls per turn, input size, history size, refused calls per session. One request also has a budget of its own, shared by every agent it passes through: 12 model calls, 24 tool calls and 300 seconds by default (`request_steps`, `request_calls`, `request_s` on `Platform.register`). An agent asked on the way draws on it, and keeps the first agent's hold on the session. The agent service runs at most 8 turns of one tenant at a time per process (`AgentService(tenant_turns=)`); the next gets 429 |
| Audit | One `agent_turn` record per turn and one `security` event per refusal, in the same hash-chained log as the support bot. No question text, no data |

## Identity

| Case | Result |
|---|---|
| A turn names a different person or tenant than the one that opened the session | Refused (`another_caller`) |
| The same person arrives with a different role | Refused (`role_changed`): start a session under the new role |
| The token now allows less than the session was opened with | Refused (`scopes_narrowed`) |
| The token or the user was revoked | Refused at the start of the turn, before every tool call (also between two calls the model asked for together) and before any answer is returned, including one drawn from earlier turns of the session. A turn stopped this way keeps nothing it read. A linked agent runs the same checks. What cannot be undone is a tool call already running when access ended |
| The caller's token ran out | The same checks, with the same result (`token_expired`): a slow turn does not run a tool or return an answer after its token's end (plus 30 s for clock difference). A grant ends no later than the token, and a question passed to another agent carries the token's end with it |
| The revocation store cannot be reached | Refused: an unanswered check is treated as revoked |
| The session was idle for 30 minutes, or is 8 hours old | Refused (`session_expired`) |
| No subject, or no tenant | No session is created |
| A role the agent does not list | The session has no scopes and every turn answers "no access" |

## One agent handing a request to another

`Platform.hand_off(session, "access_review", principal)` opens a session on the target agent
for the same person. The target applies its own role table, so a hand-off never gives access
the person would not have had by asking the target directly. The grant records the chain
(`act: {sub: access_review, act: {sub: triage}}`, RFC 8693), a request cannot return to an
agent already in its chain, and an expired or revoked source session cannot hand off.

## One agent asking another while it works

`Platform.link("triage", "access_review", roles=["analyst"])` gives the triage agent a tool,
`ask_access_review`, under the scope `access_review:read`, for callers in the named roles. When
the model calls it:

- the question runs on the target as the same person, under the target's own role table, so a
  caller who could not use the target directly gets a refusal, not an answer. The person is
  taken as they are in this request: a token narrowed since the session opened is narrow on
  the target too;
- the question gets the target's read scopes only, so text planted in a tool result cannot use
  one agent to change something through another;
- the grant carries the chain of agents, a chain goes at most three calls deep (a chain of hand-offs has the same limit), and no agent is
  visited twice, so two agents linked in both directions cannot call each other in a loop;
- a question over 500 characters is refused, and an expired, revoked or locked session cannot ask;
- the reply comes back as tool data and is screened like any other tool result before the model
  reads it.

A hand-off moves the person to another agent. A link lets one agent use another's answer and
keep the conversation.

## Running the agents as a service

![finbot as a service: several agents, one set of controls](diagrams/finbot-agents.png)

`finbot/agent_service.py` puts every agent on a `Platform` behind one HTTP API and keeps their
sessions in the same session store the support bot uses (`finbot/store.py` locally,
`finbot/store_dynamo.py` in production).

| Request | Result |
|---|---|
| `GET /v1/agents` | the agents the caller's role may use, with the tools that role sees |
| `POST /v1/agents/<agent>/sessions` | `{"session_id"}` |
| `POST /v1/agents/<agent>/sessions/<id>/messages` with `{"msg_id", "text"}` | the turn's answer, tools called and any refusal |
| `POST /v1/agents/<agent>/sessions/<id>/handoff` with `{"msg_id", "to"}` | a session on the target agent; the same `msg_id` returns the same session |

```python
service = AgentService(platform, store, verifier, limiter=limiter, worker_id="pod-1")
app = AgentApp(service)          # WSGI
```

Tenant, role and scopes come from the verified token. An agent the role may not use, and a
session that belongs to another tenant or another person, both answer 404. A stored turn works
the way the support bot's does: the session is loaded from the store, one worker holds its lease,
the turn is journaled before the model is called, and state and answer commit together. Sending
the same `msg_id` again returns the stored answer and runs nothing; a turn that could not reach
the model is not committed, so a resend runs it. A session whose caller's role has changed, or
who has been revoked, gets 403 and nothing is written.

Three things keep a change from being made twice:

- The lease is renewed before each model call, right before a write tool runs, and again after
  an approval was waited for, so a long turn keeps its session, and a turn whose session was
  taken by another run stops with 409 and makes no write. A lease that only ran out, with no
  other run on the session since, stops nothing: that run may still record its write and commit,
  also when the session reached its expiry during the turn. There is no background heartbeat;
  taking a session over is what ends a run.
- The lease is held by one run of one request, so two requests never share it, in one process
  or two; a second request for a session that is running gets 409.
- Every write tool call is journaled before it runs, under a hash of the call: the tool, its
  arguments, and which repeat of that exact call this is. If that message is run again, by this
  worker or another, the same call finds its record wherever in the rerun it comes, and the
  tool is not called a second time: a call that succeeded comes back as already done, a call
  the tool refused comes back refused, and a call that failed or never reported back comes back
  as an error, because nobody knows whether it happened. A rerun must first repeat what the
  earlier runs asked for. Until it has, a call they did not make (other arguments, or another
  tool) is refused, so a rerun cannot make a different change in place of one already made;
  after that it may go on, which is how a run that stopped half way gets finished.
  This holds when the first worker's pod died and another took over its lease. Each answer the
  journal gives in place of the tool is a security event (`write_not_repeated`), and a write
  whose outcome nobody knows is a high-severity one (`write_outcome_unknown`). The tool's result
  is not stored, so a replayed call says that the change was made, not what the tool returned.
- Every run of a turn has its own id, and that id holds the lease. The journal is written only
  by the run that holds it, checked in the same transaction: a run that was taken over cannot
  claim a write, start one or record how it ended, and stops with 409. It is not let back in
  later either: a turn renews its lease (`store.renew`) and never takes one, so once another
  run has owned the session, or committed to it, the first run is finished.
- That check and the tool call cannot be one step, so each write also gets a key: the journal's
  id for it, the same on every attempt by any worker. A handler reads it with
  `agentkit.write_key()` and passes it to the system that makes the change as an idempotency
  key. A tool in a pod is sent it as `"key"`; a sandboxed tool finds it in `caller["write_key"]`.
- A write whose outcome was lost is not repeated. If its tool has an `outcome`
  (`Tool(..., outcome=lambda caller, key: ...)`, returning `"succeeded"`, `"failed"` or `None`
  for "never received"), the next run asks: the first two settle it (`write_outcome_settled`),
  and only "never received" lets the call be made, under the same key
  (`write_made_after_unknown`). Without an `outcome`, or when it cannot answer, the write stays
  unknown; `AgentService.unknown_writes(session_id)` lists those, each with its key, tool and
  message, for a person to check.
- If the model fails after a write tool has run, the turn is committed with a fixed answer
  (`blocked_by: "partial"`) and a resend returns that answer.

A new `msg_id` is a new request, so asking for the same change again in a new message makes it
again. The journal holds the tool's name and a hash, never its arguments.

## Tools the agent should not trust

`finbot/sandbox.py` runs a tool in its own process:

```python
Tool("lookup", "Look up an indicator.", schema, "intel:read",
     sandboxed("vendor_tools.intel:lookup", timeout_s=5, memory_mb=512))
```

The child is started with `python -I -S`, an empty environment and an empty temporary folder. It
has a time limit (the process group is killed), limits on CPU seconds, file size, open files and
new processes, and a 1 MB cap on its reply. The caller and arguments go in as JSON and one JSON
reply comes out. A timeout, a crash or a bad reply becomes an "error" tool result with no
internals in it.

What it does not do: it does not block the network or hide the file system for reading, the
child runs as the same OS user as the agent, and the memory limit is enforced on Linux only. It
stops accidents and careless code; hostile code can still read what the agent's user can read.
The child imports from the tool's folder and the standard library only, so a sandboxed tool
cannot use installed third-party packages. The tool is told the caller's tenant, subject, role
and scopes, and nothing about their token.

## A tool in a pod of its own

For a tool the agent should not trust at all, `finbot/tool_runner.py` runs it in another pod:

```python
Tool("lookup", "Look up an indicator.", schema, "intel:read",
     remote("http://finbot-tool:8080/v1/tools/lookup"))
```

The kit sends the call with the grant it made for that round of tool calls. The runner in the
tool pod checks the grant before anything runs: signed by the platform's key, for this agent's
tool set, for this tenant, session and person, not expired, and carrying the tool's scope by
name. It then runs the tool in a sandboxed process and returns the result, which the kit screens
like any other. The tool is given only what the grant proves.

| The tool pod has | The tool pod does not have |
|---|---|
| the tool's code | a cloud role or a service account token |
| the public half of the grant key | any signing key, so it cannot make a grant |
| one way in: the agent pods, port 8080 | any way out, including DNS |
| its own OS user | the session store, the model, the agents' settings |

`deploy/k8s/tool-runner.yaml` is the pod, its service and its network policies. It has not been
applied to a cluster.

Calls in one pod run as the pod's one OS user, so the runner keeps them apart itself:

- **One tenant set per pod.** `FINBOT_TOOL_TENANTS` names the tenants a pod serves, and a grant
  for any other is refused with 403 even though it is valid. A Deployment per tenant is then a
  rule the runner enforces, not a routing convention. `"*"` serves every tenant and has to be
  written out: it says the tool is trusted not to mix them.
- **Nothing a call writes outlives it.** With `FINBOT_TOOL_SCRATCH` (and `FINBOT_TOOL_SWEEP` for
  the other folders the pod can write to, `/dev/shm`), each call works in a new folder, and when
  it ends that folder and anything it left beside it are removed (`sandbox.Scratch`). The
  pod's root file system is read-only, so those folders are everywhere it can write. The sweep
  trusts no name or permission a tool could set: the only thing it leaves is the folder of
  another worker process of the same server, which that worker empties itself. If a sweep
  cannot empty the folders, the next call is refused. A tool should write only in its working
  folder (its `TMPDIR`): a file put anywhere else is removed when any call in the pod ends.

What it still does not do: the call is plain HTTP inside the cluster; a grant can be used again
until it expires (five minutes) by whoever holds it; a tool that deletes the folder's marker and kills its worker can stop
the pod from starting again until the pod is replaced; and a tool process runs as the runner's
own user, so it can read or signal the runner where the kernel allows it. Both stay inside the
tenants the pod serves. Calls do not overlap in the shipped pod: with
`FINBOT_TOOL_ONE_AT_A_TIME=1` and one worker process, a pod runs one call at a time, and a call
that has waited 3 seconds for its turn gets 503. Without that setting, two calls running at the
same moment in one pod can see each other's files. A pod or microVM per call closes the rest.

Every call (an INFO line; the runner turns INFO on when the pod starts it, `LOG_LEVEL` changes
it) and every refused grant is logged, without arguments.

## Approval that lasts

`TicketApprover` (`finbot/approvals.py`) is an approver backed by the ticket store, so a yes
survives a restart and has a name on it.

```python
from finbot.approvals import TicketApprover
from finbot.tickets import DynamoTickets

platform.register(triage_spec(data), model, approver=TicketApprover(DynamoTickets(table), events=platform.events))
```

The first time a change is asked for, a ticket is opened and the change is not made; the model
is given the ticket id to pass on. Someone else in the same tenant, with the support or admin
role, resolves it at the ticket desk. The next time that exact change is asked for in that
session, it runs.

| One approval covers | How |
|---|---|
| One change | The ticket is named after tenant, session, agent, tool and a hash of the arguments. Changed arguments are a different ticket |
| One session and person | Another session, or another person, opens their own ticket |
| A limited time | 15 minutes from the approval by default (`ttl_s`); after that it is asked for again |
| One run | Using it is a compare-and-swap on the ticket, so two workers cannot both run on it. Asking again reopens the ticket |

The person who asked cannot approve, and a rejected ticket stays rejected for that session. A
call waiting on a ticket does not count toward the session's refusal limit; a flat no does. In
the agent service a message that is run again answers from the write journal, so it neither
repeats the change nor asks for the approval a second time. Not done: the agent service has no
route for listing or resolving approvals; a person uses `TicketDesk`, as for the support bot's
tickets. The reviewer sees the arguments with card and personal data masked.

## The answer check

The support bot's rule is that the model words an answer and code decides whether it may be sent:
every fact in it must come from a record read this turn. The kit applies the same rule to every
agent (`finbot/agent_evidence.py`). After the model writes its answer, and before anything is
returned or stored, the kit compares it with the data the turn's tools returned as "found":

| In the answer | Must be |
|---|---|
| An identifier (letters with digits or `_`: a record id, a key, a scope) | In a tool result, in the person's own message, or a name the platform gave (a ticket reference, a tool or agent name) |
| A number, in digits or written out above twelve | A number in a tool result, or the length of a list in one. The answer's own list numbering ("1.", "3 steps") is not a fact |
| Money, a currency, a percentage, a date, a time, a promised timeline | In a tool result; a date introduced as one kind of date must be that field (the support bot's own checks) |
| A link | In a tool result |
| A value word the spec lists (`vocabulary={"severity": {...}}`) | That field's value in some record read this turn |
| A request for a password, code or card number | Never allowed |

If the answer fails, the model gets one more try with a note naming what was unsupported. It may
read more records in that try. If the second answer fails too, the model's words are dropped:
the kit states the records the agent's own tools returned, field by field, or, when no record was
read, says it cannot answer from the records. The turn then has `blocked_by="evidence"` and an
`answer_check` event is raised. The refused draft and the note are never kept in the session.

Two kinds of text are not evidence. A field a third party writes is listed on the tool
(`Tool(..., untrusted=frozenset({"file_name"}))`): the model still sees it, screened, and may
describe it, but no fact can rest on it. And what another agent said: when an agent asks a linked
agent, the reply's words are left out and the records the linked agent read are carried over, so
a sentence repeated from it is checked against records like any other.

Which record. A tool names the field that identifies one of its records (`Tool(..., key="alert_id")`).
A keyed record is found wherever it is in a result, also in a list inside it
(`{"alerts": [...], "total": 2}`). What is said about a named record is held to that record, to
records of another kind it points at (the alert's asset), and to results with no key: another
record's number or value word does not support it, and another record of the same kind never does.
How a statement is tied to a record:

| The answer says | What it is held to |
|---|---|
| "alr_1 is low and alr_2 is high" | each value to the record named just before it |
| "alr_1 and alr_2 are open" | true of each |
| "high and low respectively", "high for alr_1 and low for alr_2" | each value to the record in that place |
| "alr_1 is high, and so is alr_2" (as is, like, same as) | true of both |
| "Unlike alr_1, alr_2 is low", "more severe than alr_2" | the compared record is not the subject, unless something is then said of it ("than alr_2, which is low") |
| "alr_1 is not low" | blocked only if alr_1 is low |
| A following sentence with it, they, both, "the alert", "which"; a bullet under the record; a line naming one of its fields ("Severity: high") | the records named last |
| "high severity", "high-severity", "the severity of alr_1 is high", where "high" is a value of two fields | the field named beside the word |
| "one high alert (alr_1)", "High: alr_1", "the high alert is alr_1" | the record named just after the value |
| "alr_1 is critical", where the alert has a severity and its asset a criticality | the record's own field; the asset's only for "on a critical asset" |
| "a high chance", "open a ticket", "escalate if it becomes high" | not a statement about a record |

A record inside another record (`{"alert_id": "alr_1", "related": [{"alert_id": "alr_2", ...}]}`) is
a record of its own: the outer one keeps its identifier and none of its values. Two rows of one
record in a result (a join) are both kept. "Both" and "they" reach back over the sentences or
bullets that each named a record. A heading that is only a record's name covers the lines under it.

A full stop after a shortened word ("sev. high", "approx. 3 hosts") does not end the sentence.

What the records say now. The evidence is one current copy of each keyed record. A second call
of a tool with the same arguments replaces the first; a later read of a record by the same tool
replaces it whole, and by another tool replaces the fields that tool returns. How many rows a
list held when it was read stays evidence. What a record said
before it was read again supports nothing: no value word, number, identifier, date, amount or
link. The fallback that states the records uses the same copies, each record once.

Limits, stated plainly. This is narrower than the support bot's check, and "checked" does not mean
every factual claim is verified. Plain prose with none of the items above is not checked. Without
a `key`, and for dates, money, identifiers and links, the evidence is every current record of the
turn, so one of those from one record stated about another passes. Which record a statement is
about is read by the rules in the table; wording outside them ("the other one", "the second
alert", a value given two lines after an unrelated sentence) is not understood, and such a
sentence is checked against everything read. A tool that returns only part of a record on some
calls drops the other fields from the evidence: give the partial read its own tool name. Written-out numbers up to twelve are not checked. Value words are matched as words, so "alr_1 saw high traffic"
needs a record whose severity or criticality is high; only a short list of ordinary uses ("a high
chance", "open a ticket") is let through. Writing `check_answers=False` in a
spec turns the check off; use it only for an agent whose answers state no facts.

## What the kit leaves out

The rest of the support bot's turn pipeline (record confirmation, per-record claim tracing, typed
memory, tickets, crash recovery) is specific to answering customers about financial records and is
not part of the kit. The agent
service has no queue dispatch and no turn cancellation; the support bot's API has both. The
agents have been run with a scripted stand-in model only, never a live one.
Tests: `tests/test_agentkit.py`, `tests/test_agent_evidence.py`, `tests/test_agent_service.py`,
`tests/test_tool_runner.py`.
