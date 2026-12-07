# Finbot learning review agent

A first research prototype of a repository-aware reviewer for Finbot and Iggy. It inspects committed Git snapshots,
uses Finbot's existing LLM adapters, and retrieves lessons distilled from human feedback.
Learning changes persistent context, not model weights. Human acceptance is required before
proposed lessons enter memory. This developer tool is separate from the customer-facing bot.

## Review a change

Use Python 3.11+ and the dependencies in the repository's `requirements.txt`. From the repository
root, select a tool-capable model you have access to. For a local OpenAI-compatible model server:

```bash
python -m finbot.review_agent review --base main --head HEAD \
  --provider openai --model YOUR_LOCAL_MODEL --output .review-agent/report.json
```

The existing adapter defaults to localhost. For a hosted endpoint configure
`FINBOT_OPENAI_BASE_URL` and `FINBOT_OPENAI_API_KEY` in your environment. Alternatively select
`--provider anthropic` or `--provider bedrock` with your configured model and credentials.
Selecting a hosted provider sends selected code and review evidence to that provider.
No model credential or paid inference is required for the offline tests.

`--base` is resolved to its merge base with `--head`. Only committed changes are reviewed;
worktree edits and untracked files are excluded. A branch with no changes against its base
is not a meaningful quality evaluation. Global `--repo` and `--memory` options precede the
subcommand. Memory defaults to `.review-agent/memory.sqlite3` relative to your working directory.
Use `--no-memory` for the otherwise identical baseline.

The reviewer selects a repository profile and reads base-version conventions, receives the diff and up to
eight matching lessons, then chooses `list_files`, `read_file`, and literal `search` calls.
It can discover relevant tests, callers and neighboring implementations. It cannot modify files,
execute repository code, publish comments, or accept lessons. Run tests separately in an isolated
checkout. Its model-call budget defaults to 12 rounds, with at most eight tools per round.

Reports contain base/head SHAs, findings, limitations, suggested tests, retrieved lesson IDs,
provider token counts (when supplied), and tool traces. Findings must cite an actually inspected
line in a changed file with an exact source quote. This checks citation integrity, not semantic
correctness. A human still validates each finding. `completed` means a structurally valid report;
it does not mean approved. Invalid output, refusal, truncation or budget exhaustion produces
`incomplete` and CLI exit code 2. A successful invocation exits 0 even when it finds issues.
Provider/transport exceptions fail the invocation and are never converted into approval.

## Use both repositories

The same engine supports `--profile auto` (default), `finbot`, `iggy`, or `generic`. Profiles
select context and investigation questions; they do not create findings. The Iggy profile
uses base-version guidelines, Cargo manifests, toolchain settings, test locations and protocol,
storage or connector questions. Foreign SDK source extensions and Gherkin are readable too.

From the trusted Finbot engine checkout, inspect Iggy without calling a model:

```bash
python -m finbot.review_agent --repo ../iggy --profile iggy prepare \
  --base master --head HEAD --no-memory --output .review-agent/iggy-context.json
```

`prepare` reports `context_only_not_reviewed`. For model review, replace `prepare` with `review`
and supply provider/model flags. Iggy's `scripts/learning_review.py` launcher accepts an explicit
`--engine-root` pointing to this checkout (engine API 2), so the engine need not be duplicated.
Repository identities isolate lessons even when both repos share a database. Cross-repository
lesson transfer is not automatic. Use matched engine commits and model budgets in experiments.

## Learn from feedback

Write a text file containing the original comment, code context, accepted correction, discussion
outcome and source link. Ask the configured model to produce a candidate:

```bash
python -m finbot.review_agent propose --feedback feedback.txt \
  --provider openai --model YOUR_LOCAL_MODEL --output .review-agent/candidate.json
```

Inspect and edit the candidate. Verify its scope, exceptions and source. A checked-in example
at `docs/review-agent/example-lesson.json` illustrates the format; it is a hand-authored seed
based on existing tests, not a claimed historical review or a measured learning result.

```bash
python -m finbot.review_agent learn --lesson .review-agent/candidate.json \
  --reviewer maintainer --available-at COMMIT_SHA --accept
```

`available-at` is the commit at which this feedback became available, usually the accepted fix
commit. Do not backdate lessons. Retrieval requires this commit to be an ancestor of the review's
merge base, excludes lessons retired by that point, and matches repository-relative path globs.
This intentionally conservative filter can exclude legitimate feedback on another branch.
It prevents future-commit lessons from leaking into earlier replays but is not a complete
chronological experiment scheduler: dataset timestamps, discussion availability and sealed
per-run memory snapshots must also be enforced by the experiment harness.

Identical accepted lessons at the same commit deduplicate; paraphrases do not. Accepted lessons
are immutable. Retire a bad or outdated lesson and accept a revised one:

```bash
python -m finbot.review_agent retire --id LESSON_ID --at COMMIT_SHA
```

Acceptance records a supplied reviewer name; this local tool does not authenticate that person.
Protect the memory database as reviewer-controlled data. Never import a memory database supplied
by the branch under review. Repository identity uses the origin URL, or checkout path when no
origin exists; changing clone URL spelling creates a separate memory namespace.

## Limits and safety boundary

- Read-only Git-object tools do not execute tests, Git hooks, model-suggested commands or imported
  code. Git itself must be trusted. This is not a general-purpose sandbox or secret scanner.
- Only regular tracked blobs with allowed text extensions are readable. Hidden paths (except two explicitly named connector-guidance files), symlinks,
  traversal, oversized files and some credential-like filenames are excluded. Secrets embedded
  in otherwise allowed source files are not detected; audit the repository before hosted review.
- Diff size is capped at 100 KB, file size at 200 KB, reads at 200 lines, and search at 200 files
  and 30 matches. Search/list truncation is explicit. Narrow searches to relevant components.
- Read/search is interactive; automatic call-graph extraction, semantic lesson retrieval,
  automatic conflict detection, test execution and GitHub posting are not implemented.
- Tool traces may contain source code. Keep reports private unless explicitly approved to share.
- Repository text is treated as untrusted evidence. Prompt injection may still influence model
  judgment; capability restrictions prevent it from acquiring execution or write privileges.
- No live-model accuracy, reviewer effort savings, or improvement from memory has been measured.

## Validate the implementation

```bash
python -m unittest discover -s tests -p test_review_agent.py -v
python -m ruff check finbot/review_agent tests/test_review_agent.py
python -m mypy finbot
```

The offline tests use temporary repositories and scripted model responses. They establish tool,
citation and memory behavior, not autonomous bug-finding quality. See
[research_state.md](research_state.md) for the planned quality experiment and
[interview.md](interview.md) for an accurate project explanation.
