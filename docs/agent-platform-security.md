# Agent platform security: identity, access and agent-to-agent communication

One document for the whole security picture of finbot as a platform for several agents: what a
platform that runs AI agents for security teams needs, what finbot has for each need, how a
request is protected end to end, how one agent talks to another, and what is still missing.

The detail lives in the documents this one points to: [threat-model.md](threat-model.md) (assets,
attackers, a control and a test per threat), [security.md](security.md) (prompt injection,
red-team results, card data, keys), [agent-sdk.md](agent-sdk.md) (the kit, the service, the
sandbox and the tool pod) and [agent-security.md](agent-security.md) (the guardrails platform).

All data is synthetic. Nothing here has been deployed or run against a live model.

## 1. What an agent platform needs, and what finbot has

| A platform for security agents needs | What finbot has | Where |
|---|---|---|
| A platform so security teams can build and run AI agents | An agent kit: a team writes an `AgentSpec` (prompt, tools, scopes, role table) and registers it. Identity, least access, grants, tenancy, screening, masking, limits and audit come with it | `finbot/agentkit.py`, `docs/agent-sdk.md` |
| Platform services, APIs, libraries and SDKs | One HTTP API for every registered agent: list agents, start a session, send a message, hand off | `finbot/agent_service.py` |
| AI-powered security use cases | Two agents on the kit: alert triage and access review, with hand-written data for two tenants | `finbot/agents/secops.py` |
| Identity, authentication, authorization | Token verified at the API; tenant, role and scopes come only from the token; identity re-checked every turn; a signed grant per round of tool calls | `finbot/security.py`, `finbot/agent_identity.py` |
| Encryption and data protection | Session state sealed per tenant, session and purpose; signing keys stay in KMS; card data masked before the model sees it; audit log hash-chained and free of content | `finbot/crypto.py`, `finbot/keys.py`, `finbot/pii.py`, `finbot/auditlog.py` |
| Guardrails so teams can safely run agents | Tool results screened and wrapped as data; write tools need a person's approval, kept as a ticket bound to the exact change, the session, a time limit and one run (`finbot/approvals.py`); step, call, size and denial limits; a session locks after repeated refusals | `finbot/agentkit.py`, `finbot/untrusted.py` |
| Reliable distributed systems | Stored sessions with a lease, a journal and a compare-and-swap commit; resend by `msg_id`; a write runs once per message | `finbot/store.py`, `finbot/store_dynamo.py` |
| AWS, Kubernetes | CDK stack (ALB, WAF, KMS, DynamoDB, SQS, no internet route), Kubernetes manifests with default-deny network policy, a separate pod for untrusted tools | `infra/cdk`, `deploy/k8s` |
| A written view of the risks | Threat model: assets, attackers, seven trust boundaries, a control and a test for each threat, and a list of what is not covered | `docs/threat-model.md` |

## 2. Security in one page

A request crosses seven trust boundaries. Each has one rule.

```
 user ──1──> API ──2──> queue ──3──> worker ──4──> model
                                       │
                                       ├──5──> tools ──> systems of record
                                       ├──6──> session store, audit log
                                       └──7──> another agent
```

1. **User to API.** Nothing in the request is trusted. The token is verified (signature, issuer,
   audience, expiry, revocation). Tenant, role and scopes come from the token, never from the
   chat text. Rate limits are per user and per tenant.
2. **API to queue.** The caller's verified access travels with the message. The worker never
   takes more than it carries.
3. **Queue to worker.** One worker runs a session at a time (a lease), and a commit succeeds
   only if nobody else wrote first.
4. **Worker to model.** The model is treated as untrusted. It sees only the tools the caller's
   role allows. Its answer is checked, masked, and withheld if it repeats its instructions.
5. **Model to tools.** Arguments are checked against a schema. Every round of tool calls needs
   a signed grant. Results are cut to an allow-list of fields, screened for injected
   instructions, and wrapped as data.
6. **Worker to storage.** Values are sealed per tenant, session and purpose, so a row copied
   under another key will not open. The audit log is hash-chained with a KMS key.
7. **Agent to agent.** Section 3.

The principle: **the model writes, code decides.** No control depends on the model
behaving. A prompt injection that fully succeeds still cannot widen access, because access is
computed from the token and the role table before the model is called.

