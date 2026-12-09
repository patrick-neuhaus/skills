---
name: trident-converge
description: Converge a GitHub pull-request campaign that alternates Trident review and Trident Fix. Use when the user asks to review and fix until clean, rerun Trident after remediation, operate a review/fix loop, or stop repeated Trident runs from discovering an endless sequence of findings.
---

# Trident Converge

Own one bounded campaign: **Baseline -> Remediate -> Closure -> Decide**. Trident
reviews one snapshot; Trident Fix remediates one set; this skill alone decides
whether another remediation cycle is allowed.

## 1. Resolve the campaign

Resolve the GitHub PR, base SHA, current remote head, head repository, and
existing head branch. Create a temporary campaign directory outside the reviewed
repository. Read [references/campaign-contract.md](references/campaign-contract.md)
before creating its JSON artifacts.

Run one full Trident review for the current head, through its whole pipeline:
`convergence.py` accepts only a `final.json` signed by Trident's
`review_state.py finalize --run-dir` (its `attestation` block). A hand-written or
edited envelope is rejected, and so is a review that skipped Trident's gates.
Save the signed `final.json` unchanged, then initialize the ledger:

```bash
python3 scripts/convergence.py init \
  --review /path/to/baseline-review.json \
  --output /path/to/campaign.json
```

**Completion:** the baseline head is current, Trident Review Completion is
`complete`, every verified blocking result has a semantic fingerprint, and the
campaign decision is `converged` or `needs_fix`.

## 2. Remediate one ledger set

When the decision is `needs_fix`, invoke Trident Fix once with only the open
blocking ledger entries and their complete remediation handoff. Require its
delivery record as JSON using the campaign contract. Every included finding is
`fixed`, `stale`, `disproven`, or `blocked`; every `fixed` finding retains its
behavioral proof.

The first cycle remediates baseline blockers. A second cycle may remediate only
`root_cause_not_fixed`, `repeat_prior`, or `fix_regression` blockers admitted by
the closure decision.

**Completion:** every open blocking ledger entry has exactly one delivery
status, behavioral evidence accompanies every claimed fix, and the pushed SHA is
the current remote PR head.

## 3. Run a closure review

Compute the exact fix delta from the previously reviewed head to the pushed
head. Run a closure Trident review over:

- every prior reproduction and blocking contract;
- the fix delta;
- callers, callees, registrations, schemas, and tests invalidated by that delta;
- required checks invalidated by the fix.

Run it as a Trident review (gates, Run Ledger, replay, signed finalize) scoped
to these items; `advance` rejects an unsigned closure review just like `init`.
This is not another unbounded full-PR discovery pass. For every verified result
not already in the ledger, perform a differential source check against the
pre-fix head and record whether the behavior was present before the fix. Unknown
provenance stays unknown; path overlap alone is not proof of a regression.

Advance the ledger:

```bash
python3 scripts/convergence.py advance \
  --campaign /path/to/campaign.json \
  --review /path/to/closure-review.json \
  --delivery /path/to/delivery.json \
  --fix-delta /path/to/fix-delta.json \
  --provenance /path/to/provenance.json \
  --output /path/to/next-campaign.json
```

**Completion:** every closure finding is classified as `repeat_prior`,
`root_cause_not_fixed`, `fix_regression`, `preexisting_uncovered`, or
`insufficient_provenance`; the deterministic decision has been read from the
updated campaign.

## 4. Obey the terminal decision

- `converged`: finish. Prior blocking reproductions and invalidated critical
  checks pass; non-blocking observations remain reported without another fix.
- `needs_fix`: run Step 2 once more for the admitted blocking entries.
- `discovery_incomplete`: finish with `no_verdict`. A blocking problem predates
  the fix and exposes baseline coverage debt; report a fresh deep-review handoff.
- `non_convergent`: finish with `no_verdict`. The second correction cycle still
  has an admitted blocker; report root causes and evidence.
- `blocked`: finish with `no_verdict` and the missing delivery, provenance,
  verification, or repository authority.

Only `needs_fix` permits another Trident Fix. No terminal state starts another
Trident run. Never convert the two-cycle ceiling into approval: unresolved risk
ends as `no_verdict`.

## 5. Render the campaign record

Return the PR and head, terminal decision, cycle count, ledger grouped by
classification/status, executed checks, commits/push confirmation, and exact
blockers. Remove the temporary campaign directory only after the final record is
rendered; preserve its contents when needed to substantiate `blocked`,
`discovery_incomplete`, or `non_convergent`.

**Completion:** the campaign has exactly one terminal decision, no authorized
next cycle remains, every blocking ledger entry is accounted for, and temporary
state is removed or explicitly retained with its path and reason.
