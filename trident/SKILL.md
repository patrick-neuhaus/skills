---
name: trident
description: "Review GitHub pull requests and git changes by proving behavior. Builds a persistent map of how the system works, runs the affected flows end to end with stress cases, and reports only bugs a replayed run confirms. Use for PR review, local diff review, range review, directory audit, or a bounded review-and-fix-until-clean campaign."
---

# Trident

Trident reviews a change by running it. It learns how the system around the
change works, proves the affected flows still do what they should, turns each
suspicion into a runnable prediction, and keeps only the bugs an independent
replay confirms. Tokens go to execution, not to reviewers arguing.

Pipeline: **Resolve -> Collect -> Context -> Plan -> Prove -> Replay ->
Finalize -> Render**. Shapes live in
[references/output-contract.md](references/output-contract.md); proof rules in
[references/proof-protocol.md](references/proof-protocol.md). The research
behind this design is in [references/evidence-basis.md](references/evidence-basis.md).

## Hard rules

These are checked by `scripts/stage_gate.py` and `scripts/review_state.py`
against the **Run Ledger** in `$RUN_DIR/ledger` (`scripts/run_ledger.py`), not
by your own judgment. A review that skips one ends in `no_verdict`, and Trident
Converge and trident-eval reject any result `finalize --run-dir` did not sign.

- Run every proof command through the ledger, from the Prover and the Replay
  agent alike:
  `python3 scripts/run_ledger.py exec --run-dir "$RUN_DIR" --label <proof_id> --cwd <worktree> -- <command>`.
  It prints the output and `TRIDENT_EXEC exec_id=...`; cite those ids in the
  proof's `exec_ids`. The cited command asserts the intended behavior: `held`
  means its last cited run exited 0, `failed` means it exited non-zero.
- Prepare every worktree (Prover, base, Replay) with
  `python3 scripts/prepare_env.py --worktree <worktree> [--cwd <subdir>] --run-dir "$RUN_DIR" --json`,
  never a hand-run install. It runs the lockfile-exact install with the
  repository's Node version and clones cached dependencies on a hit.
- Each stage ends with its gate command passing; a passing gate is recorded in
  a hash chain. Fix the listed violations; never edit an artifact to make a
  gate pass without doing the work, and never edit the envelope after the
  replay gate: finalize refuses an envelope that differs from the one it passed.
- A Behavior Proof is `executed` only with its command, an output excerpt, and
  `exec_ids` from the ledger.
  `blocked` and `not_applicable` need a reason. `affected-flow-e2e` and
  `existing-tests-at-head` are never `not_applicable`. `not_checked` at
  finalize means the review is incomplete.
- A proof stops at `traced` only for one of the allowed execution blockers
  listed in [references/proof-protocol.md](references/proof-protocol.md).
  "Too slow", "too complex", or "obvious from the code" are not blockers.
- A correctness result exists only with a Proof Recipe or a traced path. A
  failed Behavior Proof must become a result carrying its `behavior_proof_id`.
- Replay is a separate agent. The orchestrator and the Prover that wrote a
  recipe never replay it.
- Blocking results need `replay.state: confirmed`. P3 results that were never
  run or traced, and any result replay contradicted, are dropped at finalize.

## Campaign routing: review and fix until clean

When the request alternates Trident and Trident Fix, invokes a review/fix loop,
or asks to keep fixing until clean, run one bounded `trident-converge` campaign.
The campaign owns continuation; individual Trident reviews never authorize the
next fix.

Use this sequence:

1. Run one complete Trident baseline at a resolved PR head and initialize the
   convergence ledger from its finalized `trident-result-v1` envelope (the
   output of `scripts/review_state.py finalize`, so unproven claims are
   already out of `results`).
2. When the deterministic decision is `needs_fix`, send only open blocking
   ledger entries to Trident Fix. Require behavioral proof and a delivery record
   keyed by the persistent `TC-*` campaign key.
3. Run a closure review that replays every prior Proof Recipe (each must now
   pass at the fixed head), then proves the exact fix delta, affected
   callers/contracts/tests, and invalidated checks. Establish differential
   provenance for every newly fingerprinted blocking result.
4. Read the deterministic campaign decision. Only `needs_fix` permits a second
   correction. The campaign ceiling is two corrections and is not configurable
   above two.

Classify closure results before deciding:

- `repeat_prior` or `root_cause_not_fixed`: the semantic finding is already in
  the ledger;