## 3. Agent-to-agent communication

There are two ways one agent reaches another. Both keep the human as the subject.

| | Hand-off | Link (ask) |
|---|---|---|
| What happens | The person moves to another agent | One agent asks another a question mid-turn and keeps the conversation |
| API | `POST .../sessions/<id>/handoff` | A tool `ask_<target>` the source agent's model may call |
| Set up by | Any two registered agents | `Platform.link("triage", "access_review", roles=["analyst"])` |
| Target session | Stored; the person continues there | Temporary; exists for one question |
| Target's access | The person's role on the target | The person's role on the target, **read scopes only** |

### The rules, and why each exists

1. **The subject never changes.** The target runs as the same person, tenant and role. An agent
   has no access of its own to lend. This is the answer to the confused-deputy problem: agent A
   cannot be used to reach something the person could not reach by asking agent B directly.
   The person is taken as they are in this request, with the scopes of the token just presented,
   not as they were when the session was opened.
2. **The target applies its own role table.** If the person's role is not allowed on the target,
   the answer is a refusal. The source agent's permissions are irrelevant.
3. **The chain is in the grant.** Each grant carries `act` claims (RFC 8693) naming every agent
   the request passed through.

   ```json
   {"sub": "ana", "tenant_id": "sec_alpha", "sid": "sec_alpha.<session>",
    "aud": "access_review-tools", "scope": "access:read",
    "act": {"sub": "access_review", "act": {"sub": "triage"}},
    "exp": "<now + 5 minutes>", "jti": "<random>"}
   ```
4. **A grant opens one agent's tools only.** The audience is `<agent>-tools` and the actor must
   match. Triage's grant opens none of access review's tools, and the support bot's grant opens
   no kit tool.
5. **No loops, bounded depth.** A request cannot return to an agent already in its chain, and a
   chain goes at most three calls deep, by question or by hand-off. Two agents linked in both directions cannot ping-pong.
6. **A question is a read.** A linked question gets the target's read scopes only. Without
   this, text planted in an alert could steer one agent into changing something through another.
7. **The answer is data, not instructions.** It returns as a tool result and goes through the
   same screen as any tool output before the source agent's model reads it. One agent cannot
   prompt-inject another.
8. **Identity is re-checked at every hop.** An expired or revoked session cannot hand off or
   ask, and a session locked after repeated refusals cannot ask.
9. **A hand-off is safe to resend.** It takes a `msg_id`; the same one returns the same
   session.

### One linked question, step by step

```
 analyst ──token──> Agent API ──> triage agent
                                   │ model: call ask_access_review("what can user_x reach?")
                                   │ kit: revoked? ── mint grant (aud triage-tools) ── verify
                                   ▼
                          access review agent   (same person, its own role table, read only,
                                   │             chain = [triage])
                                   │ model: call get_identity_access
                                   │ kit: mint grant (aud access_review-tools, act chain) ── verify
                                   ▼
                          answer ──> screened ──> returned to triage as tool data
```

### What is still weak here

- The agents run in one process and call each other in memory. Across services, the same grant
  would travel over the network; the tool pod already does this for tools, not yet for agents.
- A question the target refuses does not count toward the asking session's lockout. Probing
  through a link is capped only by the per-turn tool call limit.
- There is no per-agent workload identity (for example SPIFFE). The grant names the agent, but
  the agent does not prove itself with its own credential.

## 4. Tools: three levels of trust

| Level | How it runs | Stops |
|---|---|---|
| Trusted | In the agent's process | Nothing beyond the kit's checks |
| Careless | `sandboxed(...)`: a child process with an empty environment, a time limit and resource limits | Hangs, crashes, runaway output, leaked environment variables. **Not** hostile code |
| Untrusted | `remote(...)`: a pod of its own | Hostile code: no cloud role, no service account token, no way out (not even DNS), its own OS user |

The tool pod trusts only the grant. It holds the **public** half of the grant key, so it can
check a grant and can never make one. It verifies signature, audience, agent, tenant, session,
person, expiry and the tool's scope by name, and gives the tool only what the grant proves.
There is no shared secret anywhere in the cluster.

