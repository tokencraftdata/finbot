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
| Writes | A `:write` tool runs only when the approver says yes. No approver, a "no", or an approver that fails all mean the change is not made |
| Arguments | Checked against the JSON schema before the handler runs |
| Tool results | Cut to the tool's field list, screened for planted instructions, masked for card and personal data, size-capped, wrapped in a per-turn delimiter. A miss or refusal carries no payload. A handler that raises becomes "error" with no internals |
| Answer | Masked; withheld if it repeats the instructions |
| Limits | Model calls and tool calls per turn, input size, history size, refused calls per session |
| Audit | One `agent_turn` record per turn and one `security` event per refusal, in the same hash-chained log as the support bot. No question text, no data |

## Identity

| Case | Result |
|---|---|
| A turn names a different person or tenant than the one that opened the session | Refused (`another_caller`) |
| The same person arrives with a different role | Refused (`role_changed`): start a session under the new role |
| The token now allows less than the session was opened with | Refused (`scopes_narrowed`) |
| The token or the user was revoked | Refused at the start of the turn and again before each round of tool calls, so a revocation during a turn stops the next call |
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

## What the kit leaves out

The support bot's turn pipeline (evidence checks, typed memory, tickets, crash recovery) is
specific to answering customers about financial records and is not part of the kit. Agent
sessions are held in memory: storing them in the session store, with leases, is the next step.
A tool runs in the agent's process; there is no sandbox for tools a team does not trust.
Tests: `tests/test_agentkit.py`.
