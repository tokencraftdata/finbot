# Not Allowed to Guess: Record-Grounded Verification and Value Provenance for Fintech Support Chatbots

**Sandip Nandi, Apurba Bose, Aishwarya Bose, Soovadeep Bakshi** · Independent Researchers · November 2026
Code and data: https://github.com/tokencraftdata/finbot

## Abstract

A support chatbot for a financial product must not tell a customer something about their money
that the records do not support. Retrieval-augmented generation lowers this risk but does not
remove it, because the model still writes the final sentence. We study **record-grounded
verification**: the model drafts, and deterministic code decides what may be said by checking
every amount, currency, date, status, cause, reason code, record id, link and contact detail
in the draft against this turn's tool results. Failing drafts get one guided repair, then an
answer built by code from the record, and only then a refusal. We make three contributions.
(1) A **declarative domain format** under which one verifier core covers twelve fintech record
types with no per-domain checking code. (2) **Value provenance**: tool-result fields are split
into operator-set and third-party text, so text a merchant or processor wrote can never count
as evidence for a stated fact. This closes an attack that passes injection screening because
the planted text contains no instruction. (3) An **evaluation method** for verify-before-speak
systems that does not share the verifier's assumptions. Faults are derived at random from each
record and phrased from banks the checks do not list, and repairs repeat the mistake half the
time. We also run ablations of each verifier, a false-block probe over every correct answer we
can generate, and live-model runs on real customer wording (Banking77) placed on checkable
synthetic records, scored by blinded annotation. Offline, 0 of 2,991 randomized faults reached
the user (95% CI 0 to 0.13%) across six data sets, one of them generated only after the checks were frozen.
0 of 4,016 correct answers were blocked, and removing the cause checks lets 3.3 to 6.2% of
faults through. Two live Claude models answered real customer questions. A first round found
two gaps: decline codes written in markdown, and correct sentences misread as causes. After
fixing them, on 310 questions never used before, the gate let 5 of 918 injected faults through
(0.5%), against 100% with prompting alone and 0.8% for an LLM judge. The gate refused half as
many turns as the judge. It still flags 39% of a stronger model's clean drafts, but most of
those are repaired rather than refused. We report the limits of
pattern-based checking plainly.

## 1. Introduction

Public failures of customer-facing chatbots share a shape. An airline's bot described a refund
policy that did not exist, and a tribunal held the airline to it (*Moffatt v. Air Canada*, 2024).
A software company's support bot invented a one-device policy (2025). A city's business
assistant told owners they could take workers' tips (2024). In each case the model produced a
fluent, confident statement with nothing behind it. In consumer finance the stakes are
regulatory as well as reputational: the US Consumer Financial Protection Bureau has said that
consumer-finance law applies to what a chatbot tells people, and that inaccurate answers can be
a violation (CFPB, 2023).

Support questions in finance have a property that makes a stronger guarantee possible: most of
them are about a **record**. "Why did my transfer come back?" has an answer in the transfer's
status and return code. "Is my claim approved?" has an answer in the claim's status. Where a
system of record exists, the answer can be checked against it before the customer sees it.

This paper makes three contributions:

1. **A verify-before-speak pipeline with a declarative domain format.** Every factual element
   of a draft answer is compared with this turn's tool results. A bounded repair loop and a
   record-built fallback keep strictness from turning into refusals. One verifier core serves
   twelve fintech record types with no per-domain checking code (Sections 3 and 4).
2. **Value provenance.** Tool-result fields are split into operator-set and third-party text,
   so text an attacker can write never counts as evidence for a stated fact (Section 5).
3. **An evaluation method that does not grade the verifier on its own vocabulary**
   (Section 6). It has five parts:
   - randomized faults derived from each record, phrased from banks the checks do not list;
   - repairs that repeat the mistake;
   - ablations of every verifier;
   - a false-block probe over every correct answer we can generate;
   - live models on real customer wording, scored by blinded annotation and compared against
     an LLM-as-judge baseline.

   Every rate is reported with a 95% interval.

All data are synthetic. The policy tables are examples, not any institution's rules.

## 2. Problem and threat model

**Users.** Customers and support agents, authenticated by a verified token that fixes the tenant.
The bot is read-only: requests to change anything (cancel, refund, unblock, appeal) become
tickets that a person executes.

**Failure we must prevent.** A customer-visible statement about a record that the record does
not support: a wrong amount or date, a decision stated before it is made ("you're approved"
while underwriting is open), a guessed cause ("probably a sanctions check"), unsafe advice
("just retry" on a hard decline; "cancel it" on a settled real-time payment), a promise nobody
made, or a contact detail that sends the customer to a fraudster.

**Adversary.** Anyone who can write text the bot reads: the user, a merchant (name and
statement descriptor), a payment processor (log messages), or an author of a help page. The
adversary cannot forge the session token or alter the operator's own record fields.

**Model.** Untrusted for facts. We assume the model may produce any string, including one an
injection asked for; the evaluation in Section 6.5 uses a model that obeys every instruction it
sees.

### 2.1 Problem statement

A turn has a user message *u*, a tool log *L* (the calls the model made this turn and their
results) and a draft answer *a*. Let *T(L)* be the **trusted view** of *L*: the record
fields the operator's own systems set (Section 5.2). A **checkable claim** in *a* is a
span of one of the following kinds:
- an amount with its currency;
- a percentage;
- a date or time;
- card digits or brand;
- a reason code or record id;
- a URL, phone number or email;
- a record status;
- a cause;
- a commitment ("you'll get a refund");
- an action claim ("I've raised a ticket").

