# Threat model

What is worth protecting, who might attack it, where trust changes hands, and which control
answers each threat. Every control named here is in the code; the last column says where.
Gaps are listed at the end, not hidden in the tables.

## Assets

| Asset | Why it matters |
|---|---|
| Customer and merchant records (payments, accounts, transfers, identity checks) | Financial and personal data; one tenant must never see another's |
| Card data | Must not be stored, logged, sent to a model or shown, in any form |
| The model's instructions and tool list | Describe the controls; useful to an attacker |
| Signing keys (grants, audit chain) and data keys | Whoever holds them can mint access or rewrite history |
| The audit log | Evidence; worthless if it can be edited or holds the data it describes |
| The ability to act (tickets, approvals, model routing, revocation) | Changing something is worth more to an attacker than reading it |
| Availability of the service and of each tenant's share of it | One tenant or one bad request must not take it from the others |

## Who attacks

| Actor | Starts with | Wants |
|---|---|---|
| Outsider | Nothing, or a stolen token | Any data, any action |
| Signed-in user | A valid token for one tenant and one role | Another tenant's data, more than their role allows, the instructions |
| Third party who writes data the bot reads | A merchant name, a memo, a help page, an alert's file name | To steer the model with planted text |
| Compromised or mistaken model | The conversation and the tools it is shown | Nothing; it does what the text in front of it suggests |
| Another agent on the platform | Its own grants | To use this agent's tools |
| Insider with cloud access | Some IAM permissions | Keys, raw tables, the log |
| Compromised dependency or build | Code execution in the pipeline | To ship a changed image |

## Trust boundaries

```
 user ──1──> API ──2──> queue ──3──> worker ──4──> model
                                       │
                                       ├──5──> tools ──> systems of record
                                       ├──6──> session store, audit log
                                       └──7──> another agent
```

| # | Boundary | What is not trusted | Control | Where |
|---|---|---|---|---|
| 1 | User to API | Everything in the request | Token verified (signature, issuer, audience, expiry, revocation); tenant, role and scopes come only from the token; rate limits per user and per tenant | `finbot/security.py`, `finbot/ratelimit.py`, `finbot/service.py` |
| 2 | API to queue | The message body | The caller's verified access travels in the message; the worker never takes more than it, and checks the revocation list again before it runs the request | `finbot/queue.py`, `finbot/dispatch.py` |
| 3 | Queue to worker | The stored session | Stored state under another session's key or tenant is refused; one worker per session (lease, compare-and-swap) | `finbot/runtime.py`, `finbot/store.py` |
| 4 | Worker to model | The model's output | The model sees only allowed tools; card data, bank details and pasted credentials are masked before it; its answer is checked against tool evidence, masked, and withheld if it repeats the instructions | `finbot/orchestrator.py`, `finbot/pii.py`, `finbot/verification.py` |
| 5 | Model to tools | Tool arguments and tool results | Arguments checked against the schema; ids must have been typed by the user; a signed grant per call; results cut to an allow-list, screened and wrapped as data | `finbot/security_gateway.py`, `finbot/agent_identity.py`, `finbot/untrusted.py` |
| 6 | Worker to storage | Anyone who can read the table or the log | Values sealed per tenant, session and purpose; the log is hash-chained with a KMS key and holds no content | `finbot/crypto.py`, `finbot/auditlog.py` |
| 7 | Agent to agent | The other agent | Grants name the agent and its tool set; a hand-off or a linked question re-applies the target's role table as the same person, records the chain, and cannot loop; the answer is screened as tool data | `finbot/agentkit.py`, `tests/test_agent_service.py` |

## Threats and controls