- `fix_regression`: differential evidence proves the behavior was absent before
  the fix and the finding is anchored in the fix delta;
- `preexisting_uncovered`: differential evidence proves the blocker predates
  the fix;
- `insufficient_provenance`: the origin cannot be established.

Terminal decisions are mandatory: `converged` finishes cleanly;
`discovery_incomplete`, `non_convergent`, and `blocked` finish with
`no_verdict`. A terminal decision starts neither another Trident review nor
another fix. P3, advisories, non-mandatory Spec results, Removal results, and
Coverage Gaps remain reported without authorizing a correction cycle.

Load the installed `trident-converge` skill for its campaign artifact contract,
semantic fingerprinting, CLI commands, and deterministic decision helper.

**Completion:** the campaign has one terminal decision, every blocking ledger
entry is accounted for, and no authorized correction or review cycle remains.

## 1. Resolve one Review Snapshot

Detect targets in this order: GitHub PR URL/number, explicit range, directory,
staged, all-local, then unstaged. In PR mode resolve the PR number, base/head
refs, and SHAs with `gh`. Create a run directory outside the repository
(`RUN_DIR=$(mktemp -d -t trident)`) and a detached worktree at the reviewed
head inside it; register cleanup before anything else runs. Without `gh`,
review resolvable local refs and state that GitHub metadata and CI are absent.

**Completion:** a resolved head SHA (and base SHA for PR/range), a detached
worktree under `$RUN_DIR`, and cleanup registered.

## 2. Collect Triage Evidence

```bash
python3 scripts/collect_triage.py --repo "$REPO_ROOT" --mode pr --pr "$PR_NUMBER" --base "$BASE_SHA" --head "$HEAD_SHA" > "$RUN_DIR/triage.json"
# other modes: --mode range --base --head | staged | unstaged | all-local | dir --dir "$DIRECTORY"
python3 scripts/triage_policy.py --input "$RUN_DIR/triage.json" [--requested-depth quick|deep] > "$RUN_DIR/plan.json"
```

The collector is read-only. Besides the manifest, signals, CI, and specs, it
reports `verification_assets` (verify skills, harnesses, related tests per
changed file, native targets), `change_history` (recent commits and fix/revert
history per touched file), and `github.execution_trust`.

The policy emits the minimum Review Plan: Risk Map, capabilities, required
checks, `required_proofs`, `stress_profile`, and agent budget. You may add an
item with a one-line reason; never remove a policy item. Read
[references/triage-rules.md](references/triage-rules.md). Show the plan and
continue; it is not an approval gate.

**Completion:** `triage.json` and `plan.json` exist, and every required check
and proof has a pending disposition.

## 3. Build context before judging anything

Read [references/system-map.md](references/system-map.md).

1. Run `scripts/system_map.py status` (or `init` on the first review of this
   repository). Refresh every section it lists: re-read anchors, correct the
   text, `stamp` at the reviewed head.
2. Build the **Impact Set** from `impact_candidates`: confirm every usage of
   each changed symbol, follow changed data (fields, columns, payloads, masks)
   to every reader and writer, and walk each usage up to its entry point. Only
   the Impact Set is tested; never the whole codebase.
3. Write the Change Context Brief: intent, affected flows (entry point ->
   changed symbols -> sink), contracts on both sides, the one to three safety
   facts the change depends on, existing tests and what they exercise, how to
   run each flow, and hazards from history.
4. Discover standards with `rg --files`/`rg`: AGENTS.md, CLAUDE.md,
   CONTRIBUTING, ADRs, specs. Precedence: correctness/security/integrity
   invariants, valid requirements, ADRs, repository standards, then heuristics.

Use [prompts/context-prompt.md](prompts/context-prompt.md) as a subagent at
deep depth or when the map is missing; otherwise do it yourself. Either way,
write the `system_context` object to `$RUN_DIR/context.json` and run:

```bash
python3 scripts/system_map.py status --repo "$REPO_ROOT" --head "$HEAD_SHA" --triage "$RUN_DIR/triage.json" > "$RUN_DIR/map-status.json"
python3 scripts/stage_gate.py context --run-dir "$RUN_DIR" --triage "$RUN_DIR/triage.json" --context "$RUN_DIR/context.json" --map-status "$RUN_DIR/map-status.json"
```

**Completion:** the context gate passes: every candidate usage is in a flow's
`paths`, in an equivalence class, or dismissed with a reason; every affected
flow has an entry point, a sink, and `exercise` or `cannot_run_reason`; the
brief has safety facts; every section in `refresh` is stamped.

