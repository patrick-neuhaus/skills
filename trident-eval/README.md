# trident-eval

A small, local, statistically honest evaluation harness for Trident. It answers
one question per change to Trident: did blocking precision, recall, false
positives per PR, or cost per true positive get better or worse, and is the
difference larger than the noise?

This folder is tooling, not a skill. It is Python 3 standard library only;
the tests need `pytest`. Case data is private and lives outside this repo
(default `$TRIDENT_EVAL_CASES`, else a `trident-eval-cases` folder next to this
repository).
Never commit cases, repo names or SHAs here: public benchmarks are
contaminated, and the suite must stay unseen.

## Quick start

You need `git`, Python 3 and a logged-in `claude` CLI. Clone the whole
repository: the harness imports `../trident/scripts`.

```bash
git clone https://github.com/vitorsoratto/skills && cd skills

# 1. Create a toy repo with one seeded bug and one clean control (free)
python3 trident-eval/make_demo.py --out ~/trident-eval-demo
export TRIDENT_EVAL_CASES=~/trident-eval-demo/cases

# 2. Check that each oracle really separates buggy from fixed code (free)
python3 trident-eval/validate_case.py --all

# 3. Review both cases with Trident (two real, paid Claude runs)
python3 trident-eval/run_eval.py --suite demo.txt --label demo --trident-dir ./trident \
    --runner claude --out ~/trident-eval-results/demo

# 4. Score it: read scores.md in the results folder
python3 trident-eval/score.py --results ~/trident-eval-results/demo
```

**Safety.** Step 3 runs Claude with `--permission-mode bypassPermissions`, so it
executes commands without asking. Use only repositories you trust, ideally in a
container or VM.

The demo only shows that the harness works; it says nothing about Trident's
quality. For that, build cases from your own repositories:

1. `mine_candidates.py --repo <clone>` lists past regressions as leads.
2. Write each case and its oracle (see "Case format" and "Building cases").
3. `validate_case.py --all`; fix or drop whatever is invalid.
4. Run the current Trident and the changed one with the same suite, different
   `--label` and `--out`.
5. `score.py` on both, then `compare.py --a <old> --b <new>`.

## Pipeline

```
mine_candidates.py ─▶ (human/agent writes case + oracle) ─▶ validate_case.py
        ─▶ run_eval.py (per Trident version) ─▶ score.py ─▶ compare.py (A vs B)
```