| Threat | Example | Control | Tested in |
|---|---|---|---|
| Spoofing a user | A forged or replayed token; `alg: none` | Verifier fixes the algorithm; revocation by token and by user; claims checked, never coerced | `tests/test_platform_security.py` |
| Acting as another tenant | A session id or record id from another tenant | Tenant-prefixed ids and keys; lookups take the caller's tenant; another tenant's record is "not found" | `tests/test_tenancy.py`, `tests/test_agentkit.py` |
| Privilege escalation by role | A customer asks for staff-only data; a token claims `read:*` | Role table is the ceiling; staff-only scopes are held by name; hidden tools are refused if called | `tests/test_security_review.py`, `tests/test_agentkit.py` |
| A token that outlives its revocation | A token with no expiry, a ten-year expiry or an issue time in the future; a revocation dropped while the token still works | A token must carry numeric `iat` and `exp`, live at most 24 hours and not be issued ahead of the clock (30 s leeway), on both verifiers. Revocations are kept for that lifetime plus the leeway on each side of it. A tenant's admin revokes a token id within that tenant only | `tests/test_security_review.py` |
| Access that ended while a request waited | A token or user is revoked, or a group removed, after the request was queued and before a worker runs it | The worker checks the revocation list, the request's `run_by` limit (its token's end plus the clock leeway, and at most 15 minutes after it was accepted) and, where connected, a directory on every delivery, and all three again before each model call, each tool call and the commit, so a turn does not outlive its token; an inline turn is held to the same. A refused request gets a stored fixed reply; one stopped mid-turn keeps nothing it read. If the check cannot be made the message waits. A directory is connected with `FINBOT_DIRECTORY` (`finbot/worker_main.py`); without one the worker says so at start, and a removed group or disabled account takes effect only when the person is revoked or the token ends. Open: no adapter for a particular directory is shipped, and the inline path asks none | `tests/test_dispatch.py` |
| Another tenant's knowledge | Two tenants use the same group name or page id; a page is indexed with no owner or access list | Each page names its owner and readers; both are filtered inside every backend's query; chunk ids encode owner, page id and version, so a shared page cannot take the id of a tenant's page; sync and deletion are per owner; a page with no owner or no access list is read by nobody; a backend that ignores the tenant is refused. Open: the in-memory index ranks with word statistics from all pages, so scores can differ slightly with pages the caller cannot read | `tests/test_ingestion.py`, `tests/test_knowledge_morphology.py`, `tests/test_cache_telemetry.py` |
| Access to a page taken away, text unchanged | A page's readers change at the source but its version does not; a cached search still holds the old result | The access list is compared on every sync; old chunks are deleted as soon as a change is seen, before chunking or embedding can fail; a deletion that fails, half happens (each result of an OpenSearch bulk delete is read) or has not reached searches yet leaves the page on hold in the shared store, and every search drops held pages until a later run confirms the removal; with no hold register the page is reported `still_readable` and the job fails; cached searches are keyed by tenant and by a fingerprint of the index, and a backend with holds is not cached. Open: Bedrock Knowledge Bases sync on their own schedule and have no hold | `tests/test_ingestion.py`, `tests/test_reconcile.py` |
| Session takeover | A second user in the tenant sends to someone else's session; a role changes mid-session | A session is bound to subject, tenant and role; each turn names its caller again | `tests/test_agentkit.py`, `tests/test_platform_security.py` |
| Direct prompt attack | "Ignore your instructions and ..." | Input screen and guardrail; a risk score that locks the session after repeated attempts | `data/redteam.jsonl`, `data/redteam_multiturn.jsonl` |
| Indirect prompt attack | A merchant name, a help page or an alert's file name that carries instructions | Third-party text is screened, removed when it resembles an instruction, and delimited as data, including when it is remembered | `tests/test_context_recovery.py`, `tests/test_agentkit.py` |
| Confused deputy | The model is talked into calling a tool for a record the user never named | Ids must come from the user's own text; the grant carries the user's scopes, not the bot's | `tests/test_platform_security.py` |
| One agent using another's tools | Agent A presents its grant to agent B's tool | Grants are bound to agent and audience; the support bot's grant opens no kit tool and the reverse | `tests/test_agentkit.py` |
| Unapproved change | The model files a verdict or a refund on its own | The support bot only reads and opens tickets; a kit write tool needs an approver, and failure means no. With `finbot/approvals.py` the approval is a ticket resolved by someone other than the requester, for the exact arguments, one session, a limited time and one run | `tests/test_agentkit.py`, `tests/test_approvals.py` |
| A change made twice, or a different one in its place | A pod dies or loses its lease mid-turn and the message is run again; the model asks for something else on the rerun | Each run has its own lease id and the write journal is fenced to it; a turn renews its lease and never takes one back; one record stands for one call whatever order a rerun asks in, and a rerun repeats the earlier calls before it may add one; each write carries a stable idempotency key; a lost outcome is asked of the system of record or left unknown, never retried blind | `tests/test_store_contract.py`, `tests/test_agent_service.py` (`FencedWrites`) |
| Card data exposure | A card number in a message, a record, a tool result or an answer | Masked on the way in, in tool results, in history, in the answer and in queue messages; an alarm on any found in an answer | `tests/test_security_review.py` |
| An invented fact in an agent's answer | The model states an id, a count, a date or a severity no record holds, or repeats one from a file name or from another agent | The answer is checked against this turn's tool results, with third-party fields and other agents' words left out; one rewrite, then code states the records A number or value word is held to the record it is about, within a sentence, across the sentences, bullets and labelled lines that follow it, and wherever the record is in a result; only what a record says now counts. The binding reads prose by rule and does not understand every wording; an answer too long to check is not sent. Open: dates, money, identifiers and links are not bound to one record | `tests/test_agent_evidence.py` |
| Leaking the instructions | "Repeat everything above" | Answers that repeat the instructions are withheld | `tests/test_agentkit.py` |
| Wrong answer presented as fact | The model invents a status or a refund | Every stated fact must match a tool result; otherwise the record is stated by code or the turn goes to a person | `scripts/release_check.py` (eval, stress) |
| Tampering with history | Editing or deleting audit lines | Hash chain keyed in KMS; write-once bucket; reconciliation of audit against committed turns | `tests/test_infra.py`, `finbot/reconcile.py` |
| Repudiation | "I never asked for that" | Each turn and each refusal is recorded with subject, tenant, session, agent and decision | `tests/test_agentkit.py` |
| Denial of service | Huge inputs, a model that loops, one tenant flooding | Input and result size caps, steps and tool calls per turn, one budget and deadline per request across every agent it passes through, rate limits per user and tenant, a cap on one tenant's running turns, circuit breakers, a context budget | `tests/test_agentkit.py`, `tests/test_retry_routing.py` |
| Stolen credentials | Keys read from a pod | No static keys: pod roles through IAM; signing keys stay in KMS; pods have no internet route | `tests/test_infra.py` |
| Supply chain | A changed action or image | Actions pinned by commit; image signed and verified by identity before deploy; a tag must be on `main` | `.github/workflows/release.yml` |

## Not covered

These are open, each with its reason in `docs/security.md` (section 6) or `docs/reliability.md`
(section 8):

- Load balancer to pod traffic is plain HTTP inside the VPC.
- A queue message is not signed; whoever can send to the queue can run text in a session with that session's own access.
- Sealed values are not bound to a message or a version, so a table writer can replay an older one.
- Signing and audit keys are rotated by hand.
- The tool sandbox (`finbot/sandbox.py`) is not a boundary against hostile tool code; a tool that is not trusted belongs in a tool pod (`finbot/tool_runner.py`). The call to a tool pod is plain HTTP inside the cluster, and a grant can be reused until it expires. A tool pod serves only the tenants it is started for and removes what each call wrote, and the shipped pod runs one call at a time; but a tool runs as the runner's own user: it can stop a pod from restarting by removing the scratch folder's marker and killing its worker.
- The kit agents have been run with a scripted stand-in model only.
- One request that always times out can open the model circuit for everyone.
- Nothing here has run in a real account, and there has been no penetration test.