## 4. Plan the proofs

Decide the **Execution Trust Gate**: run PR code only for a same-repository PR
(`execution_trust.same_repository`), a local mode, or a fork the user
explicitly allowed. Otherwise all proofs are `blocked: untrusted_fork_code`
and Provers work at the `traced` level.

Split the work into Prover scopes by affected flow, near 400 changed lines or
20 files each, within the plan's budget. Give each scope its flows, the
[risk questions](references/risk-questions.md) for its active capabilities,
its required proofs, and the stress profile. When a valid Requirement Source
exists, map each mandatory acceptance criterion to a Behavior Proof.
A required proof that cannot apply here (for example, a migration proof when
the diff only mentions a schema in a comment) gets `not_applicable` with the
evidence; that is a disposition, not a removal. The stress profile arrives as
`stress-<kind>` proofs; assign them to the scope that owns the riskiest flow.

Write the scopes to `$RUN_DIR/scopes.json` as
`[{prover_id, worktree, flows: [...], proofs: [...]}]` and run:

```bash
python3 scripts/stage_gate.py plan --run-dir "$RUN_DIR" --plan "$RUN_DIR/plan.json" --scopes "$RUN_DIR/scopes.json" --context "$RUN_DIR/context.json"
```

**Completion:** the plan gate passes: every required proof and every affected
flow is assigned to exactly one Prover scope, within the agent ceiling.

## 5. Prove

Dispatch [prompts/prover-prompt.md](prompts/prover-prompt.md), one Prover per
scope, in parallel, each in its own detached worktree under `$RUN_DIR`, prepared with
`scripts/prepare_env.py`. A
Prover first proves the change works (essential path of each flow, required
proofs, stress), then proves or drops each suspicion with a Proof Recipe.
Run [prompts/spec-alignment-prompt.md](prompts/spec-alignment-prompt.md) when
the Spec Gate is open and
[prompts/removal-dead-code-prompt.md](prompts/removal-dead-code-prompt.md)
for deletions. Run the `thermo-nuclear-code-quality-review` skill as the
Maintainability lens only when the Thermo Gate passes and the skill is installed.

Merge Prover output into `$RUN_DIR/envelope.json`: one result per root cause,
all locations kept. Apply the signal policy in
[references/proof-protocol.md](references/proof-protocol.md); drop anything
that is not a proven or traced wrong outcome. Satisfy remaining required checks
with exact-head CI or the narrowest repository-native command. Then run:

```bash
python3 scripts/stage_gate.py prove --run-dir "$RUN_DIR" --plan "$RUN_DIR/plan.json" --envelope "$RUN_DIR/envelope.json"
```

If a Prover returned `not_checked`, an `executed` proof without evidence, or a
traced claim without an allowed blocker, send that Prover back to finish; do
not relabel it yourself.

**Completion:** the prove gate passes: every required proof has a finished
disposition with evidence or a reason, every failed proof has a result, and
every provisional result carries a Proof Recipe or an allowed
`execution_blocked` reason.

## 6. Replay

Create fresh detached worktrees at head and base. Write every recipe to
`$RUN_DIR/proofs.json`. Dispatch [prompts/replay-prompt.md](prompts/replay-prompt.md)
as a new agent that has not seen the Provers' output: it audits each recipe
without the Prover's reasoning, runs `scripts/replay_proofs.py --prepare`, re-traces
traced claims, and sets each result to `verified`, `rejected`, or
`insufficient_evidence`. Disagreements are settled by one more discriminating
run, never by debate. It runs `replay_proofs.py` with `--run-dir "$RUN_DIR"` so
each replayed recipe is recorded by content hash; the replay gate refuses a
verified result whose exact recipe was not replayed and confirmed, and one
whose recipe has no `setup` unless that replay ran with `--prepare`. A blocking claim
(P0-P2) proven by a failing test also carries a Candidate Fix: the smallest patch that
removes the defect, under which the same recipe must pass on replay. A proof that still
fails with the fix applied is `overfit` (it pins incidental behavior and would fail the
real fix) and is rejected; `candidate_fix.none` with a one-sentence reason is the only
way around it. Run this
even when there are zero results: the Replay agent still reruns
`affected-flow-e2e` and `existing-tests-at-head` through `run_ledger.py exec`
with label `replay:<proof_id>` and records them in the proof's
`replay_exec_ids`, so an approval rests on two independent runs. When its
rerun disagrees with the Prover, it sets `replay_state: mismatch` on that
proof, which becomes an Unproven risk. Merge its
envelope back into `$RUN_DIR/envelope.json` with `verification.independent: true`
and run:

