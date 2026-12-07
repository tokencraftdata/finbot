# Explaining the project

## A 60-second explanation

“I built a first version of a repository-aware code review agent with Finbot and Iggy as its initial test beds. It reads a committed
change, gathers supporting code and tests through bounded read-only tools, and returns findings
anchored to inspected source lines. One shared engine uses repository-specific context profiles and Finbot's existing model adapters.

“The learning loop starts with human feedback. A model proposes a reusable lesson; a human
checks and accepts it. Lessons retain provenance, applicability conditions and exceptions.
Later reviews retrieve relevant lessons. Commit ancestry prevents lessons from later commits
being used in earlier reviews, and retirement preserves historical replay.

“I have tested the orchestration, citation validation and memory lifecycle with deterministic
fixtures. I have not yet demonstrated that memory improves real-world bug detection. My research
question is whether scoped lessons reduce repeated misses without increasing false positives,
particularly when architectural conventions change.”

## Five points to defend

1. **Repository understanding:** base-version engineering principles and style, plus on-demand
   source and test discovery. No claim of a complete automatically derived architecture graph.
2. **Agent behavior:** the model chooses read/search steps instead of receiving only a fixed diff.
3. **Learning mechanism:** persistent human-accepted context, not weight training or autonomous
   policy rewriting. Model-generated proposals are never automatically trusted.
4. **Reliability boundary:** exact source evidence is checked; semantic correctness still needs
   human or executable validation. A clean report is not a correctness guarantee.
5. **Evaluation:** compare the same model and budget with and without memory on time-ordered,
   held-out changes. Track regressions as well as improvements.

## A concrete hypothetical example

A new failover path returns a backup response without verification. The agent reads that path,
finds the existing boundary tests and reports the bypass with its trigger and consequence.
After a human validates the finding, the broader rule becomes “alternate response paths must
preserve verification.” A later repair-path change retrieves the lesson even though it occurs
in another file within the declared scope. This scenario illustrates the design; it is not a
claim that the prototype discovered an existing Finbot vulnerability.

## Questions you may get

- **Why not feed all 200 comments to the model?** Noise, cost, contradictions and obsolete rules.
  This version uses path-scoped bounded retrieval. Semantic retrieval remains future work.
- **What does self-learning mean here?** Model-assisted lesson extraction and persistent memory,
  with a human acceptance boundary. No automatic model-weight updates.
- **How do you prove a finding?** The prototype validates exact citations. Reproduction and
  regression testing are a separate human-controlled step, not an implemented agent capability.
- **What is novel?** Persistent rules already exist in prior work. The candidate research angle
  is review-specific applicability under architectural drift, with negative controls and
  executable supporting evidence. Novelty is still being investigated.
- **What did you measure?** Implementation contract tests. Detection precision, recall,
  reviewer effort and transfer have not yet been measured.

Credit AI assistance in implementation and research preparation. Explain the code and limitations
in your own words; do not claim unaided authorship, publication acceptance or unmeasured gains.
