# Engineering principles

Rules this codebase holds to, written so that a person or a coding agent can apply them to the
next change without rediscovering them. Each one names the failure it prevents, where finbot
applies it, and the test that keeps it true. They are general: nothing here depends on finbot's
domain, and the same rules fit any service where a model calls tools for a signed-in person.

If you are an agent working in this repository: read section 1 before you change code, find
the principle that covers your change in sections 2 to 6, and finish with section 7.

## 1. How to decide

1. **Name the failure first.** State the input, the timing and the wrong outcome ("a token is
   revoked while its message waits in the queue, and the worker still runs it"). A change with
   no nameable failure is not a fix.
2. **Fix it where the invariant lives.** If two callers need the same guard, the guard belongs
   in what they both call (the store, the consumer, the pipeline), not in each caller.
3. **Prove it with a test that fails without the change.** Write the test from the failure
   statement, on every adapter that implements the port (`tests/test_store_contract.py` runs one
   contract on SQLite and on DynamoDB).
4. **Say what is still open.** A control that covers part of a problem is described as that
   part. Gaps are listed in [agent-platform-security.md](agent-platform-security.md) section 6
   and [threat-model.md](threat-model.md), with the next step for each.

## 2. Identity and access

| Principle | Failure it prevents | In finbot | Held by |
|---|---|---|---|
| **Authority is checked when it is used, not when it was granted.** A check made at the door is stale by the time the work runs. | Access removed while a message waits or a turn runs is still used | The queue consumer checks the token's end, a fresh revocation read and the person's current access before a turn (`finbot/queue.py`); the worker checks all of them again before every tool call, model call and commit (`finbot/runtime.py`, `TurnRevoked`), so a turn never outlives its token | `tests/test_dispatch.py` |
| **Authority has an end, and the work stops there.** Revocation is someone's decision; expiry is the token's own. Check both wherever you check either, and never hand on a credential that lasts longer than the one you were given. | A slow model call runs past the token's end and a tool still runs; a delegated grant outlives the caller | `Agent._ended` (expiry, then revocation) before each model round, tool call and answer; `GrantIssuer.mint(not_after=)`; `Caller.token_expires` goes with a question to another agent | `tests/test_agentkit.py` (`Identity`), `tests/test_agent_service.py` (`WhatIsKept`) |
| **Not knowing is a refusal.** If the system that answers "may they?" is down or slow, the answer is no, and the work can be retried. | An outage becomes access | `AccessUnknown` leaves the message for a later attempt; a failed revocation read refuses | `tests/test_dispatch.py` |
| **A refusal says one fixed thing.** The reason goes to the audit trail, never to the caller. | A refusal message tells an attacker which check failed | `replies.SIGN_IN_AGAIN` with `blocked_by="identity"` | `tests/test_dispatch.py` |
| **A deny list must outlive what it denies.** Keep a revocation until the longest token it can apply to has expired, plus clock leeway on both sides. | A revoked token works again after the revocation is cleaned up, or on a pod whose clock is behind | Retention uses `exp + LEEWAY_S` and the maximum token lifetime (`finbot/security.py`) | `tests/test_security_review.py` |
| **Scope every identifier by tenant.** An id chosen by one tenant must not name anything in another. | Two tenants' token ids or document ids collide, and one overwrites or revokes the other's | Revocations are keyed `tenant/jti`; knowledge ids come from `knowledge.chunk_id()` | `tests/test_security_review.py`, `tests/test_ingestion.py` |
| **Pass only what was proven.** What a tool is told about the caller comes from the verified grant, not from the request body. | A caller claims a role or scope in the body and the tool believes it | `finbot/tool_runner.py` builds the caller from the grant; the write key travels separately and proves nothing | `tests/test_tool_runner.py` |

## 3. Data ownership

| Principle | Failure it prevents | In finbot | Held by |
|---|---|---|---|
| **Every stored thing has an owner and a reader list, and the filter runs in the store.** Filtering after retrieval leaks through ranking, counts and caches. | A search returns, ranks by or caches another tenant's page | `tenant_id` and `access` on every page; `knowledge.visible()`; vector stores take `groups` and `tenant` in the query; `require_tenant_aware()` refuses a store that cannot filter | `tests/test_ingestion.py`, `tests/test_security_review.py` |
| **Removing access must not depend on anything that can fail.** Narrowing who can read is done first and on its own, never as a side effect of re-indexing. | The embedding service is down, so a page whose access was removed stays readable | The ingestion pipeline applies access changes before embedding and reports `access_changed` and `still_readable` (`finbot/ingestion/pipeline.py`) | `tests/test_ingestion.py` |
| **A removal is done when it is confirmed, and enforced until then.** A delete that was sent is not a delete that happened: read each result, and keep the thing out of reach until a check shows it is gone. | A bulk delete answers 200 while single deletes were refused, and the page stays searchable | OpenSearch delete results are read (`DeleteFailed`); the page is put on hold in the shared store before the delete and every search drops held pages until a later run confirms it (`finbot/ingestion/holds.py`) | `tests/test_ingestion.py` (`Withheld`, `OpenSearchDeletes`) |
| **Wiring is part of the control.** A check that exists but is not connected in the process that runs is not in force; the entry point is tested, and says at start what it is not checking. | A unit-tested callback is never passed in production | `worker_main.consumer_factory` connects the directory named by `FINBOT_DIRECTORY`, refuses to start without one under `FINBOT_REQUIRE_DIRECTORY=1`, and otherwise warns | `tests/test_dispatch.py` (`Wiring`) |
| **A cache key holds everything the answer depends on.** If you cannot name the version of the data, do not cache. | A cached answer outlives an access change or crosses tenants | Cache keys carry the tenant and a content fingerprint; no fingerprint means no caching (`finbot/cache.py`) | `tests/test_cache_telemetry.py` |
| **Shared data is marked shared on purpose.** Missing owner or access means nobody, never everybody. | A page with no access list becomes public | `SHARED = "*"` and `PUBLIC = "*"` are written explicitly in `data/kb_pages.json` | `tests/test_ingestion.py` |
| **An id that anything deduplicates on covers the tenant.** Whatever part of it the caller chooses is not unique across tenants. | One tenant's message id makes another tenant's message, or its dead letter, disappear as a repeat | `queue.dedup_id` and `queue.dlq_dedup_id` hash tenant, session and message id | `tests/test_deployment.py` (`FifoDeadLetter`) |

## 4. Writes that happen once

| Principle | Failure it prevents | In finbot | Held by |
|---|---|---|---|
| **A run has its own identity; a worker is not a run.** The lease is held by one execution of one request. | Two threads of one process, or a retry on the same pod, pass for each other and both write | `AgentService._run_id()`; the lease, the turn and the journal are written as that run | `tests/test_agent_service.py` (`FencedWrites`) |
| **Check the lease in the same transaction as the write it guards.** A check followed by a write is a race. | A run that was taken over records a write, or overwrites what its successor recorded | `begin_action` and `finish_action` take `owner` and are refused with `StaleWrite` unless that run holds the lease (`finbot/store.py`, `finbot/store_dynamo.py`) | `tests/test_store_contract.py` |
| **Name a write by what it is, not by where it came.** The record's id is a hash of the tool, the arguments and which repeat of that call it is. A model does not ask in the same order twice. | A rerun asks for something else first, the original call lands at a new position and runs again | One journal record per call; a rerun finds it in any order, and must repeat the earlier calls before it may add one (`AgentService._once`, `store.actions_of`) | `tests/test_agent_service.py` |
| **Renewing is not claiming.** A run that holds a lease extends it; it never takes one. Once anyone else has owned the session, the first run is over. | A stalled run takes the lease back after its successor released it, and writes to a session that has moved on | `store.renew(session, run, lease_s, version)` is refused unless the run is still the owner and the session is at the version it loaded | `tests/test_store_contract.py`, `tests/test_agent_service.py` |
| **A fence stops your own code; an idempotency key stops the other system.** The lease check and the tool call cannot be one step, so the system that makes the change is given a stable key and is the last line. | The lease is lost while the tool is running and the change is made twice | The journal's id for the write is the tool's key: `write_key()` in process, `"key"` to a tool pod, `caller["write_key"]` in a sandboxed child | `tests/test_agent_service.py`, `tests/test_tool_runner.py` |
| **A failure to record is not a failure to act.** If the change was made and the note about it could not be written, the outcome is unknown, never "failed". | The journal write fails after the tool ran and the caller is told nothing happened | `AgentService` reports `write_outcome_unknown` and stops the turn; a run that is only late may still record its own write (`finish_action`, owner without a live lease) | `tests/test_agent_service.py`, `tests/test_store_contract.py` |
| **Unknown is a state, not an error to retry.** When nobody recorded how a write ended, do not repeat it; ask the system that made it, by key. | A timeout is read as "not done" and the change is made again | Status `unknown`; `Tool.outcome(caller, key)` settles it as done, not done, or never received (only then is it made, under the same key); `AgentService.unknown_writes()` lists what is left for a person | `tests/test_agent_service.py` |
| **Ownership ends by takeover, not by the clock.** A run that still owns the session at the version it started from may record its write and commit, however late it is. | A slow model call outlasts the lease and the turn can never commit; a write made just before the session's expiry is never recorded | `SessionStore.commit_turn`, `finish_action(live=False)` and `_row(held_by=)`, the same in `store_dynamo.py` | `tests/test_write_path.py` |
| **Check again after waiting for a person.** Whatever was true before an approval was asked for is re-read after it: the caller's access and the session's owner. | An approver takes a minute, another run takes the session, and the first run still makes the write | `Agent._call` (`ended`, `hold`) | `tests/test_write_path.py`, `tests/test_agentkit.py` |
| **Only "I did not run it" means not made.** A refusal from the far side before it ran is a refusal; any other missing reply is unknown. Keep the caller's timeout longer than the far side's wait plus its work. | A busy tool pod's 503 is journaled as an unknown write; a call the agent gave up on still runs | `tool_runner.remote` (`NOT_RUN`), `ToolRunner(wait_s=3)` | `tests/test_write_path.py`, `tests/test_tool_runner.py` |
| **A turn that changed something says so, however it ends.** | A token runs out during a write; the turn answers "sign in again" and the person makes the change a second time | `Agent._loop` (`ended_now`, `CHANGED_THEN_ENDED`) | `tests/test_write_path.py` |

## 5. Secrets and the network

| Principle | Failure it prevents | In finbot | Held by |
|---|---|---|---|
| **No secrets in the cluster.** Keys stay in the key service; pods ask it to sign and can only verify. | A compromised pod can mint grants or rewrite the audit trail | `finbot/keys.py`; `FINBOT_REQUIRE_KMS_KEYS=1` refuses env-var keys and local key rings | `tests/test_keys.py`, `tests/test_infra.py` |
| **No route out unless one is needed.** Pods reach named endpoints only. | Data leaves through a tool or a compromised dependency | Isolated subnets, no NAT, security groups limited to VPC endpoints (`infra/cdk/finbot_stack.py`) | `tests/test_infra.py` |
| **Code you did not write runs somewhere it can do little.** | A tool reads the agent's credentials or another session | `finbot/sandbox.py` (own process, empty environment, limits) and the tool pod (no role, no token, no egress) | `tests/test_agent_service.py` (`Sandbox`), `tests/test_tool_runner.py` |
| **Isolation you rely on is enforced by the component, not by how it is deployed.** If two tenants must not share a process, the process refuses the second one. | A routing mistake sends one tenant's call to another tenant's pod, and it runs | `FINBOT_TOOL_TENANTS`: a tool pod refuses a valid grant for a tenant it does not serve; `sandbox.Scratch` removes what a call wrote before the next one; `FINBOT_TOOL_ONE_AT_A_TIME` makes a pod run one call at a time, so two calls never meet | `tests/test_tool_runner.py` |
| **Cleanup trusts nothing the cleaned-up code could set.** Not a name, not a permission, not a link. And cleanup that fails stops the next piece of work, not the one that finished. | A tool names a folder like a live worker's, or makes it unreadable, and its files reach the next call; or a bad name makes every later call fail | The sweep keeps only folders of this server's other workers (a live process with the same parent), opens a folder before removing it, never follows a link and never raises; what it could not remove refuses the next call | `tests/test_tool_runner.py` (`ScratchFolders`) |
| **Every call to another system has a deadline, set in one place.** A default is someone else's choice: an SDK's is usually longer than your turn. | One slow dependency holds a turn past its deadline and a message past its visibility, so a second worker picks it up | `finbot/aws.py` makes every AWS client with connect and read timeouts and counted attempts; the directory lookup has 5 s and "no answer" is "unknown", never "allowed" | `tests/test_aws.py` (a test fails if a client is made anywhere else), `tests/test_dispatch.py` (`Directory`) |
| **A budget belongs to the request, not to each thing that serves it.** Limits per component multiply when components call each other. | An agent asks a second agent, which asks a third, and each spends its own full allowance of model calls | `agentkit.RequestBudget`: model calls, tool calls and a deadline made by the first agent and drawn on by every agent it asks; the first agent's hold on the session goes with it | `tests/test_agentkit.py` (`AgentToAgent`) |
| **Limit what one tenant can hold, not only how often it asks.** A rate limit counts arrivals; slow work piles up underneath it. | One tenant's slow turns fill the process and everyone else waits | `AgentService(tenant_turns=)`: turns of one tenant running at once in a process; the next is told to retry (429) | `tests/test_agent_service.py` (`TenantShare`) |
| **A process that runs for days keeps nothing per request.** | A list appended on every message grows until the pod is killed | `QueueConsumer` keeps the last 100 results, the worker process none; results go to the store | `tests/test_dispatch.py` (`Retention`) |

## 6. What the model may say and do

| Principle | Failure it prevents | In finbot | Held by |
|---|---|---|---|
| **Text from outside is data.** Help pages, tool results and user messages are screened and never treated as instructions. | A planted page tells the model to call a tool | `finbot/untrusted.py`; the red team in `finbot/redteam.py` | `scripts/release_check.py` (red-team gate) |
| **Mask before the first copy, with the widest scanner you have.** A narrower one on the way in and a wider one on the way out means the secret is already stored. | A pasted token reaches the model and the saved conversation because input used the card-data masker and only output used the full scan | Agent input goes through `dlp.scan` before the model, history and journal (`agentkit._ask`, `AgentService.send`) | `tests/test_agentkit.py`, `tests/test_agent_service.py` |
| **Enforce every constraint you let someone declare, or refuse the declaration.** | A tool author writes `maxLength` or a nested schema, the validator skips it, and the handler gets what it was promised it would not | `security_gateway._check_args` validates the whole supported schema; `schema_problems` refuses any other keyword at registration | `tests/test_agentkit.py` (`Specs`, `ToolCalls`) |
| **A stated fact must come from a record.** Otherwise code states the record, or a person takes over. | The model invents a status or an amount | The evidence checks in `finbot/agent_evidence.py` and the verification layers ([verification/layers.md](verification/layers.md)) | `scripts/release_check.py` (eval gate) |
| **Evidence is the current state of a record, bound to the record it is about.** Keep one copy per record, latest read wins, and check each claim against the record it names, not against everything read. | An answer swaps two records' values, attributes one record's value to another through "it", a bullet, a label or "so is", or repeats what a record said before it changed | `agent_evidence.current()` and the per-claim binding in `agent_evidence.check()`; the fallback states the same copies | `tests/test_agent_evidence.py` |
| **Every decision the platform makes in place of the model is an event.** | A refusal or a replay happens silently and nobody can reconstruct it | `SecurityEvents`: `write_not_repeated`, `write_outcome_unknown`, `write_outcome_settled`, `write_made_after_unknown` | `tests/test_agent_service.py` |
| **Logs name who and which, never what.** No arguments, results or message text in a log line. | Personal or financial data lands in logs | One line per tool call with tenant, session, agent and grant id | `tests/test_tool_runner.py` |

## 7. Before you say a change is done

- `python -m unittest discover -s tests`, `python -m ruff check .` and `python -m mypy finbot`
  are clean, then `python scripts/release_check.py` passes ([release.md](release.md)).
- A new behaviour has a test on every adapter of the port it touches.
- Saved results under `results/` still match. They belong to published papers: if a change
  would alter one, change the design instead (ids of shared pages were kept as they were for
  this reason).
- `CHANGELOG.md`, the doc that describes the area, the gap tables and the test counts in
  `README.md`, [requirements.md](requirements.md) and
  [technical-design.md](technical-design.md) say what the code now does.
- Changes to a stored format, the HTTP API or a security guarantee are called out under
  "Upgrade notes" in the changelog.
- Only synthetic data. No real names, companies, systems or volumes in code, docs or tests.