```bash
python3 scripts/stage_gate.py replay --run-dir "$RUN_DIR" --envelope "$RUN_DIR/envelope.json"
```

**Completion:** the replay gate passes: every result has a replay state, every
`verified` blocker shows `confirmed`, and nothing is still provisional.

## 7. Refresh and finalize

Re-read the PR head before rendering. On movement, compute the delta, rerun
invalidated proofs and checks, and refresh at most twice; further movement ends
with `review_superseded`. Remove worktrees, stop processes this run started
(by PID), and remove containers and scratch state; keep `$RUN_DIR/ledger`,
`$RUN_DIR/proofs`, and `$RUN_DIR/artifacts`
until rendering ends. Then:

```bash
python3 scripts/review_state.py finalize --run-dir "$RUN_DIR" --input "$RUN_DIR/envelope.json" --cleanup-verified > "$RUN_DIR/final.json"
```

`finalize` applies the proof gate (unproven blockers become Unproven risks;
unrun P3s and replay-contradicted claims are dropped), assigns
`COR-*`/`MNT-*`/`SPEC-*`/`REM-*` IDs, computes completion, and derives the
verdict: `request_changes` for a confirmed blocker; `comment` for non-blocking
results or Unproven risks; `approve` only when the review is complete and
every approval-critical proof held; `no_verdict` when incomplete, including
any Behavior Proof left `not_checked`, `executed` without evidence, or
`failed` without a result, and any Run Ledger problem (a gate that never
passed, an envelope edited after the replay gate, a cited run that does not
exist or disagrees with its outcome). Only then does it sign the result
(`attestation.valid: true`); `review_state.py verify --input final.json` checks
a signature. Read `review_completion.blockers` and fix the cause; never
hand-edit the envelope around it. When `TRIDENT_RESULT_PATH` is set (trident-eval
sets it), finalize also writes the signed result there and copies
`$RUN_DIR/proofs` beside it.

`final.json` also lists `possible_duplicates`: verified results in the same
file with overlapping lines and the same failure signature or a near-identical
claim. Nothing is dropped for you. Merge each real duplicate group into one
result (the others become `rejected` with a `cross_references` pointer), then
rerun the replay gate and finalize.

**Completion:** `final.json` has a verdict and an attestation block, and cleanup
is verified.

## 8. Render and publish only on request

Return `render.developer_review`: verdict, head, blockers with their proof
line, Unproven risks, Behavior Proofs, and checks, with P3/advisories/gaps
under `<details>`. When verified results exist, also return
`render.remediation_markdown`; each item carries its Proof Recipe so Trident
Fix can rerun it before and after the fix. Return output in the response;
write files only when the user names a destination outside the repository.

Publishing to GitHub (`gh pr review`, comments, approvals, change requests)
requires an explicit user request in the current task.

## Completion criteria

Finish only when all four stage gates passed and are in the Run Ledger, the snapshot is current, every
manifest entry is accounted for, every planned check and proof has a finished
disposition, every reported blocker was confirmed by replay, the System Map is
stamped, `final.json` has a verdict other than `no_verdict` or names the
blocker that prevents one, rendering is complete, and temporary state is
cleaned up.

## References

- [references/proof-protocol.md](references/proof-protocol.md): proof levels, recipes, Behavior Proofs, stress, replay, execution safety, signal policy.
- [references/system-map.md](references/system-map.md): persistent System Map and the Change Context Brief.
- [references/output-contract.md](references/output-contract.md): canonical envelope, IDs, lifecycle, and rendering.
- [references/review-contract.md](references/review-contract.md): gates, evidence, freshness, and cleanup.
- [references/triage-rules.md](references/triage-rules.md): signals, Risk Map, required proofs, stress, and budgets.
- [references/risk-questions.md](references/risk-questions.md): question banks per capability.
- [references/tool-playbook.md](references/tool-playbook.md): finding how to run things, quick and deep modes.
- [references/removal-plan.md](references/removal-plan.md): Removal Gate evidence matrix.
- [references/evidence-basis.md](references/evidence-basis.md): research behind the design.
- `scripts/run_ledger.py`: the Run Ledger (`exec`, `show`), gate chain, and result signing.
