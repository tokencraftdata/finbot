# Changelog

All notable changes to finbot. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [semantic versioning](https://semver.org/) as defined in
[docs/release.md](docs/release.md): a change to stored data formats, the HTTP API or a security
guarantee is called out under "Upgrade notes".

## [0.4.0] - Unreleased

Release candidate. Verified offline only (scripted model, synthetic data); not deployed.

### Added
- NAACL demo (synced from the public soovadeep/finbot-demo release 1.0.0, including Apurba's
  merged evaluation and paper revisions): the conversation carries the customer's question
  through confirmation; `finbot/requested_fields.py` requires single-record answers to cover each
  requested field or state its absence; hedges stay with their clause; every demo answer is
  labelled with its writer; optional `FINBOT_SEMANTIC_VERIFICATION=llm` evidence review; fresh
  30-answer LLM study in `results/naacl2027/fresh-llm-v1/`.
- Twelve domain plug-ins (accounts, transfers, KYC, lending, cards, onboarding, disputes,
  mortgages, BNPL, insurance, subscriptions, card payments), selected with `FINBOT_DOMAINS`.
- Value provenance: facts in an answer must come from fields our own systems set.
- Security gateway: schema checks on every tool call, deny/approve rules (`FINBOT_TOOL_POLICY`),
  human approval for held calls, a behaviour monitor, and one security event stream.
- Multi-tenant isolation: tenant-prefixed session ids, tenant-bound encryption, per-tenant
  credentials enforced with IAM `LeadingKeys`, rate limits shared across pods.
- Queue dispatch (`FINBOT_DISPATCH=queue`): the API enqueues and waits; workers run turns.
- Turn cancellation (`POST /v1/sessions/{id}/cancel`).
- Cache for help-page searches and model health (memory or Valkey/Redis); never records.
- AI observability: OpenTelemetry GenAI spans without content.
- Reconciliation jobs: tickets vs systems of record, audit log vs committed turns, help-page
  index vs source; weekly full sync.
- Durability test with real processes (`scripts/durability_test.py`), load test, release gate
  (`scripts/release_check.py`), architecture decisions, requirements traceability, paper.

- Signing keys that never leave KMS (`finbot/keys.py`): delegation grants signed ES256 with a
  KMS P-256 key (tool services verify with the public key), audit records MACed with a KMS HMAC
  key. `FINBOT_REQUIRE_KMS_KEYS=1` refuses env-var keys, shared auth secrets and local key rings.
- No internet egress from pods: isolated app subnets with no NAT, pod security groups limited to
  VPC endpoints (now including ECR and OpenSearch), and an S3 mirror of the identity provider's keys.
- Claim binding: values in a clause must come from the record it names (PR 9); tokens without a
  subject cannot start sessions and sessions without an owner are refused.

- Agent kit (`finbot/agentkit.py`): an `AgentSpec` and its `Tool`s are all a team writes to get
  an agent with the same identity, least-access, grant, tenancy, screening, masking, limit and
  audit controls as the support bot. Two security agents are built on it with synthetic data
  (`finbot/agents/secops.py`: alert triage and access review; `python scripts/secops_demo.py`).
- Identity for kit agents: each turn names its caller again; a different person, tenant or role,
  a revoked token or user, and an idle or old session are refused; revocation is checked before
  each round of tool calls.
- Agent-to-agent identity: grants name the agent and its tool set, so one agent's grant opens no
  other agent's tools; a hand-off keeps the person, re-applies the target's roles and records
  the chain of agents in the grant.
- Agents as a service (`finbot/agent_service.py`): one HTTP API for every agent on a `Platform`
  (`/v1/agents`, sessions, messages, hand-off). Agent sessions are kept in the session store with
  the same lease, journal, commit and `msg_id` replay as the support bot, so they survive a restart.
  The lease is renewed before each model call, and a turn whose write tool already ran is
  committed even if the model then fails, so a resend does not repeat the change.
- One agent can ask another while it works (`Platform.link`): the question runs as the same
  person under the target's roles with read scopes only, the chain is in the grant, a chain
  cannot loop, and the answer is screened as tool data.
- Engineering principles (`docs/engineering-principles.md`): the rules behind the access,
  ownership, write and secret controls, each with the failure it prevents and the test that
  holds it, for people and coding agents.
- Tool sandbox (`finbot/sandbox.py`): a tool can run in its own process with no inherited
  environment, a time limit and resource limits. It does not block the network; the memory limit
  holds on Linux only.
- Fixed in the agent kit: a failed turn was not undone when old turns had been dropped to make
  room in the same request.
- A write tool call in the agent service runs once per message: it is journaled before it runs,
  under a hash of the call itself, so a message that is run again never calls the tool a second
  time for the same call, and a rerun that asks for a different change before it has repeated
  the earlier ones is refused. A lost lease stops the turn
  before a write, not after. This holds after a pod dies and another worker takes over. Each
  answer the journal gives in place of the tool is a security event (`write_not_repeated`,
  `write_outcome_unknown`). A hand-off takes a `msg_id`; sending it again returns the same
  session, even while that session is busy, and checks and records nothing a second time; it
  is 404 once that session has expired.
- Tool pod (`finbot/tool_runner.py`, `deploy/k8s/tool-runner.yaml`): a tool can run in a pod with
  no cloud role, no token and no egress. The runner checks the caller's grant with the public
  half of the grant key and cannot make one. The shared egress policy now leaves tool pods out.
  Every call and every refused grant is logged, without arguments; the runner turns INFO
  logging on when the pod starts it. The liveness probe is a TCP check, so a pod that is busy
  is not restarted. Calls in one pod share its `/tmp`, so tenants that must not share a hostile
  tool need a Deployment each.
- Approval that lasts (`finbot/approvals.py`): an approver for the agent kit that keeps approvals
  as tickets. An approval covers one exact change (tenant, session, agent, tool, arguments), is
  given by someone other than the requester, expires, and lets one run through. The kit asks for
  approval only when a call is about to be made, and gives the model the ticket id. A call
  waiting on a ticket no longer counts toward the session's refusal limit.
- Fixed in the agent kit and service, from an outside review: a question passed to a linked
  agent now carries the scopes of the token presented with this request, so a token narrowed
  after the session opened is narrow on the other agent too; a rerun that asks for a different
  write tool at the same place is refused like one with different arguments; a hand-off chain is
  limited to four agents, as a chain of questions is; and the agent service runs every store
  operation inside the caller's tenant scope, so it works with tenant-scoped credentials.
- `docs/agent-platform-security.md`: the security of the agent platform in one document.
- Diagram of the agents as a service (`docs/diagrams/finbot-agents.png`).
- The whole architecture as an editable Excalidraw file (`docs/diagrams/finbot-service.excalidraw`,
  drawn by `docs/diagrams/make_excalidraw.py`; `finbot-service.png` is a plain rendering of it).
  It marks what is built but not deployed.
- Tokens must carry numeric `iat` and `exp`, live at most 24 hours and not be issued in the
  future, on the HMAC and the JWKS verifier. Revocations are kept for that lifetime plus the clock
  leeway, and a token issued inside the leeway does not escape a subject revocation.
- The agents' answer check ties a sentence to the record it names (`Tool(key=...)`), drops a
  read that a later read replaced, and checks small and written-out numbers.
- Agents: revocation is checked before every tool call, not only each round, and before any
  answer is returned, including one drawn from earlier turns; a turn stopped this way keeps
  nothing it read. Two
  requests for one session in the same process no longer run together (the store's lease is per
  worker, and threads share a worker).
- The answer check for agents (`finbot/agent_evidence.py`): every answer from a kit agent is
  compared with the data its tools returned this turn. An identifier, number, date, amount, link
  or listed value word that no record holds gets one guided rewrite; after that code states the
  records, or says it cannot answer. A tool lists the fields a third party writes
  (`Tool(untrusted=...)`) and a spec lists value words (`AgentSpec(vocabulary=...)`). What a
  linked agent said is not evidence; the records it read are.
- Access is checked again when a queued request runs (`finbot/queue.py`). The message carries the
  token's id and times and a `run_by` limit; the worker checks the revocation list on every
  delivery, and a directory where one is connected (`QueueConsumer(current_access=...)`). A
  request whose caller's access ended is not run: it gets a fixed reply, stored like a turn, so
  the client stops waiting. If the check cannot be made the message waits on the queue.
  The same check runs while the turn does, inline or queued: before each model call, each
  tool call and the commit, against the stored revocation list, not a cached copy. Access
  that ends mid-turn stops it; the session is left as it was.
- Knowledge is searched per tenant. A page names its owner (`tenant_id`, or `"*"` for pages
  shared with every tenant) and its readers (`access`, or `"*"`); a page with neither is read by
  nobody. Every backend filters both inside its query, and one that would ignore the tenant is
  refused at start-up. Ids, sync and deletion are per owner.
- A change of who may read a page is applied even when its text and version are the same: the
  old chunks are deleted as soon as the change is seen, before chunking or embedding, then
  the page is indexed again. If that deletion fails the report lists the page as
  `still_readable`. Chunk ids encode owner, page id and version so that none can be spelled
  to match another's. Search results are cached under
  the tenant and a fingerprint of the index, and not at all for a backend that has none.
  `reconcile_index` reports `access_differs`.
- A tenant's admin revokes a token id within that tenant only. Revocations are kept through
  the whole window a token can be accepted in: the leeway before issue, the lifetime, and the
  leeway after expiry.
- Threat model (`docs/threat-model.md`).

### Changed
- Session ids are `<tenant>.<uuid>`; new values are sealed as `fbenc2:` (tenant in the context).
- A session belongs to the user who started it; a change of role, groups or scopes requires a new
  session.
- Workers release the session lease when a turn ends normally.
- Turn journals are kept for a fixed 24-hour session lifetime.

### Fixed
- Twelve defects from an independent code review, each with a regression test (approval bypass
  on retry, session use by another user in the tenant, unreleased leases, two threads running one
  session, enumeration risk on repeats, and more; see docs/requirements.md).
- Leaked SQLite connections in tests.
- A conversation that outgrew the model's context window while a turn's tool results arrived was
  refused on every later turn; it now rolls to a fresh thread and continues.
- `ruff`, `mypy` and Bandit are clean again (study scripts are held to a narrower rule set).
- An OpenAI-compatible endpoint must be https unless it is on localhost.
- Review of context, session, memory and recovery (`docs/reliability.md` section 8): a follow-up
  question keeps the record in focus; the recap and remembered record fields can no longer read
  as instructions in the state message; fact history is bounded; the focus notice is stored with
  the session; a rejected trial call no longer leaves a circuit shut; a throttled DynamoDB
  commit is retried, not dropped; a failed turn gives its lease back so the redelivery runs.

### Security
- Fixes from a three-part security review (request boundary, data and storage, deployment); the
  full list, and what is still open, is in docs/security.md section 6. Regression tests:
  `tests/test_security_review.py`, `tests/test_infra.py`.
- Card detection reads disguised numbers (other separators, invisible characters, look-alike
  digits, one digit at a time) and runs in linear time.
- The ticket desk and the control plane are tenant-scoped, with one operator tenant
  (`FINBOT_PLATFORM_TENANT`) allowed to act across tenants.
- AWS stack: endpoint policies, CloudTrail, alarms, an audit delivery path that pods cannot write
  to, narrower pod permissions. Release pipeline: actions pinned to commits, tags must be on
  `main`, signature verified before production.

- Role boundary: processor health and incidents need the staff-only scope `ops:read` (support
  only); the model is shown only the tools the caller may use. Context boundary: state stored
  under another session's key is refused.

- Write fencing in the agent service. A lease is held by one run of one request, not by a
  worker; the write journal is written only by the run that holds the lease, checked in the same
  transaction on SQLite and DynamoDB, so a run that was taken over cannot claim a write or record
  its outcome, and a run that lost the session is not let back in (`renew`, not `claim`). One
  journal record stands for one call: its tool, its arguments and which repeat of it this is.
  Each write is given a stable idempotency key (`agentkit.write_key()`, sent to tool pods and
  sandboxed tools too). A write whose outcome was lost is settled by asking the system of record
  where the tool can (`Tool.outcome`), and otherwise listed by `AgentService.unknown_writes()`.
  Tests: `tests/test_store_contract.py`, `FencedWrites` in `tests/test_agent_service.py`.

- Tool pod isolation. A tool pod serves only the tenants named in `FINBOT_TOOL_TENANTS` and
  refuses a valid grant for any other. With `FINBOT_TOOL_SCRATCH` (and `FINBOT_TOOL_SWEEP`), each
  call works in a new folder and everything it left in the folders the pod can write to is
  removed when it ends (`sandbox.Scratch`). Calls at the same moment in one pod are still not
  separated. Tests: `tests/test_tool_runner.py`.

- From a review of the four changes above. Four defects, each reproduced before it was fixed:
  - A run whose lease had been taken could take it back once the other run released it, and
    then make a write on a session that had moved on. A turn now renews its lease with
    `store.renew(session, run, lease_s, version)`, which never takes a lease: it is refused if
    anyone else has owned the session since or the session has been committed.
  - A rerun that asked for another call first (or an invalid one) pushed the original call to a
    new position, where it ran a second time under a new key. Records are now keyed by the call,
    not its position (`store.actions_of`), and a rerun must repeat what earlier runs asked
    before it may ask for anything new.
  - A tool could keep files across calls by naming a folder like a live worker's (`w-1`) or by
    making a folder unreadable. The sweep now keeps only the folders of this server's other
    workers (a live process with the same parent) and opens a folder before removing it.
  - A folder name with a huge number made every later call fail, and a sweep could remove the
    folder of a call that was just starting. A sweep no longer raises or fails the call that
    ended; if it could not empty the folders, the next call is refused until one can. Making a
    folder and sweeping are under one lock.
  Tests: `tests/test_agent_service.py`, `tests/test_store_contract.py`, `tests/test_tool_runner.py`.

- From an outside review of the agent service. Three findings, each reproduced before it was
  fixed:
  - A credential pasted into a message (a bearer token, a private key) reached the model and
    the stored conversation, because agent input was masked for card data only. Input now goes
    through the full scan (`dlp.scan`) before the model, the history and the turn journal.
  - Tool arguments were checked against part of the schema. Booleans, numbers, `maxLength`,
    lists and nested objects are now enforced, and a schema with a keyword the validator does
    not enforce is refused when the tool is registered.
  - A turn could outlast its token: expiry was checked when the request arrived and not again.
    It is now checked wherever revocation is (before each model round, each tool call and the
    answer), a grant ends no later than the caller's token, and the token's end goes with a
    question to another agent.
  Tests: `tests/test_agentkit.py`, `tests/test_agent_service.py`.

- Limits that hold across agents and tenants.
  - One request has one budget, shared by every agent it passes through: model calls, tool
    calls and a deadline (`agentkit.RequestBudget`; `request_steps`, `request_calls`,
    `request_s`). An agent asked on the way also keeps the first agent's hold on the session,
    so a lost lease stops the whole request.
  - The agent service runs a bounded number of one tenant's turns at a time in a process
    (`AgentService(tenant_turns=8)`); the next gets 429.
  - A tool pod can run one call at a time (`FINBOT_TOOL_ONE_AT_A_TIME=1`, on in the shipped
    manifest with one worker process), so two calls in a pod never share files or run side by
    side.
  - A write is not made if the caller's token ran out, or they were revoked, while its approval
    was waited for.
  Tests: `tests/test_agentkit.py`, `tests/test_agent_service.py`, `tests/test_tool_runner.py`.

- More from the review of write fencing and ingestion holds.
  - A write tool that runs longer than the lease no longer ends as `unknown`: a run that is
    only late, with no other run on the session since, may record how its own write ended.
    Starting a write on a lease that ran out is still refused.
  - A journal that cannot be written after the tool ran is reported as an unknown outcome
    (`write_outcome_unknown`, `journal_failed`) and stops the turn. It was reported as "the tool
    failed", which said the change was not made.
  - An ingestion run can wait for searches to stop finding removed chunks before it lifts a
    hold (`--confirm-wait`, 90 s in the cron jobs), so a store that shows deletes only after a
    refresh does not leave every changed page withheld until the next run.
  - A hold on chunks indexed before access lists were recorded is checked by id alone and can
    now be lifted. `scripts/ingest.py` exits non-zero when a document failed, and names on
    stderr the pages still withheld.
  Tests: `tests/test_store_contract.py`, `tests/test_agent_service.py`, `tests/test_ingestion.py`.

- From a review of PR 70. A turn stops when its authorization ends while it runs, not only
  when it is revoked: the token's end (plus the clock leeway) and the queued request's limit
  are checked before each model call, each tool call and the commit, for queued and inline
  turns. An OpenSearch bulk delete that was refused, throttled or failed for some ids now
  raises. A page whose old access could not be removed, or whose removal has not reached
  searches, is put on hold in the shared store and left out of every search until a later run
  confirms it (`finbot/ingestion/holds.py`, `scripts/ingest.py --holds store`); a page removed at
  the source goes the same way. The worker process connects a directory through
  `FINBOT_DIRECTORY` and says at start when none is connected.

- Evidence binding for kit agents. A claim is held to the record it is about inside a sentence
  too, so two records named together cannot trade values, and what is said of several at once
  must be true of each; a sentence that refers back ("It is ...") is held to the record it refers
  to. The evidence is one current copy of each keyed record: an identifier, date, amount, link,
  number or value word that a record no longer holds supports nothing, and the fallback states
  each record once, as it stands. Tests: `tests/test_agent_evidence.py`.

- Evidence binding, second pass: answers the check passed and should not have, and correct ones it
  blocked.
  - Now blocked: another record's values given as bullets or labelled lines under a record, after
    "the alert" or "which", after a shortened word ("sev. high"), or with "and so is alr_2"; a
    record lent the values of a record of its own kind that it points at; a record returned inside
    a result (`{"alerts": [...]}`), which was not held to at all; a word that is a value of two
    fields given as the wrong one ("high severity"); a count that was only the number of tool
    calls.
  - No longer blocked: "high and low respectively", "high for alr_1 and low for alr_2", "alr_1
    is not low", "unlike alr_1, alr_2 is low", "more severe than alr_2, which is low", and the
    length of a list after one of its rows was read again.
  Tests: `tests/test_agent_evidence.py` (`WhichRecord`).

- A write stays single, and its record true, when time passes inside a turn (review of 0.4.0).
  - The lease is checked again after an approval was waited for: a session another run took
    meanwhile gets no write.
  - A token that ends while a write runs leaves a turn that says a change was made and lists the
    tool, so asking again after signing in is a choice, not an accident. It answered "sign in
    again" and recorded no tool.
  - The run that holds a session may record its write and commit after its lease, or the
    session's expiry, ran out, as long as no other run took the session. A slow last model call
    could never commit, on any resend; a write made just before expiry stayed "pending" for good.
  - A write left "pending" by a run that stopped is listed with the unknown writes.
  - A tool pod that did not run a call (401, 403, or 503 busy) is a refusal: the write is
    recorded as not made. It was recorded as outcome unknown. The pod waits 3 s for its turn and
    the client 15 s, so a call the agent gave up on cannot still run.
  Tests: `tests/test_write_path.py`, `tests/test_tool_runner.py`.

- Evidence binding, third pass (review of 0.4.0). Now blocked: "high-severity" (a hyphenated
  value was not read at all); a value taken by "the severity of" the next record; "respectively"
  with uneven counts; a value given before its record ("one high alert (alr_2)"); something said
  of a compared record ("vs alr_2 (high)"); "without doubt high"; a small number at the start of
  a sentence; a record's word answered by its asset's field; a record inside another record;
  "Both are closed" after bullets; prose under a heading that is a record's name; a link that is
  only the start of one in a record, or written `www.` or `HTTPS://`. No longer blocked: "2FA",
  "24h", "alr_1/alr_2", part of an address in a record, a name with letters outside ASCII, a
  link in backticks, "a high chance", "if it becomes high", "on a critical asset". A record
  holding a date no longer raises, and an answer over 8,000 characters is not read or sent.
  Tests: `tests/test_agent_evidence.py` (`WhichRecord`, `Identifiers`).

- Queue hardening. A dead letter's deduplication id covers the tenant and session as well as
  the message id, as the main queue's already did, so one tenant's dead letter cannot be dropped
  as a repeat of another's. The worker process no longer keeps every result it has produced
  (`QueueConsumer(keep_results=...)`, 0 in `worker_main`; 100 elsewhere). Every AWS client is
  made in `finbot/aws.py` with a connect timeout, a read timeout and a counted number of
  attempts, and the directory lookup is given 5 seconds: one that does not answer holds the
  request for a retry instead of holding the turn. Tests: `tests/test_aws.py`,
  `tests/test_dispatch.py`, `tests/test_deployment.py`.

### Upgrade notes
- Stores: `commit_turn` no longer requires a live lease, only that the run is still the session's
  owner at the version it started from; `unknown_actions` also lists actions left "pending" on a
  session no run holds. `ToolRunner` waits 3 s for its turn (was 10 s) and `tool_runner.remote`
  waits 15 s (was 10 s) and returns a refusal for 401, 403 and 503 busy. The answer check's
  `unsupported_link` reason no longer carries trailing punctuation, and it returns
  `answer_too_long` for an answer over 8,000 characters.
- `deploy/k8s/tool-runner.yaml` now runs one gunicorn worker with `FINBOT_TOOL_ONE_AT_A_TIME=1`:
  a pod serves one tool call at a time and answers 503 to one that waits 3 s. Add replicas for
  throughput, or remove the setting for a tool you trust with overlapping calls.
- An agent request that passes through other agents now stops at 12 model calls, 24 tool calls
  or 300 seconds in all (`blocked_by: budget`, reasons `request_steps` or `request_deadline`).
  Raise the limits on `Platform.register` if a deployment needs more.
- `AgentService` answers 429 when one tenant already has 8 turns running in the process.
- A kit tool whose `input_schema` uses a keyword the validator does not enforce (`format`,
  `oneOf`, `anyOf`, `const`, `multipleOf`, ...), a property with no `type`, an array with no
  `items`, or a nested object that allows extra properties now fails at registration with
  `SpecError`. Arguments that passed before only because a constraint was skipped are refused.
- An agent turn that runs past its token's end now stops with `blocked_by: identity`,
  `reasons: ["token_expired"]`.
- The id of a write's journal record, which is also its idempotency key (`write_key()`), is now
  derived from the call and not from its position in the message. A message that was cut off
  under the old scheme and is run again after the upgrade has its writes refused
  (`write_not_repeated`, `different_call`) instead of repeated; settle those by hand from
  `AgentService.unknown_writes()`.
- A session store used with `AgentService` needs two more methods: `renew` and `actions_of`
  (`finbot/ports.py`). Both bundled stores have them.
- A turn that lost its lease mid-way now ends with `StaleWrite` (409) where it could end with
  `LeaseHeld` (409).
- AWS calls that had boto3's defaults (60 s to connect, 60 s to read, up to 5 tries) now have
  the limits in `finbot/aws.py`: KMS, STS and DynamoDB 2 s and 5 s, S3 2 s and 10 s, SQS 2 s and
  25 s, three tries each; the model call 3 s and 60 s with no SDK retry, since the orchestrator
  retries and fails over inside the turn deadline. A deployment with a dependency slower than
  that sees `unavailable` and a retry where it used to see a long wait.
- `QueueConsumer.stats.results` is the last 100 results (a `deque`), not all of them, and is
  empty in the worker process. Read results through `on_result` or the session store.
- A kit agent's answer that lists values after several records ("alr_1 and alr_2: 47 and 99
  events") is now rewritten or replaced by the records: state each value next to its record.
- `scripts/ingest.py` exits non-zero when access could not be removed from a page and no hold
  was placed. Run it with `--holds store`; the job then needs read and write access to the
  session store's control values. With the vector knowledge provider, searches read the holds
  on every query and are no longer cached.
- Set `FINBOT_DIRECTORY=package.module:factory` on workers to check a person's current groups
  and role while a request runs, and `FINBOT_REQUIRE_DIRECTORY=1` to refuse to start without it.
  Without a directory, disable or regroup a person by revoking them (`POST /v1/admin/revoke`).
- A queued request may now run until its token's `exp` plus 30 seconds, as the API accepts it,
  and is stopped at that point even mid-turn.
- A tool pod does not start without `FINBOT_TOOL_TENANTS`: list the tenants it serves, or `"*"`
  for a tool trusted with all of them. `deploy/k8s/tool-runner.yaml` sets it, with
  `FINBOT_TOOL_SCRATCH=/tmp` and `FINBOT_TOOL_SWEEP=/dev/shm`; a scratch folder must be the
  pod's own, because it is emptied after every call.
- A custom session store takes `owner` in `begin_action` and `owner`, `was` in `finish_action`,
  and has `action(op_id)` (`finbot/ports.py`). Agent turns in flight during the upgrade stop
  with 409 and can be sent again; writes they had journaled are not repeated.
- Set `FINBOT_PLATFORM_TENANT` and `FINBOT_ENCRYPTION_REQUIRED=1`; with `FINBOT_REQUIRE_KMS_KEYS=1`
  the service does not start without them.
- **Deploy the API before the workers.** Workers now refuse a queue message without the caller's
  access, which only the new API sends.
- Tokens without `iat`, with a lifetime over 24 hours or issued ahead of the clock are refused.
  Check the identity provider's token lifetime before upgrading. After a user is revoked, a new
  sign-in is accepted 30 seconds later, not at once.
- **Rebuild the help-page index.** Chunks written before this release name no owner and are shown
  to nobody. `scripts/ingest.py` now requires `--tenant` (`"*"` for shared pages), and a page
  with no access list is refused: pass `--groups "*"` for pages everyone may read. The bundled
  `data/kb_pages.json` states both. A pgvector table needs the new `tenant_id` and `acl`
  columns (`PgVectorStore.ddl()`); an OpenSearch index needs the two new keyword fields.
- A custom search backend must take `tenant` in `search()`, and a vector store `tenant` in
  `query()` and `doc_index()`.
- Workers refuse a queue message with no `run_by`, which only the new API sends: drain the
  queue, or deploy the API first. A queued request runs for at most 15 minutes after it was
  accepted, and never past its token.
- An operator admin who revokes a token id for one tenant names it with `tenant_id`; without it
  the id is revoked for every tenant, as before. Other admins revoke within their own tenant.
- A kit agent's answer is now checked against its tool results. An answer that states something
  no record holds is rewritten once or replaced, with `blocked_by="evidence"`. An agent whose
  tools return third-party text should list those fields as `untrusted`.
- Ticket ids are 16 hex digits. Approval tickets opened before the upgrade are asked for again.
- The stack takes two new parameters, `NodeSecurityGroupId` and `AlarmEmail`. Send the finbot
  namespace's logs to the `/finbot/audit` log group; pods no longer write to the audit bucket.
- The model chain in `deploy/k8s/config.yaml` is one region. A second region needs its own
  Bedrock endpoint and a data residency decision.
- **Drain old workers before starting new ones**; do not run old and new store writers together.
- Old DynamoDB sessions without a fixed expiry, and sessions with pre-tenant ids, need a new
  session. `fbenc1:` values still decrypt.
- With `FINBOT_DISPATCH=queue`, clients must handle `202 Accepted` and resend the same `msg_id`.
- Agent service: `POST /v1/agents/<agent>/sessions/<id>/handoff` now requires `msg_id` in its
  body, next to `to`; a request without it is a 400. Code that passes `once=` to `Agent.ask`
  receives `(tool, n, args, run)`, where `n` is the write call's place in the turn. An approver
  must return `True` to approve; any other value, including other truthy ones, holds the call.
- Production uses `FINBOT_GRANT_KMS_KEY_ID`, `FINBOT_AUDIT_KMS_KEY_ID` and
  `FINBOT_REQUIRE_KMS_KEYS=1`; remove `FINBOT_GRANT_KEY` and `FINBOT_AUDIT_KEY`. Audit logs written
  before the switch verify with the old key, later ones with `FINBOT_AUDIT_KMS_KEY_ID`.
- The VPC loses its NAT gateway: set `FINBOT_AUTH_JWKS_URL` to the stack's `JwksUrl` output and
  apply `securitygrouppolicy.yaml` before deploying, or sign-in fails.
- With `FINBOT_TENANT_ROLE_ARN` set, deploy the `finbot-tenant-data` role from `infra/cdk` first.

## [0.3.0] and earlier

The guarded payments support bot: hallucination gate with one repair, record-built answers,
adaptive guardrail controller, processor orchestration and retry policy, crash-safe workers with
leases, model failover with circuit breakers, PCI masking on every path, write requests as
tickets, ingestion into a vector index, reference Kubernetes and CDK deployment.