Limits: the call is plain HTTP inside the cluster, a grant can be reused until it expires
(five minutes), and the manifest has never been applied to a real cluster.

## 5. Reliability that is also security

- **A turn runs once.** The session is leased; the lease is renewed before each model call; the
  commit is compare-and-swap. A resend with the same `msg_id` returns the stored answer.
- **A write runs once.** Each write tool call is journaled before it runs, under its place in
  the message. If the message is run again, the tool is not called a second time, whatever its
  first outcome, and a rerun that asks for a different change at that place is refused. This
  covers reruns of one message, including one taken over from a pod that died. It does not make
  the tool itself idempotent: a new message that asks for the same change makes it again. Each
  answer from the journal is a security event; a write whose outcome is unknown is a
  high-severity one and needs a person to check the system of record.
- **Fail closed.** If revocation cannot be checked, the caller is treated as revoked. An approver
  that errors has not approved.
- **Same error for "not yours" and "does not exist".** Another tenant's session returns 404, so
  an attacker cannot learn which ids are real.

## 6. What is missing

| Gap | What is true today | The next step |
|---|---|---|
| Never deployed | Verified offline with a scripted model and synthetic data | Run it in a real account with a live model and a red-team pass |
| No scale evidence | Multi-process durability tests, no load numbers | Load test the API and the session store; publish p50, p99 and the breaking point |
| HTTP and SQS only | No gRPC, no streaming log | gRPC for agent-to-agent and tool calls with the grant as call credentials; a durable log for the security event stream |
| No API contract | Routes are documented in prose | An OpenAPI file, checked in CI |
| Keys rotated by hand | KMS keys, manual rotation of signing keys | Scheduled rotation, keeping the previous public key for the grant lifetime (the verifier already supports it) |
| One process for all agents | Agents share a process and an event stream | An agent per deployment with its own workload identity |
| Plain HTTP inside the cluster | Load balancer to pod, and agent pod to tool pod | Mutual TLS between pods |
| The agents' answer check is narrower than the support bot's | A sentence that names a record is held to that record for numbers and listed value words, when the tool declares a `key`. Dates and money are checked against the whole turn, plain prose with no id, number or listed word is not checked, and there is no check that every field asked for was answered | Run the support bot's financial verifier on agents that answer about financial records; bind dates and money to the record too |
| A replayed write has no result | The journal stores no tool results, so a rerun says a change was made but not what it returned (a new record's id, say) | Store the screened result with the journal entry, sealed like session state |
| Unknown writes are settled only where the tool can ask | A tool with `Tool.outcome` asks the system that makes the change, by the write's key; a tool without one leaves the write unknown, listed by `AgentService.unknown_writes()` for a person | An `outcome` for every write tool, and a job that works through the list |
| The write key is only as good as the system that takes it | The platform hands every write a stable key, and stops its own reruns; a change is made twice only if the lease is lost mid-call and the downstream system ignores the key | Require write tools to pass the key on; test each against its system of record |
| Calls at the same moment in one tool pod are not separated | A pod serves only its own tenants and a call's files are removed when it ends, but two overlapping calls run as one user: they can see each other's files, and one process can read another's memory where the kernel allows | One call at a time per pod today; a fresh pod or microVM per call later |

## 7. Questions and short answers

**How does one agent authenticate to another?**
It does not act as itself. It carries the user's identity in a short-lived signed grant that
names the agent chain. The target checks the grant and applies its own rules to the person.

**What stops a prompt injection in one agent from abusing another?**
Three things. The question to the second agent runs with read scopes only. Its answer comes back
as screened data. And it decides access from the person's role, which injected text cannot change.

**Why not give each agent a service account with broad access?**
Then every agent is a confused deputy: whoever can talk to it borrows its access. Tying every
tool call to the person, with the agent named as the actor, keeps the damage one request can do
within one person's permissions.

**Where do the keys live?**
Grants are signed inside KMS and verified with the public key. Data is sealed with keys bound to
tenant, session and purpose. Pods hold no static secrets and have no internet route.

**What does a tool that turns hostile get?**
In a tool pod: its own code, the arguments of the call, and what the grant proves about the
caller. No cloud role, no token, no route out, no signing key. It can also leave a file for its
own next call, so it can mix what it was given across calls unless each tenant has its own pod.