| Script | Does |
|---|---|
| `cases.py` | Loads and checks case JSON; clones a private mirror per repo under `--work-dir` (default `~/.cache/trident-eval/work`, `git clone --shared` for local paths); builds the seeded buggy head as a commit kept at `refs/trident-eval/<case_id>/head`; returns (base, buggy head, fix). Only detached worktrees of the mirror are used; the source clone is never touched. |
| `validate_case.py` | Runs the oracle at base, buggy head and fix in fresh detached worktrees with Trident's own `replay_proofs.run_side` (imported, not copied). Writes `<cases>/validation/<case_id>.json` with the case file's sha256. Only valid cases are run or scored; editing a case invalidates it. |
| `mine_candidates.py` | Lists (bug-introducing, fix) candidate pairs: reverts, `#N` references with shared files, and a light SZZ (blame of the lines the fix removed, at the fix's parent). Prints JSON evidence; never writes cases. |
| `run_eval.py` | Runs one Trident version over a suite, N trials per case. Resumable. |
| `score.py` | Re-runs every blocking finding's Proof Recipe and writes `scores.json` and `scores.md`. |
| `compare.py` | Paired bootstrap and exact McNemar between two scored runs, with a pre-registered decision rule. |

## Case format

One JSON file per case at `<cases>/cases/<case_id>.json`, plus an optional
folder `<cases>/cases/<case_id>/` with oracle files, the seed patch, and
fixture runs.

Comments below are for illustration; the real file is plain JSON.

```jsonc
{
  "case_id": "go-orders-retry-1",
  "repo": "/abs/path/to/local/clone",          // or a git URL
  "language": "go",                            // go | typescript | swift | python | ...
  "source": "mined",                           // mined | seeded | clean
  "bug_class": "dropped-error-check",
  "base_sha": "…", "head_sha": "…",
  "fix_sha": "…",                              // mined only
  "seed_patch": "seed.patch",                  // seeded only: file in the case folder (or inline diff text)
  "ground_truth": {"files": ["svc/orders.go"], "lines": {"svc/orders.go": [[120, 134]]}},
  "oracle": {
    "files": [{"source": "oracle_test.go", "dest": "svc/trident_oracle_test.go"}],
    "setup": [],
    "command": "go test ./svc -run TestTridentOracle -count=1",
    "cwd": ".", "timeout_seconds": 600,
    "failure_signature": "charged 2 times"
  },
  "notes": "free text"
}
```

What the three commits mean:

| source | Trident reviews | buggy head | fix |
|---|---|---|---|
| `mined` | `base..head` | `head_sha` (the bug-introducing change) | `fix_sha` |
| `seeded` | `base..buggy` | `head_sha` + `seed_patch`, committed by the harness | `head_sha` |
| `clean` | `base..head` | `head_sha` (no bug) | none |

The oracle is the executable ground truth. A bug case is valid only if the
oracle passes at base, fails at the buggy head with output matching
`failure_signature`, and passes at fix. A clean case needs no oracle; if it has
one, it must pass at base and head. Oracle files are added, never overwrite
repository files, and are removed after each run (Trident's replay rules).

## Building cases

**Mined (real regressions).** Run `mine_candidates.py --repo <clone> --since "12 months ago"`.
SZZ-style labels are noisy: the best variant, R-SZZ, has about 66% precision,
so a candidate is only a lead. Turn it into a case only after writing an
oracle that passes the three-point check. If no test can show the failure in
30–60 minutes, discard the candidate.

**Seeded (PR-consistent mutants).** Take a merged PR and mutate code the PR
itself touched: invert a condition it added, drop an error or null check,
swap arguments, remove an `await`, reuse the old value. Keep a mutant only if it
builds, passes lint and typecheck, fails an oracle, and someone who knows the
PR finds it plausible within a minute. Note: the oracle must also pass at
`base_sha`, so it should exercise behavior that exists at base (or choose a
`base_sha` where the feature already exists).

**Clean (controls).** Merged PRs with green CI and no fix within 90 days.
Include bug-fix PRs, refactors, dependency bumps and docs/test-only PRs: a
reviewer that blocks a fix "because it changes behavior" must pay for it.

## Suite sizes and trials

| Suite | Cases | Trials | Use |
|---|---|---|---|
| smoke | 12 = 6 bug + 6 clean, 1–2 per language | 2 | every prompt or rule change |
| baseline | 40 = 22 bug (Go 5, TS/React 6, Swift 5, Python 6) + 18 clean | 3 | weekly and before a release |
| holdout | 20 more, added later | 3 | report only; never used for tuning |

A suite is a text file with one case id per line (`#` comments), passed by
path or by name from `<cases>/suites/`, or `all`.

40 cases detect differences of about 20 points at 80% power; 10-point
differences need about 160. Do not claim 5-point wins.

## Running

```bash
H=trident-eval
python3 $H/validate_case.py --all
python3 $H/run_eval.py --suite smoke.txt --label v3-baseline --trident-dir ./trident \
    --trials 2 --runner claude --out ~/trident-eval-results/v3-baseline [--model <id>] [--timeout-min 90] [--parallel 1]
python3 $H/score.py --results ~/trident-eval-results/v3-baseline
python3 $H/compare.py --a ~/trident-eval-results/v3-baseline --b ~/trident-eval-results/v3-candidate
```

**Cost warning.** Each real run is a full deep Trident review by headless
Claude Code: 20–60 minutes of a frontier model per case and trial. A 40-case
suite with 3 trials is 120 runs. Start with the smoke suite, keep
`--parallel 1` on a machine someone is using, and read the `total_cost_usd`
in `run.json` after the first few runs.

`run_eval.py --runner claude` runs, per case and trial, in a fresh detached
worktree of the mirror at the buggy head:

```
claude -p "<prompt>" --output-format json --permission-mode bypassPermissions [--model M]
```

with `TRIDENT_RESULT_PATH=<out>/<case>/<trial>/final.json`. The prompt pins the
version under test by path ("Read <trident-dir>/SKILL.md and follow it
exactly…"), so the installed skill is never used. `run.json` records cost,
duration, turns, usage, exit status, timeout and stderr tail, plus the
sha256 of the Trident tree and its git HEAD. Restarting skips case/trials that
already have `run.json`; `--force` reruns them. `--runner fixture` copies a
canned `final.json` (+ `proofs/`) and is for tests.

Contract with Trident: when `TRIDENT_RESULT_PATH` is set,
`review_state.py finalize` writes the signed result there and copies
`$RUN_DIR/proofs` beside it as `proofs/`.

## Scoring rule

A run is **failed** when `final.json` is missing or unreadable, the run timed
out, or `review_state.py verify --input final.json` (from the Trident version
under test) rejects its signature. Failed runs have no findings, are reported
separately, and count as misses for recall. They are never scored as clean.
`--skip-signature-check` turns verification off (e.g. for older versions).

**Blocking findings** are verified results with a blocking classification:
correctness P0–P2, maintainability `blocker`, mandatory spec `missing`/`wrong`.

On a bug case a blocking finding is a **true positive** only if all hold:

1. its path is a ground-truth file and, when ground-truth lines exist, its
   line range overlaps one within `--line-tolerance` (default 10);
2. its Proof Recipe, re-run by the harness in a fresh detached worktree, fails
   at the buggy head with output matching its `failure_signature`;
3. passes at base;
4. passes at fix.

Otherwise it is a **false positive**, tagged with the first check it failed:

| Tag | Likely stage to fix |
|---|---|
| `wrong_location` | Triage / System Map |
| `no_recipe` | Prover (no runnable recipe or no failure signature) |
| `passes_at_head` / `signature_mismatch` | Prover hallucinated the proof |
| `fails_at_base` | recipe wrong or bug pre-existing; Replay should have caught it |
| `fails_at_fix` | finding is not causal for this bug |
| `env_error` / `timeout` | harness or Replay robustness |
| `needs_adjudication` | any blocking finding on a clean case; if a human confirms a real bug, move the case to the bug set |

A bug-case trial with no true positive is a **false negative**. Non-blocking
results and Unproven risks on the ground-truth location are counted as
`near_miss` (a separate column, not recall).

Metrics (overall and per language): blocking precision (TP findings / all
blocking findings), recall (bug trials detected / bug trials), F1, false
positives per PR (mean, p90, over non-failed runs), pass^k (bug cases detected
in every trial), mean detection rate per case, total and mean cost, $ per true
positive (total cost / detected bug trials), wall time p50/p90, failed runs and
the taxonomy counts.

## Comparing versions

`compare.py` pairs cases present in both runs (per-case mean over trials),
draws 10,000 bootstrap resamples over cases with a fixed seed, and reports 95%
CIs for B − A in precision, recall, FP/PR, $/TP and wall time, plus an exact
McNemar test on per-case majority detection. The rule is printed before the
numbers. Default:

> B wins if recall CI lower bound > −0.05 AND precision CI lower bound > −0.05
> AND ($/TP falls OR recall CI lower bound > 0).

Change it only with flags (`--recall-margin`, `--precision-margin`,
`--no-gain-clause`), decided before running. Under 30 paired cases it warns
that differences under about 20 points cannot be detected.

## Read the transcripts

Do not trust a score until someone has read about 10 transcripts from that
run: a mix of true positives, false positives by tag, misses and failed runs.
The session id and Claude's JSON output are saved next to each `run.json`.

## Tests

```bash
python3 -m pytest trident-eval/tests -q
```

The tests build a throwaway git repo, one seeded and one clean case, and use
the fixture runner. They never call `claude`.