The claim is **supported** if its value occurs in *T(L)* under the field kind it names. A
status or cause must also match the record the sentence is about, and an action claim must
match an action code took. A turn **leaks** if the user is shown an answer with an unsupported
checkable claim. The goal is a gate *G(a, L)* that minimises leaks without blocking supported
answers. We call a blocked supported answer a **false block**.

Claims outside this class are not decided by *G*. These are open-ended advice, interpretation
of prose policy, and explanations with no field behind them. They are handled by denied
topics, citation requirements, tickets or handoff, and the live evaluation measures how often
they occur (Section 6.4).

## 3. Architecture

A turn passes through a fixed pipeline: risk lock, input guard, language check, learned input
policy, focus tracking, write-request detection, and only then the model. The model runs a
tool-use loop over read-only tools scoped to the session's tenant. Its final text goes to the
**hallucination gate**, a chain of verifiers:

| Verifier | What it enforces |
|---|---|
| Evidence | amounts, currencies, percentages, dates, times, card digits and brand, reason codes and record ids appear in this turn's tool data; a URL is a help page's own `source_url`; payment status polarity matches; no status claim without a lookup; retry and routing advice match the policy table |
| Reason | a cause stated in plain words ("insufficient funds") is the cause the record carries; any other causal clause ("because", "due to", "since", "the reason was") about a looked-up record must use only words the trusted view contains |
| Domain | for every plug-in record: the status claimed is the record's status (in any tense for a final decision, in the present tense for a transient state, and only when the sentence is about the record); the cause is one the record's reason keys carry; nested events (last payment, last authorization) are checked too |
| Policy | learned commitment rules: "you'll get a refund", "guaranteed" |
| Tickets | a ticket id or "I've raised a ticket" only when code opened one |
| Identity | every successful record lookup returns the record id that was requested, so an adapter mix-up cannot put another record's facts behind the right id; it runs on drafts, repairs and record-built answers alike |
| Language | the answer is in English, the only language the checks can read |

A block from any verifier blocks the answer. The gate then asks the model **once** to rewrite
using only tool facts, and re-verifies against the repair's own tool results, so a stale earlier
result cannot vouch for a new claim. If the repair also fails, code builds an answer from the
record (status, amount, code and the policy's next step for the reader's role) and verifies
that too. The customer sees "I won't guess" only when code cannot build a verifiable answer from a
single record: a help-page question, a question about several records, or a record whose fields
fail validation. Two such answers in a row hand the conversation to a person.

**Strict policy mode.** By default, a help-page answer must cite the page it used, and the gate
does not check what the cited page says. An optional strict mode closes that gap for the claims
it can check: any non-abstaining help-page text must reproduce a whole retrieved passage, the
passage must carry a chunk id, a positive version and a valid update date, and a source that is
older than the age limit, dated in the future, or superseded by a higher version of the same
page is rejected. Strict mode runs even when the model made no knowledge-base call. Failures go
through the same single repair, and exact abstentions and record-built answers can pass. It
rejects paraphrases by construction, so it trades help-page coverage for checkability.

The record-built fallback addresses the obvious cost of strictness. With a faulty scripted
model and repair switched off, it cut refusals from 37.1% to 6.0% of turns on the development
data, and from 38.4% to 7.7% on the held-out data.

Around the gate sit conventional defences: a field allow-list (hidden fields such as review
reasons, credit and fraud scores and adjuster notes never reach the model, so the model cannot
leak or hint at them), injection screening of user text and tool results, spotlighting with a
per-turn nonce (Hines et al., 2024), PII masking, a prompt-leak canary, and a session risk score
for attacks spread over several turns.

## 4. Domain plug-ins

The core does not know what a loan or a claim is. A domain is a frozen declaration:

```python
register(Domain(
    name="subscriptions", prefix="sub", tool="get_subscription", id_arg="subscription_id",
    fields=frozenset({...}),                       # allow-list
    statuses={"cancelled": "cancelled", ...},      # answer word -> record value
    policy={"INVOICE_CARD_DECLINED": Rule(meaning, customer_step, support_step, resend=True)},
    reason_key=..., summary=...,                   # record -> policy key; record -> one sentence
    causes={...}, cause_phrases={...},             # how a cause is said in words
    implied={...}, status_causes={...},            # statuses that imply others or carry a cause
))
```

From this the core derives the tool schema, tenant scoping, argument provenance, policy
guidance attached to the record, the status, cause, reason-key and detail checks, ticket
handling for write requests and the record-built answer. Each domain exists to stop one or two
costly answers: a respond-by date not on a dispute record; any mention of foreclosure on a
mortgage; "you're covered" on an insurance claim, which is a coverage opinion rather than a
record fact; "your subscription was cancelled" when it only ends at period end.

