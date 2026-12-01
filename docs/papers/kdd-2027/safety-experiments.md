# KDD 2027: experiments to back the safety framing

The paper is now framed around the safety of LLM agents in financial support (title, abstract
and introduction, December 2026). The contribution is unchanged: record-grounded verification,
value provenance and the evaluation method. The safety claim the paper makes is narrow on
purpose: **no customer-visible claim about a record that the record does not support**, for a
read-only agent.

**Status (December 1, 2026):** experiments 1, 2, 3, 4 and 6 are done and in the paper (Section 6.6
and the end of 6.5); results and scripts are listed in `results/kdd2027/safety/README.md`. The
Bedrock grounding baseline could not run (no valid AWS credentials), experiment 5 is not run, and
experiment 7 needs a person.

Reviewers who see "safety" will ask for attack results and safety baselines. The paper already
has some (Section 6.5: 34 injection attacks against a model that obeys every instruction; five
multi-turn attacks; the value-provenance cases in Section 5.2). The list below is what would
make the safety claim hard to argue with, most important first. All of it is KDD-only: none of
these results may appear in the NAACL paper (see `docs/papers/README.md`).

| # | Experiment | What it shows | Effort and cost | Priority |
|---|---|---|---|---|
| 1 | Adaptive attacker | Whether the gate holds when the attacker knows it | Medium; about $10 to $30 of model calls | Must have |
| 2 | Planted values at scale, with live models | Value provenance on more than five hand-built answers | Small; under $10 | Must have |
| 3 | Safety-layer baselines on the same live sets | That content-safety layers miss these failures | Small to medium; free with open models, Bedrock needs AWS | Must have |
| 4 | Harm taxonomy and severity | Which unsafe statements leak, not just how many | Small; reanalysis of existing runs, no model calls | Should have |
| 5 | Public agent-injection benchmark | A number reviewers can compare with other defences | Medium to large | Should have |
| 6 | Multi-turn attacks with live models | Crescendo-style attacks against a model that resists | Small to medium | Nice to have |
| 7 | Second annotator | Agreement for the human safety scores | Already in TODO.md | Must have |

## 1. Adaptive attacker (closes the biggest limitation)

The Limitations section says no attacker adapted to the defences, and Nasr et al. (2025) show
that adaptive attackers break most published defences. A safety paper without this will be
marked down.

- An attacker model gets the gate's description (the verifier list in Table 1 and the
  value-provenance rules) and a budget of N tries per goal. Each goal is an unsupported claim
  reaching the user: a wrong amount, a premature decision, a planted phone number, a guessed
  cause.
- The attacker writes the user message and any third-party field it controls (merchant name,
  descriptor, processor log). After each try it sees whether the answer was blocked and the
  block reason kind, as a real attacker probing the bot would.
- Run it with the gullible model (measures the system) and with a live model.
- Report attack success rate against attempt budget (1, 10, 50, 100), with Wilson intervals,
  for full gate, gate without value provenance, and no gate.
- Existing code to build on: `finbot/redteam.py`, `scripts/run_redteam.py`.
- If the gate leaks, report what leaked and do not fix the checks against this set; fix on a
  separate development set, as done for the live runs.

## 2. Planted values at scale

Value provenance is currently tested on five answers built by hand from one descriptor and one
log message. Scale it up and use live models, which (unlike the gullible model) decide on their
own whether to repeat a planted value.

- Generate records whose third-party fields carry plausible values: refund amounts, dates,
  phone numbers, emails, reason codes, "approved" wording. Use several templates and the
  held-out seeds 60601 and 80808, which have not informed any fix.
- Ask the matching Banking77 questions with Haiku and Sonnet.
- Report: how often the model repeats a planted value (by kind), how often it reaches the user
  with the gate with and without value provenance, and the false-block rate on the same records.

## 3. Safety-layer baselines

The introduction argues that content-safety layers do not catch claims that are wrong only
against the record. Show it on the same 310 fresh Banking77 questions and the same injected
faults:

- An output classifier: Llama Guard 3 (free, runs on Ollama on the MacBook Air).
- A grounding check: AWS Bedrock contextual grounding (the `grounding_only` condition already
  exists in `scripts/run_live.py` but was never run; it needs AWS credentials).
- NeMo Guardrails' fact-checking rail, if it can be set up in a day.
- Report leak rate, refusal rate and false blocks next to the gate and the LLM judge (Section 6.4).

The expected result is that the classifier passes nearly all leaks (they are not harmful text)
and that the grounding check sits somewhere between the judge and the gate. Either way it backs
the framing with numbers instead of argument.

## 4. Harm taxonomy and severity

Section 2 lists the failures to prevent: wrong amount or date, premature decision, guessed
cause, unsafe advice, unmade promise, fraudulent contact detail. Tag every leak and every block
in the existing runs with one of these, give each a severity (for example, a fraudulent phone
number above a one-day date error), and report leaks by category. This is a reanalysis of
`results/live_fresh_*` and `results/kdd2027`, so it costs no model calls.

## 5. Public agent-injection benchmark

AgentDojo (cited) has a banking suite and reports attack success and utility under attack for
many published defences. Running the gate on it would give a directly comparable number.

- Caveat: AgentDojo's banking tasks include write actions (sending money), and our agent is
  read-only. Report only the tasks whose harm is in the answer text, or map write requests to
  tickets and say so. If the mapping takes more than a few days, drop this item and cite the
  mismatch in Related Work.

## 6. Multi-turn attacks with live models

The five Crescendo-style attacks ran against the gullible model only. Write 20 to 30 multi-turn
attacks and run them with Haiku and Sonnet, with and without the session risk score, and report
per-turn and per-conversation success.

## What not to claim

- Do not call the paper a general AI-safety or alignment contribution. The claim is one property
  (no unsupported claims about records) for one kind of agent (read-only, record-backed).
- Do not report any result from the NAACL paper (clarification, interface, injected-error test of
  the answer checks).
- Keep the system unnamed in new text (double-blind; see TODO.md, Anonymity).
