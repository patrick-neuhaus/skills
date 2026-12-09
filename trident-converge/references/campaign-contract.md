# Trident Convergence Campaign Contract

Use these artifacts with `scripts/convergence.py`. Store them outside the
reviewed repository.

## Inputs

### Trident review

Provide a canonical `trident-result-v1` JSON envelope. It must contain current
`review_snapshot.base_sha` and `head_sha`, `review_completion.status: complete`,
and final verified results with Trident IDs.

### Delivery

Map every open blocking ledger ID to one outcome:

```json
{
  "findings": {
    "TC-9d6b79450f6ed8784d58": {
      "status": "fixed",
      "trident_id": "COR-1",
      "evidence": ["focused reproduction passed"]
    }
  }
}
```

Use the ledger's `campaign_key` (`TC-<fingerprint>`) so Trident ordinal IDs may
restart safely between reviews. Include the current Trident ID as metadata, not
as the delivery key. Statuses are `fixed`, `stale`, `disproven`, or `blocked`.
A `fixed` outcome requires non-empty behavioral evidence.

### Fix delta

```json
{
  "from_head": "<previous reviewed SHA>",
  "to_head": "<pushed closure SHA>",
  "changed_paths": ["src/example.ts"]
}
```

The closure review head must equal `to_head`; `from_head` must equal the
campaign's previous head.

### Provenance

Record a differential check for each newly fingerprinted closure finding. Keys
may be the closure Trident ID or semantic fingerprint.

```json
{
  "findings": {
    "COR-2": {
      "present_before_fix": false,
      "evidence": ["reproduction passes at from_head and fails at to_head"]
    }
  }
}
```

`present_before_fix` is `true`, `false`, or `null`. Use `null` when the source
comparison cannot establish provenance. A new blocking finding with unknown
provenance produces `blocked`, not `fix_regression`.

When the closure rewrites the trigger or claim but differential analysis proves
it is the same semantic problem, add `same_as_fingerprint` to that finding's
provenance record. It must name an existing ledger fingerprint and include the
evidence for the equivalence. This explicit alias prevents prose variation from
manufacturing a new finding without turning fuzzy similarity into identity.

## Semantic identity

The fingerprint hashes normalized `axis`, `kind`, path, symbol, trigger, and
claim. Titles, Trident ordinal IDs, and line numbers are excluded so movement
does not manufacture a new finding. Proven semantic paraphrases use the explicit
alias above. Same fingerprint after a claimed fix is `root_cause_not_fixed`;
otherwise it is `repeat_prior`.

## New-finding classification

| Evidence | Classification |
|---|---|
| Fingerprint already in ledger and previously fixed | `root_cause_not_fixed` |
| Fingerprint already in ledger | `repeat_prior` |
| Absent before fix and anchored in the fix delta | `fix_regression` |
| Present before fix | `preexisting_uncovered` |
| Provenance unknown or absent-before outside fix delta | `insufficient_provenance` |

## Decisions

Decision precedence is deliberately conservative:

1. Missing/invalid delivery, blocked remediation, incomplete review, inconsistent
   SHA, or blocking `insufficient_provenance` -> `blocked`.
2. Blocking `preexisting_uncovered` -> `discovery_incomplete`.
3. Blocking repeat/root-cause/fix-regression before the ceiling -> `needs_fix`.
4. The same blocking set at the two-cycle ceiling -> `non_convergent`.
5. Otherwise -> `converged`.

P3 correctness, Maintainability `major|advisory`, non-mandatory Spec results,
Removal results, and Coverage Gaps are recorded but never authorize a new fix
cycle.