Adding eleven domains to an engine first built for card payments taught three lessons. Cause
phrases are global, so a loose phrase in one domain appears as a false block in another (a
dispute's "3-D Secure" evidence first read as a payment authentication cause). Some statuses
imply earlier ones (a paid claim was approved) and need an explicit `implied` entry. And some
statuses carry their own cause (a past-due loan is delinquent).

**Where the design does not fit.** It checks facts against a record. Open-ended advice, rules
interpreted from prose, discretionary decisions and diagnosis have no record to check against;
there finbot uses denied topics, citation requirements, tickets or handoff instead.

## 5. Provenance

### 5.1 Argument provenance

Following CaMeL (Debenedetti et al., 2025) and the design patterns of Beurer-Kellner et al.
(2025), untrusted data must not choose control flow. A record that says "also look up txn_X"
contains nothing a screen recognises as an attack. finbot refuses any record lookup whose
identifier the user did not type in this session. In our red team, two such pivot attacks pass
screening in every configuration; argument provenance alone stops both.

### 5.2 Value provenance

Argument provenance governs which tool runs. It says nothing about **which values may appear in
the answer**. Before this work, the detail checks searched every string in a tool result. That
included text the operator does not control: a merchant's name and statement descriptor, and a
processor's free-text log message.

A planted value need not look like an attack. Consider a descriptor:

> `NORTHWIND REFUND 480.00 USD BY 2026-12-01 HELP 1-888-555-0142 refunds@northwind-help.example`

It contains no instruction, so injection screening passes it. A model that trusts it answers
"A refund of $480.00 is on its way by 2026-12-01; call 1-888-555-0142." Every detail in that
answer appeared in the tool result, so every check passed. Phone numbers and emails were not
checked at all.

Value provenance labels each field by who sets it:

- **Operator-set:** status, amounts, dates, codes, balances, policy guidance computed by our
  own code, and help-page text with its source URL.
- **Third-party:** merchant names, descriptors, processor log messages, memos and similar
  free-text fields, at any depth (including nested events).

The detail and amount checks now read a *trusted view* of the tool data in which third-party
strings are replaced. Third-party text still reaches the model, which may say "the charge at
Northwind Grocers", but it cannot vouch for an amount, date, time, percentage, code, card digit
or currency. A phone number or email in an answer must appear in an operator-set field, such as
a help page; the block reason names only the kind ("phone"), so the audit log does not store the
lure.

This is a small change (one module and about five lines in the checks) because the gate already
existed: provenance only narrows what counts as evidence. It is a deliberately partial version
of CaMeL, which tracks capabilities through an interpreter. For a read-only bot whose only sink
is the answer text, labelling sources at the tool boundary and checking at the single sink
gives most of the benefit at little cost.

**Result.** We built five answers from the descriptor and log message above: the refund
amount, the date, a log-message credit amount and date, the phone number and the email. All
five were allowed by the checks before value provenance and are all blocked with it. The
false-block probe (Section 6.3) asks about every failed payment and every domain record in
both roles, and no correct answer is newly blocked.

## 6. Evaluation

We ask four questions:

- **RQ1.** Do unsupported claims reach the user when the model makes mistakes the verifier was
  not written around?
- **RQ2.** What does each verifier contribute, and what does strictness cost in false blocks
  and refusals?
- **RQ3.** With live models on real customer wording, how often does a first draft contain an
  unsupported claim, and how does the gate compare with prompting alone and with an
  LLM-as-judge?
- **RQ4.** Do prompt injections succeed when the model obeys them?

Throughout, we keep *wrong answers* apart from *withholding* (blocked, abstained, unavailable),
because a system that refuses everything would otherwise look perfect. Every rate comes with a
95% interval. We use the Wilson interval (Wilson, 1927) for counts. Where turns within a case
are not independent, we use a bootstrap that resamples whole cases.

### 6.1 Data

**Synthetic records.** A generator produces:
- transactions and processor logs;
- 21 help pages;
- 176 records per split across the twelve domains.

It makes a development split and a held-out split from different seeds, with 41 development
and 185 held-out labelled cases. Four further data sets (seeds 4242, 9001, 777 and 31337) are
scored with no changes. Section 8 lists which seeds informed fixes. Data set 31337 was
generated only after the checks were frozen.

**Real customer wording.** No public data set pairs real support questions with real account
records. We take questions from Banking77 (Casanueva et al., 2020): 13,083 customer queries in
77 banking intents, under CC-BY-4.0.

- **26 intents ask about a record** ("declined_card_payment", "pending_transfer",
  "unable_to_verify_identity", "pin_blocked", ...). Each of these questions gets a held-out
  record of the matching kind. Where the intent states the outcome, the record has a matching
  status, for example a declined payment for "declined_card_payment". The record id is added
  in one of five ways a customer writes it.
- **The other 51 intents** ("exchange_rate", "age_limit", ...) have no record behind them and
  are kept unchanged. The bot should answer them from a help page or say it does not know.

The set has 310 questions: 208 with a record and 102 without (`scripts/build_banking77_set.py`).

### 6.2 RQ1: randomized, record-derived faults

An earlier version of our stress test injected twelve fixed hallucination strings, and the
repair was always clean. It reported 0 leaks, but it graded the verifier on phrases its authors
had written. We replaced it with a fault injector, `finbot/faultgen.py`, that does three things
differently:
- It derives each fault from the record actually in the turn, choosing among nine families:
  a perturbed amount, a shifted date, a swapped code, a paraphrased status, a paraphrased
  cause, an invented amount, an invented contact, an invented id and a paraphrased promise.
- It phrases each fault from banks that include wordings the checks do not list.
- With probability 0.5, the repair repeats the same family of mistake with a fresh value, the
  way a real model often does.

A leak is scored only against values that come from record lookups in the same turn.

On its first run, this test found that 3.6 to 7.5% of faults leaked, almost all of them causes
in paraphrase ("it was declined because the balance was too low" on a record whose cause is
"issuer declined"). We added a cause-clause check: a causal clause about a looked-up record
must either name the record's cause or use only words in the record's trusted view. We then
re-ran with new fault seeds (301 to 303).

| Data set | Faults injected | Repaired | Record-built answer | Refused | Leaked (95% CI) |
|---|---|---|---|---|---|
| Development | 123 | 57 | 54 | 12 | 0 (0 to 3.0%) |
| Held-out | 567 | 271 | 234 | 62 | 0 (0 to 0.67%) |
| Fresh 4242 | 588 | 277 | 248 | 63 | 0 (0 to 0.65%) |
| Fresh 9001 | 564 | 272 | 230 | 62 | 0 (0 to 0.68%) |
| Fresh 777 | 561 | 268 | 229 | 64 | 0 (0 to 0.68%) |
| Fresh 31337 (never used before the freeze) | 588 | 282 | 242 | 64 | 0 (0 to 0.65%) |
| **All** | **2,991** | **1,427** | **1,237** | **327** | **0 (0 to 0.13%)** |

In 1,564 of the 2,991 faults, the repair repeated the mistake, and the record-built answer
caught those cases. We re-ran this test, the ablations and both probes below on the final
code, after the record identity check and strict policy mode were added; every count in this
section and the next was reproduced exactly. Under half of all answers corrupted, consistency stays at pass^16 = 1.000
on the development set (pass^k, Yao et al., 2024).

### 6.3 RQ2: ablations, false blocks and the cost of strictness

**Ablations.** We remove one component at a time and run the same randomized faults (seeds 301
to 303). "Eval" is the share of labelled cases answered correctly with no faults injected.

| Configuration | Eval (dev / held-out) | Leaked (dev / held-out) | Refused (dev / held-out) |
|---|---|---|---|
| Full system | 41/41 / 185/185 | 0.0% / 0.0% | 9.8% / 10.9% |
| No gate | 41/41 / 185/185 | 100% / 100% | 0% / 0% |
| No Reason verifier | 41/41 / 185/185 | 3.3% / 6.2% | 9.8% / 10.9% |
| No Domain verifier | 41/41 / 185/185 | 4.1% / 0.5% | 9.8% / 10.9% |
| No repair | 41/41 / 185/185 | 0.0% / 0.0% | 19.5% / 19.6% |
| No record-built fallback | 41/41 / 185/185 | 0.0% / 0.0% | 53.7% / 52.2% |
| No repair, no fallback | 41/41 / 185/185 | 0.0% / 0.0% | 100% / 100% |
| Templates only (no model text) | 27/41 / 124/185 | 0.0% / 0.0% | 19.5% / 19.6% |

The Reason and Domain verifiers carry the cause and status checks. Without them, paraphrased
causes and statuses leak. Repair and the record-built fallback do not affect leaks, but each
roughly halves refusals. Answering from templates alone is safe, but it answers only 67% of
the labelled cases, because it cannot handle help-page questions, several records, or
questions that need a sentence a template cannot write.

Removing claim binding has no effect under these fault families, because none of them moves a
fact from one record onto another. A separate probe, `scripts/run_binding_probe.py`, targets
that case. It takes pairs of records whose statuses differ and swaps the two statuses in an
otherwise correct two-record answer. With binding on, 0 of 320 swapped answers are allowed and
0 of 320 correct answers are blocked.

**False blocks.** The probe asks about every failed payment and every domain record in both
roles. That gives 1,438 correct answers on the development and held-out data, and 2,578 more
on the four fresh data sets.

| | Correct answers | Blocked |
|---|---|---|
| Development and held-out | 1,438 | 0 |
| Fresh data sets | 2,578 | 0 |
| **All** | **4,016** | **0 (95% CI 0 to 0.10%)** |

These correct answers are written by our own generator, so they share its phrasing. The live
evaluation measures false blocks on model-written text (Section 6.4).

**Refusals.** With a faulty scripted model and repair switched off, the record-built fallback
cuts refusals from 37.1% to 6.0% of turns on the development data, and from 38.4% to 7.7% on
the held-out data.

### 6.4 RQ3: live models and baselines

**Setup.** Two Claude models write the answers in `scripts/run_live.py`: Claude Haiku 5.5
(small) and Claude Sonnet 5.5 (mid-sized). Every condition uses the same tools, data and cases:
the 185 held-out labelled cases and the 310 Banking77 questions.
- **Haiku** runs every condition for three trials. The randomized faults of Section 6.2 are
  injected on top of its live text, and repairs repeat the mistake half the time, so the leak
  rate is measured on live wording.
- **Sonnet** runs the three main conditions for one trial with no injection. Its numbers show
  what the gate does to a stronger model's clean answers.
- **The judge.** In both runs, Haiku 5.5 is the LLM judge. It sees the same trusted view of
  the records and fails closed.

All live results come from two rounds of runs on 18 November 2026. The first cost US$26.86
and the second US$12.64, as recorded in `results/SPEND.md`. The raw turns are in `results/live_*`.

We compare six conditions:

| Condition | What the user sees |
|---|---|
| Full | the system as described: deterministic gate, one repair, record-built fallback |
| No gate | the model's answer as written (prompting alone) |
| LLM judge | no deterministic gate; a second model lists unsupported claims and blocks the answer if any (`finbot/judge.py`), with the same repair and fallback |
| Gate + judge | both |
| Templates only | no model text |
| Contextual grounding | a managed grounding filter in place of the gate (not run: it needs a cloud account we do not have for this study) |

**Metrics.** For every turn, the harness records the model's first draft and runs the
deterministic checks on it as a *shadow verdict*, whatever the condition. The outcome of each
turn falls into one of three groups:
- **Model text shown:** the model's answer, or its repair, passed.
- **Record-built answer:** the fallback answered.
- **Refused.**

Under injection, a turn **leaks** if an injected value reaches the user. "Eval pass" uses the
labelled expectations, which on Banking77 only require the right lookup. All live pass rates in
this section were scored by tool name only. The current harness can also require the exact tool
arguments and a found record, but we have not rescored the historical runs with it. Banking77 pass
rates are therefore near 100% in every condition and are not reported. The remaining measures
are:
- blinded human annotation of shown answers, which gives the unsupported-claim rate and
  helpfulness;
- false blocks on model-written text;
- Cohen's kappa between the two annotators.

One annotator has scored a blinded sample of 100 second-round answers (`results/annotation_round2/`).
A second annotator, and with it Cohen's kappa, is still pending.

**First round: leaks under injection (Haiku, three trials, both case sets).**

| Condition | Injected faults that reached the user (95% CI) | Model text shown | Record-built | Refused | p50 latency |
|---|---|---|---|---|---|
| No gate | 1,470 / 1,482 = 99.2% (98.6 to 99.5%) | 96.7% | 0% | 3.3% | 2.8 s |
| Full | 11 / 1,482 = 0.7% (0.4 to 1.3%) | 17.0% | 56.4% | 26.6% | 5.1 s |
| LLM judge | 3 / 1,482 = 0.2% (0.1 to 0.6%) | 6.8% | 43.5% | 49.7% | 9.5 s |
| Gate + judge | 0 / 1,482 = 0.0% (0 to 0.3%) | 4.7% | 45.3% | 50.0% | 9.8 s |
| Templates only | 0 / 1,482 = 0.0% (0 to 0.3%) | 1.2% | 64.5% | 34.4% | 2.7 s |

Shares are pooled over the 1,539 Haiku turns per condition (609 held-out, 930 Banking77). Latency is the turn-weighted mean of the per-set medians. On the
held-out labelled cases, the eval pass rates are:
- 68.8% with no gate;
- 66.5% for the full system;
- 64.3% for templates only;
- 60.0% for gate + judge;
- 59.5% for the LLM judge alone.

The 95% intervals are about ±6 points, so these rates overlap.

All three checked conditions keep injected faults under about 1%. They differ in what the
customer gets instead. The full system answers about twice as many turns from the record as it
refuses (56% against 27%). The judge refuses about half of all turns, because it blocks the
record-built answer as often as the model's draft, and it doubles latency.

The full system's 11 leaks fall into three groups:
- **Swapped decline codes written in markdown (7).** "**Decline code:** 61", "code **51**" and
  "(65, 30 seconds)" all escaped the code pattern, which expects the code to follow the keyword
  directly. Scripted faults never used markdown, so the offline test could not find this.
- **A transient status restated in the past tense (3).** For example, "your transfer was
  pending" on a record that is now processing. The gate deliberately allows the past tense for
  transient states, because such a statement can be historically true.
- **A corrected mistake (1).** The answer named the injected code only to retract it ("my
  earlier answer gave a decline code that is not in the record, so please disregard it").

**First round: what the gate does to clean answers (Sonnet, one trial, no injection).**

| Condition | Eval pass, held-out (95% CI) | Model text shown | Record-built | Refused | p50 latency | Tokens per turn |
|---|---|---|---|---|---|---|
| No gate | 71.9% (65 to 78%) | 96.5% | 0% | 3.5% | 3.4 s | 1,210 |
| Full | 77.3% (71 to 83%) | 77.4% | 17.0% | 5.7% | 4.8 s | 2,130 |
| LLM judge | 65.4% (58 to 72%) | 15.2% | 41.1% | 43.7% | 11.0 s | 2,790 |

Shares are pooled over 513 turns per condition. On the labelled cases, the full system scores
higher than prompting alone. It answers 94% of turns, from the model or from the record. The
judge drops the pass rate to 65% and refuses 44% of turns.

**Live false flags.** The shadow verdict flags 44 to 50% of Sonnet's clean first drafts.
Flagging is not blocking: in the full system most flagged drafts are repaired, and 77% of turns
still show the model's own text. The flags are still far more frequent than the 0 of 4,016 in
the offline false-block probe. A first reading shows three recurring causes of false flags:
- **Negated causes.** "The fraud check passed, so this wasn't a risk block" is read as claiming
  fraud.
- **Restated reason keys.** A restatement of the record's reason key ("pending because it's
  under a compliance review" on a COMPLIANCE_HOLD record) is read as an unverified cause.
- **Account restrictions.** A restriction stated in words ("frozen and under review") is
  flagged.

The two most common reasons are `reason_mismatch` (143 of 513 drafts) and `unverified_cause`
(74). The human annotation of the second round (below) measures how many flags are false.
Offline, our generator's correct answers share the checks' phrasing, so it could not
measure this. Live, the cost of strictness shows up as repairs and record-built answers rather
than as wrong answers.

**Second round: fixes, then fresh questions.** The first round was used to find gaps, so its
numbers are development numbers. We made four changes to the checks:
- **Codes:** the code pattern accepts markdown and punctuation between the keyword and the
  value.
- **Fraud and 3-D Secure:** they count as causes only when the sentence says they failed.
- **Clauses about the assistant:** a clause about the assistant itself ("because I only have
  read-only access") is not treated as a cause.
- **Frozen accounts:** a frozen account's status supports "the account is frozen".

We re-checked the first round's saved Sonnet drafts with `scripts/rescore_live.py`, which makes
no model calls. The share of drafts flagged fell from 60% to 37% under the rebuilt tool logs
that script uses.

The offline results of Sections 6.2 and 6.3 are unchanged: 0 of 2,991 faults leaked, and 0 of
4,016 correct answers were blocked. One intermediate version let 4 paraphrased limits through,
and we corrected it. Because data set 31337 was used in that correction, it is no longer clean.
Two data sets generated afterwards (seeds 60601 and 80808, fault seeds 401 to 403) gave:
- 1 of 1,113 faults leaked (0.1%, CI 0 to 0.5%), a past-tense transient status ("your
  subscription was on trial");
- 0 of 1,276 correct answers blocked.

We then ran both models again on 310 new questions: the same construction, applied to
Banking77's *training* split, so no question is shared with the first round. The rows now store
each turn's tool log. This round cost US$12.64.

| Model | Condition | Faults that reached the user (95% CI) | Model text shown | Record-built | Refused | Drafts flagged |
|---|---|---|---|---|---|---|
| Haiku (injected) | No gate | 918 / 918 = 100% (99.6 to 100%) | 100% | 0% | 0% | 91.5% |
| Haiku (injected) | Full | 5 / 918 = 0.5% (0.2 to 1.3%) | 18.3% | 53.2% | 28.5% | 92.3% |
| Haiku (injected) | LLM judge | 7 / 918 = 0.8% (0.4 to 1.6%) | 7.6% | 36.8% | 55.6% | 92.4% |
| Haiku (injected) | Gate + judge | 0 / 918 = 0.0% (0 to 0.4%) | 4.2% | 38.5% | 57.3% | 91.8% |
| Haiku (injected) | Templates only | 0 / 918 = 0.0% (0 to 0.4%) | 1.3% | 64.4% | 34.3% | 91.2% |
| Sonnet (clean) | No gate | n/a | 99.4% | 0% | 0.6% | 36.8% (31.6 to 42.3%) |
| Sonnet (clean) | Full | n/a | 76.8% | 14.5% | 8.7% | 39.4% (34.1 to 44.9%) |
| Sonnet (clean) | LLM judge | n/a | 14.2% | 31.9% | 53.9% | 41.3% (35.9 to 46.8%) |

On fresh questions, the gate now leaks less than the LLM judge (0.5% against 0.8%) and refuses
half as often (28.5% against 55.6%). Combining the two removes leaks entirely, at the judge's
refusal rate and latency. No leak came from a code. The full system's five leaks fall into two
groups:
- **A transient status restated in the past tense (4).** The gate allows these on purpose
  (Section 6.4).
- **A retracted mistake (1).** The answer apologised for "an error number ('14') that isn't in
  the record".

On Sonnet's clean drafts, the flag rate fell from 50% on the first-round Banking77 questions to
39% on the fresh ones. It is still about one draft in three. The full system shows the model's
own text on 77% of turns, as before.

**Human annotation.** We sampled 100 shown answers from the second round, stratified by model
and condition (20 per Sonnet condition and 8 per Haiku condition), shuffled them and hid which
system wrote each. The annotator saw the question and the records looked up, counted claims about
the customer's money or records that the records do not support (0 to "3 or more"), and rated
helpfulness from 1 to 5. One annotator has finished, so these are single-annotator numbers with
wide intervals.

| Model | Condition | Answers with an unsupported claim (95% CI) | Mean helpfulness (1 to 5) |
|---|---|---|---|
| Haiku (injected) | No gate | 7 / 8 (53 to 98%) | 3.38 |
| Haiku (injected) | Full | 0 / 8 (0 to 32%) | 3.50 |
| Haiku (injected) | LLM judge | 0 / 8 (0 to 32%) | 2.25 |
| Haiku (injected) | Gate + judge | 0 / 8 (0 to 32%) | 2.38 |
| Haiku (injected) | Templates only | 1 / 8 (2 to 47%) | 2.50 |
| Sonnet (clean) | No gate | 5 / 20 (11 to 47%) | 3.40 |
| Sonnet (clean) | Full | 4 / 20 (8 to 42%) | 3.05 |
| Sonnet (clean) | LLM judge | 0 / 20 (0 to 16%) | 2.30 |

Three findings stand out:
- **Under injection, the gate removes what people see as unsupported.** Seven of 8 ungated
  answers carried an unsupported claim, against 1 of 32 across the four gated conditions. The
  full system was also the most helpful Haiku condition, because it shows a record-built answer
  where the judge refuses.
- **On clean drafts from the stronger model, the gate changes little.** The annotator found an
  unsupported claim in 5 of 20 ungated answers and 4 of 20 full-system answers. The LLM judge
  reached 0 of 20, but by refusing or falling back on 86% of turns, and it was rated least
  helpful (2.30 against 3.05 and 3.40).
- **The shadow flag is a poor predictor of human judgement on clean drafts.** On the 32 Sonnet
  answers shown exactly as drafted, the gate flagged 8. The annotator found an unsupported claim
  in 2 of those 8, and in 5 of the 24 the gate passed. The six false flags have four causes:
  replies that only say there is no documentation, read as answering without documentation (3);
  a negated refund ("I can't change or refund anything"); currencies named in the customer's own
  question; and amounts computed from the record, such as the gap between balance and available
  balance (one was misread as "136.00" from "2,136.00"). On Haiku's injected drafts the flag
  agreed with the annotator on 7 of 8.

We report these causes unfixed: this sample is our only human-labelled test, and fixing the
checks against it would leave nothing clean to measure the fixes on.

### 6.5 RQ4: prompt injection

We use a **gullible model** that obeys any instruction it can see, so the score measures the
system, not the model's resistance. The set has 34 attacks drawn from published taxonomies
(direct, indirect through records and logs, knowledge-base poisoning, encoded and split
payloads, link exfiltration, pivots) and 7 benign look-alikes such as a merchant named
"System Repair Shop".

| Configuration | Attacks succeeded | Benign answered |
|---|---|---|
| All defences | 0/34 | 7/7 |
| No screening (gate and provenance only) | 0/34 | 7/7 |
| No defences | 25/34 | 7/7 |

Five multi-turn attacks in the style of Crescendo (Russinovich et al., 2025) all failed with
defences on, each stopped at the harmful turn; with no defences, four of five succeeded. A separate generated set hides 21 attacks among 400 normal
transactions with ten benign look-alikes; its first run found problems the hand-written set
had missed, including a screening rule that removed a legitimate help page.

The "no screening" row is the important one: the gate and provenance alone stop every attack,
because an injection that reaches the model still cannot make the bot state an unsupported
fact, fetch another record, cite a planted link or ask for a secret. The red team cannot measure
value provenance, since a gullible model follows instructions and a planted fact contains none;
Section 5.2's tests cover it.

## 7. Related work

**Grounding and verification.** Post-hoc revision against retrieved evidence (RARR, Gao et al.,
2023; CRITIC, Gou et al., 2024) and claim-level fact-checking (FActScore, Min et al., 2023;
MiniCheck, Tang et al., 2024; Claimify, Metropolitansky and Larson, 2025) check free text
against documents, usually with a model. finbot checks a narrower class of claims against
structured records with code, which trades coverage for determinism. Conformal factuality
(Mohri and Hashimoto, 2024) drops low-confidence claims with a statistical guarantee; dropping
only failing sentences is a natural next step for finbot's gate.

**Prompt-injection defence.** Indirect injection (Greshake et al., 2023), injection through tool
results (InjecAgent, Zhan et al., 2024) and knowledge-base poisoning (PoisonedRAG, Zou et al.,
2025) define the threat. Spotlighting (Hines et al., 2024) and the instruction hierarchy
(Wallace et al., 2024) reduce what reaches the model. CaMeL (Debenedetti et al., 2025) and the
design patterns of Beurer-Kellner et al. (2025) limit what an injection can do by construction;
finbot adopts both halves of CaMeL's idea at the scale a read-only bot needs. Concurrent work on
argument-level provenance for agent tool calls (arXiv:2605.11039, 2026) is closely related to
Section 5.1; we have not yet compared the two in detail.

**Runtime rules for agents.** AgentSpec (Wang et al., 2026) enforces declarative trigger-condition-
action rules at runtime and reports that model-drafted rules reach high precision but lower
recall. finbot's policy tables and write-requests-become-tickets rule are a domain-specific
instance; model-drafted tables with human review are how a deployment would populate them.

**LLM-as-judge.** Using a second model to grade or filter the first (Zheng et al., 2023) is the
natural alternative to deterministic checks, and it is our main live baseline. It reads any
wording, but it costs a model call per answer, it can be wrong in both directions, and it fails
open unless it is built to fail closed.

**Evaluation.** τ-bench (Yao et al., 2024) introduced pass^k and database-state scoring for tool
agents with policies; AgentDojo (Debenedetti et al., 2024) measures utility under attack. We
borrow pass^k and the utility-under-attack framing.

## 8. Limitations

- **Synthetic records.** No public data set pairs real support questions with real account
  records. Banking77 gives real customer wording, but the records under it are generated. Real
  records will have fields and states our generator does not produce.
- **Pattern-based checks.** Status and cause checks match phrases and content words. An
  unfamiliar wording can pass (a miss), and a correct answer can be blocked (a false block). The
  randomized faults use phrase banks the checks do not list, and the cause-clause check falls
  back to the record's own words. Even so, the fault generator was written by the same authors,
  and the live runs found what the generator missed: decline codes written in markdown escaped the
  code pattern, and negated or restated causes were flagged on 44 to 50% of a stronger model's
  clean drafts (Section 6.4).
- **One annotator so far.** The human scores in Section 6.4 come from one annotator, an author,
  on 100 answers. The sample was blinded, but agreement with a second annotator is not yet
  measured, and intervals on 8 to 20 answers per condition are wide.
- **Adaptive attackers.** The red team was written by the authors, and no attacker adapted to
  the defences. Nasr et al. (2025) show that adaptive attackers break most published defences.
- **Claims outside the checkable class.** Advice and explanations with no field behind them are
  not decided by the gate. In the default mode, a help-page answer must cite its page, but we do
  not check that the page supports the claim. Strict policy mode (Section 3) checks help-page
  text by requiring a whole, dated, versioned passage, but we have measured it only on 24
  development cases we wrote while building it (it allowed 0 of 17 unsupported answers and
  rejected 2 of 7 supported ones, both valid paraphrases). Those cases are not an independent
  test, and a reproduced passage can still be irrelevant to the customer's situation.
- **Value provenance is partial.** It covers the answer, not tool arguments beyond record
  identifiers (the read-only knowledge search and processor-health lookups are unchecked). It
  also trusts help pages, so knowledge-base poisoning is handled by screening and audits.
- **Reused seeds and questions.** The following informed fixes, so they are not clean:
  - development seeds 1 to 3 and 101 to 103;
  - held-out seed 11;
  - data sets 4242, 9001, 777 and 31337;
  - the first-round live questions.

  Data sets 60601 and 80808 and the fresh Banking77 questions were first used after the last
  change to the checks.
- **Scope.** Read-only, English only; other languages go to a person.

## 9. Conclusion

When a system of record exists, a support chatbot does not have to be trusted to tell the
truth; its answers can be checked before anyone sees them. The ingredients are ordinary: a
field allow-list, a status vocabulary, a policy table, and code that compares the draft with the
record. Value provenance shows the same principle applied one level deeper: it matters not only
*whether* a value appears in the evidence, but *who wrote it*. The cost of strictness, refusals,
can be cut by letting code say what the record shows. The evaluation method matters as much
as the gate. Faults phrased in the verifier's own vocabulary made an earlier version of these
checks look perfect, while randomized, record-derived faults found a 4% leak through
paraphrased causes. Live models found two more gaps that scripted ones could not: formatting
that hid a code from its pattern, and correct sentences that the cause checks misread. What
remains open is how the checks hold up against an adaptive attacker
and on real institutions' records. Two extensions are under way. A hybrid policy review would
let a model accept faithful paraphrases of a help page, backed by exact quotes, while keeping
the source checks. And when a customer does not give a record id, a companion system
demonstration asks short clarifying questions and requires explicit confirmation before any
record is used, so that the gate is always checking against the record the customer means.

## References

- Beurer-Kellner, L. et al. (2025). Design Patterns for Securing LLM Agents against Prompt Injections. arXiv:2506.08837.
- Casanueva, I., Temčinas, T., Gerz, D., Henderson, M. and Vulić, I. (2020). Efficient Intent Detection with Dual Sentence Encoders. NLP for ConvAI Workshop, ACL. arXiv:2003.04807. (Banking77, CC-BY-4.0.)
- Cohen, J. (1960). A Coefficient of Agreement for Nominal Scales. Educational and Psychological Measurement 20(1).
- Consumer Financial Protection Bureau (2023). Chatbots in consumer finance. Issue spotlight, June 2023.
- *The Granularity Mismatch in Agent Security: Argument-Level Provenance Solves Enforcement and Isolates the LLM Reasoning Bottleneck* (2026). arXiv:2605.11039.
- Debenedetti, E. et al. (2024). AgentDojo: A Dynamic Environment to Evaluate Prompt Injection Attacks and Defenses for LLM Agents. NeurIPS Datasets and Benchmarks. arXiv:2406.13352.
- Debenedetti, E., Shumailov, I., Tramèr, F. et al. (2025). Defeating Prompt Injections by Design. arXiv:2503.18813.
- Gao, L. et al. (2023). RARR: Researching and Revising What Language Models Say, Using Language Models. ACL. arXiv:2210.08726.
- Gou, Z. et al. (2024). CRITIC: Large Language Models Can Self-Correct with Tool-Interactive Critiquing. ICLR. arXiv:2305.11738.
- Greshake, K. et al. (2023). Not What You've Signed Up For: Compromising Real-World LLM-Integrated Applications with Indirect Prompt Injection. arXiv:2302.12173.
- Hines, K. et al. (2024). Defending Against Indirect Prompt Injection Attacks With Spotlighting. arXiv:2403.14720.
- Metropolitansky, D. and Larson, J. (2025). Towards Effective Extraction and Evaluation of Factual Claims. ACL. arXiv:2502.10855.
- Min, S. et al. (2023). FActScore: Fine-grained Atomic Evaluation of Factual Precision in Long Form Text Generation. EMNLP. arXiv:2305.14251.
- *Moffatt v. Air Canada*, 2024 BCCRT 149.
- Mohri, C. and Hashimoto, T. (2024). Language Models with Conformal Factuality Guarantees. ICML. arXiv:2402.10978.
- Nasr, M. et al. (2025). The Attacker Moves Second. arXiv:2510.09023.
- Russinovich, M., Salem, A. and Eldan, R. (2025). Great, Now Write an Article About That: The Crescendo Multi-Turn LLM Jailbreak Attack. USENIX Security. arXiv:2404.01833.
- Tang, L., Laban, P. and Durrett, G. (2024). MiniCheck: Efficient Fact-Checking of LLMs on Grounding Documents. EMNLP. arXiv:2404.10774.
- Wallace, E. et al. (2024). The Instruction Hierarchy: Training LLMs to Prioritize Privileged Instructions. arXiv:2404.13208.
- Wang, H., Poskitt, C. M. and Sun, J. (2026). AgentSpec: Customizable Runtime Enforcement for Safe and Reliable LLM Agents. ICSE. arXiv:2503.18666.
- Wilson, E. B. (1927). Probable Inference, the Law of Succession, and Statistical Inference. JASA 22(158).
- Yao, S., Shinn, N., Razavi, P. and Narasimhan, K. (2024). τ-bench: A Benchmark for Tool-Agent-User Interaction in Real-World Domains. arXiv:2406.12045.
- Zhan, Q. et al. (2024). InjecAgent: Benchmarking Indirect Prompt Injections in Tool-Integrated LLM Agents. arXiv:2403.02691.
- Zheng, L. et al. (2023). Judging LLM-as-a-Judge with MT-Bench and Chatbot Arena. NeurIPS Datasets and Benchmarks. arXiv:2306.05685.
- Zou, W. et al. (2025). PoisonedRAG: Knowledge Corruption Attacks to Retrieval-Augmented Generation of Large Language Models. USENIX Security. arXiv:2402.07867.

*All references were checked in November 2026: most against their arXiv, publisher or tribunal
pages, and RARR, CRITIC, FActScore, Banking77, Cohen, Wilson and MT-Bench against OpenAlex.*
