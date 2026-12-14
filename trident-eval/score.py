#!/usr/bin/env python3
"""Score one results dir written by run_eval.py; write scores.json and scores.md.

A run is *failed* (no findings, counted separately, never silently clean) when
its final.json is missing or unreadable, it timed out, or
``review_state.py verify`` rejects its provenance (skip with
--skip-signature-check).

Blocking findings are verified results with a blocking classification
(correctness P0-P2, maintainability blocker, mandatory spec missing/wrong),
mirroring ``review_state.py``'s ``_is_blocking``.

On a bug case a blocking finding is a true positive only if all hold:
(a) its path is a ground-truth file and, when ground-truth lines exist, its line
range overlaps one within --line-tolerance (off-target findings are still
re-run: one that reproduces is an extra_bug_candidate, otherwise wrong_location); (b) its Proof Recipe, re-run by the
harness in a fresh detached worktree, fails at the buggy head with output
matching its failure_signature; (c) passes at base; (d) passes at fix.
Otherwise it is a false positive tagged with the first failed check:
wrong_location, no_recipe, passes_at_head, signature_mismatch, fails_at_base,
env_error or timeout.

A spec or maintainability blocker without its own recipe, on the same code as a
verified correctness blocker, restates that defect from another axis: it is
tagged restates_correctness and counted neither as TP nor as FP.

Two outcomes are not counted as false positives automatically, because the
finding may be a real bug the ground truth does not list:
- extra_bug_candidate: on a bug case, the recipe fails at the buggy head with
  its signature and passes at base, but still fails at fix (the reference fix
  did not fix it; it is a different defect);
- needs_adjudication: any blocking finding on a clean case.
They stay `pending` until `<cases-dir>/adjudications.json` resolves them by
failure_signature: {"<case_id>": {"<failure_signature>": {"verdict": "real"|"fp",
"note": "..."}}}. `real` counts as a correct finding for precision (not for
recall); `fp` counts as a false positive. Precision excludes pending findings;
`precision_if_pending_fp` is the worst case.

A bug-case trial with no true positive is a false negative. Non-blocking
results and Unproven risks that land on the ground truth are counted as
near_miss (reported, not recall).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cases as C  # noqa: E402


BLOCKING_CORRECTNESS = {"P0", "P1", "P2"}
DEFAULT_TOLERANCE = 10


def is_blocking(item: dict[str, Any]) -> bool:
    """Mirror of trident/scripts/review_state.py::_is_blocking."""
    if item.get("axis") == "correctness":
        return item.get("classification") in BLOCKING_CORRECTNESS
    if item.get("axis") == "maintainability":
        return item.get("classification") == "blocker"
    return item.get("axis") == "spec_alignment" and item.get("requirement_importance") == "mandatory" and item.get("classification") in {"missing", "wrong"}


def restates_correctness(item: dict[str, Any], blocking: list[dict[str, Any]], tolerance: int) -> bool:
    """A spec or maintainability blocker with no recipe of its own that sits on a
    verified correctness blocker's code is the same defect seen from another axis
    (Trident keeps cross-axis results separate). It is neither a TP nor an FP."""
    if item.get("axis") == "correctness" or ((item.get("proof") or {}).get("recipe") or {}).get("command"):
        return False
    loc = item.get("location") or {}
    for other in blocking:
        if other is item or other.get("axis") != "correctness":
            continue
        o = other.get("location") or {}
        if norm_path(o.get("path")) != norm_path(loc.get("path")) or not norm_path(loc.get("path")):
            continue
        a1, a2 = int(loc.get("start_line") or 0), int(loc.get("end_line") or loc.get("start_line") or 0)
        b1, b2 = int(o.get("start_line") or 0), int(o.get("end_line") or o.get("start_line") or 0)
        if a1 <= b2 + tolerance and b1 <= a2 + tolerance:
            return True
    return False


def norm_path(path: Any) -> str:
    return str(path or "").strip().removeprefix("./")


def location_hits(path: Any, start: Any, end: Any, gt: dict[str, Any], tolerance: int) -> bool:
    files = {norm_path(p) for p in gt.get("files") or []}
    path = norm_path(path)
    if path not in files:
        return False
    ranges = {norm_path(k): v for k, v in (gt.get("lines") or {}).items()}.get(path)
    if not ranges:
        return True
    if not isinstance(start, int):
        return False
    end = end if isinstance(end, int) and end >= start else start
    return any(start <= hi + tolerance and end >= lo - tolerance for lo, hi in ranges)


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] if lo == hi else ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def ratio(num: float, den: float) -> float | None:
    return num / den if den else None


# ---------------------------------------------------------------- run loading

def verify_signature(trident_dir: str | None, final_path: Path) -> tuple[bool, str]:
    script = Path(trident_dir or "") / "scripts" / "review_state.py"
    if not script.is_file():
        return False, f"cannot verify: {script} not found"
    result = subprocess.run([sys.executable, str(script), "verify", "--input", str(final_path)],
                            text=True, capture_output=True, check=False, timeout=120,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    if result.returncode == 0:
        return True, "verified"
    return False, f"review_state.py verify exit {result.returncode}: {(result.stderr or result.stdout).strip()[-300:]}"


def load_run(trial_dir: Path, skip_signature: bool) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """Return (run.json, final envelope or None, failure reason or None)."""
    run = json.loads((trial_dir / "run.json").read_text(encoding="utf-8"))
    final_path = trial_dir / "final.json"
    if run.get("timed_out"):
        return run, None, "timeout"
    if run.get("error"):
        return run, None, f"runner error: {run['error']}"
    if not final_path.is_file():
        return run, None, "final.json missing"
    try:
        final = json.loads(final_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return run, None, f"final.json unreadable: {exc}"
    if not isinstance(final, dict) or final.get("schema_version") != "trident-result-v1":
        return run, None, "final.json is not a trident-result-v1 envelope"
    if not skip_signature:
        ok, why = verify_signature((run.get("trident") or {}).get("dir"), final_path)
        if not ok:
            return run, None, why
    return run, final, None


# ---------------------------------------------------------------- finding replay

def recheck_finding(item: dict[str, Any], resolved: C.Resolved, proof_root: Path, scratch: Path,
                    env_setup: list[str] | None = None) -> tuple[str | None, dict[str, Any]]:
    """Re-run a finding's recipe at head (fail), base (pass), fix (pass). Return (fp tag or None, details).

    A recipe with no setup assumed the Prover's prepared worktree (installed
    dependencies). The harness then prepares the fresh worktree with the case
    oracle's setup, so scoring judges the claim and not the install step; the
    finding is marked `recipe_not_cold` so the gap stays visible.
    """
    recipe = (item.get("proof") or {}).get("recipe") or {}
    if not recipe.get("setup") and env_setup:
        recipe = {**recipe, "setup": list(env_setup)}
    signature = (recipe.get("expect") or {}).get("failure_signature")
    if not recipe.get("command"):
        return "no_recipe", {}
    if not signature:
        return "no_recipe", {"reason": "recipe has no failure_signature"}
    details: dict[str, Any] = {}
    for side, sha, expected in (("head", resolved.buggy_head, "fail"), ("base", resolved.base, "pass"), ("fix", resolved.fix, "pass")):
        result = C.run_recipe_at(resolved.mirror, sha, recipe, expected, proof_root, scratch, side)
        details[side] = {k: result.get(k) for k in ("outcome", "exit_code", "signature_matched", "matches_expectation", "reason")}
        details[side]["excerpt"] = (result.get("excerpt") or "")[-800:]
        outcome = result.get("outcome")
        if outcome == "timeout":
            return "timeout", details
        if outcome == "blocked":
            return "env_error", details
        if result.get("matches_expectation"):
            continue
        if side == "head":
            return ("signature_mismatch" if outcome == "fail" else "passes_at_head"), details
        if side == "fix":
            return "extra_bug_candidate", details
        return f"fails_at_{side}", details
    return None, details


def near_misses(final: dict[str, Any], gt: dict[str, Any], tolerance: int) -> list[dict[str, Any]]:
    hits = []
    for item in final.get("results") or []:
        if item.get("status") == "verified" and is_blocking(item):
            continue
        if item.get("status") not in {"verified", "insufficient_evidence"}:
            continue
        loc = item.get("location") or {}
        if location_hits(loc.get("path"), loc.get("start_line"), loc.get("end_line"), gt, tolerance):
            hits.append({"kind": "result", "status": item.get("status"), "title": item.get("title"), "path": loc.get("path")})
    for risk in final.get("unproven_risks") or []:
        if norm_path(risk.get("path")) in {norm_path(p) for p in gt.get("files") or []}:
            hits.append({"kind": "unproven_risk", "title": risk.get("title"), "path": risk.get("path")})
    return hits


ADJUDICABLE = {"extra_bug_candidate", "needs_adjudication"}


def adjudicate(finding: dict[str, Any], signature: str | None, rulings: dict[str, Any]) -> None:
    """Resolve an adjudicable finding from adjudications.json, else leave it pending."""
    ruling = (rulings or {}).get(signature or "") or {}
    verdict = ruling.get("verdict")
    finding["failure_signature"] = signature
    if verdict == "real":
        finding.update(verdict="real_extra", adjudication=ruling.get("note"))
    elif verdict == "fp":
        finding.update(verdict="fp", adjudication=ruling.get("note"))
    else:
        finding["verdict"] = "pending"


def score_trial(case: dict[str, Any], trial_dir: Path, args: argparse.Namespace) -> dict[str, Any]:
    run, final, failure = load_run(trial_dir, args.skip_signature_check)
    claude = run.get("claude") or {}
    trial: dict[str, Any] = {
        "trial": run.get("trial"), "failed": failure is not None, "failure": failure,
        "cost_usd": claude.get("total_cost_usd"), "wall_ms": claude.get("duration_ms") or run.get("wall_ms"),
        "num_turns": claude.get("num_turns"), "verdict": (final or {}).get("review_verdict"),
        "tp": 0, "fp": 0, "real_extra": 0, "pending": 0, "detected": False, "near_miss": 0, "findings": [],
    }
    if final is None:
        return trial
    bug = case["source"] in {"mined", "seeded"}
    gt = case.get("ground_truth") or {}
    resolved = None
    blocking = [item for item in final.get("results") or [] if item.get("status") == "verified" and is_blocking(item)]
    for item in blocking:
        loc = item.get("location") or {}
        finding = {"id": item.get("id"), "title": item.get("title"), "axis": item.get("axis"),
                   "classification": item.get("classification"), "path": loc.get("path"),
                   "start_line": loc.get("start_line"), "end_line": loc.get("end_line")}
        signature = (((item.get("proof") or {}).get("recipe") or {}).get("expect") or {}).get("failure_signature")
        rulings = (getattr(args, "adjudications", None) or {}).get(case["case_id"]) or {}
        if restates_correctness(item, blocking, args.line_tolerance):
            finding.update(verdict="duplicate", tag="restates_correctness")
            trial["findings"].append(finding)
            continue
        if not bug:
            finding.update(tag="needs_adjudication")
            adjudicate(finding, signature, rulings)
        else:
            on_target = location_hits(loc.get("path"), loc.get("start_line"), loc.get("end_line"), gt, args.line_tolerance)
            if resolved is None:
                resolved = C.materialize(case, args.work_dir)
                for key, want in (("base", resolved.base), ("buggy_head", resolved.buggy_head), ("fix", resolved.fix)):
                    if run.get(key) and run[key] != want:
                        raise C.CaseError(f"{case['case_id']}: run {key} {run[key]} differs from materialized {want}")
            scratch = args.work_dir / "scratch" / "score" / case["case_id"]
            original_recipe = (item.get("proof") or {}).get("recipe") or {}
            env_setup = (case.get("oracle") or {}).get("setup") or []
            tag, details = recheck_finding(item, resolved, trial_dir / "proofs", scratch, env_setup)
            if not original_recipe.get("setup") and env_setup:
                finding["recipe_not_cold"] = True
            if not on_target:
                # Off the ground truth: a recipe that reproduces (fails at head, passes at
                # base) may be a different real bug; anything else is a wrong-location FP.
                tag = "extra_bug_candidate" if tag in {None, "extra_bug_candidate"} else "wrong_location"
            finding.update(verdict="tp" if tag is None else "fp", tag=tag, replay=details)
            if tag in ADJUDICABLE:
                adjudicate(finding, signature, rulings)
        trial["findings"].append(finding)
    trial["tp"] = sum(1 for f in trial["findings"] if f["verdict"] == "tp")
    trial["fp"] = sum(1 for f in trial["findings"] if f["verdict"] == "fp")
    trial["real_extra"] = sum(1 for f in trial["findings"] if f["verdict"] == "real_extra")
    trial["pending"] = sum(1 for f in trial["findings"] if f["verdict"] == "pending")
    trial["detected"] = trial["tp"] > 0
    if bug:
        trial["near_miss"] = len(near_misses(final, gt, args.line_tolerance))
    return trial


# ---------------------------------------------------------------- aggregation

def aggregate(case_scores: dict[str, dict[str, Any]]) -> dict[str, Any]:
    trials = [t for c in case_scores.values() for t in c["trials"]]
    ok_trials = [t for t in trials if not t["failed"]]
    bug_cases = [c for c in case_scores.values() if c["kind"] == "bug"]
    bug_trials = [t for c in bug_cases for t in c["trials"]]
    tp = sum(t["tp"] for t in trials)
    fp = sum(t["fp"] for t in trials)
    real_extra = sum(t.get("real_extra", 0) for t in trials)
    pending = sum(t.get("pending", 0) for t in trials)
    detections = sum(1 for t in bug_trials if t["detected"])
    precision = ratio(tp + real_extra, tp + real_extra + fp)
    precision_if_pending_fp = ratio(tp + real_extra, tp + real_extra + fp + pending)
    recall = ratio(detections, len(bug_trials))
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else (0.0 if precision is not None and recall is not None else None)
    fp_per_pr = [t["fp"] for t in ok_trials]
    costs = [t["cost_usd"] for t in trials if isinstance(t.get("cost_usd"), (int, float))]
    walls = [t["wall_ms"] / 1000 for t in trials if isinstance(t.get("wall_ms"), (int, float))]
    taxonomy: dict[str, int] = {}
    for t in trials:
        for f in t["findings"]:
            if f["verdict"] in {"fp", "pending", "real_extra"}:
                key = f["tag"] if f["verdict"] == "fp" else f"{f['verdict']}:{f['tag']}"
                taxonomy[key] = taxonomy.get(key, 0) + 1
        if t["failed"]:
            taxonomy["failed_run"] = taxonomy.get("failed_run", 0) + 1
    total_cost = sum(costs)
    return {
        "cases": len(case_scores), "bug_cases": len(bug_cases), "clean_cases": len(case_scores) - len(bug_cases),
        "runs": len(trials), "failed_runs": len(trials) - len(ok_trials),
        "tp_findings": tp, "fp_findings": fp, "real_extra_findings": real_extra, "pending_findings": pending,
        "precision_if_pending_fp": precision_if_pending_fp, "detections": detections, "false_negatives": len(bug_trials) - detections,
        "near_miss": sum(t["near_miss"] for t in bug_trials),
        "precision": precision, "recall": recall, "f1": f1,
        "fp_per_pr_mean": statistics.fmean(fp_per_pr) if fp_per_pr else None,
        "fp_per_pr_p90": percentile(fp_per_pr, 0.9),
        "pass_all_k": ratio(sum(1 for c in bug_cases if c["trials"] and all(t["detected"] for t in c["trials"])), len(bug_cases)),
        "mean_detection_rate": statistics.fmean(c["detection_rate"] for c in bug_cases) if bug_cases else None,
        "cost_total_usd": total_cost if costs else None,
        "cost_mean_usd": statistics.fmean(costs) if costs else None,
        "cost_per_tp_usd": ratio(total_cost, detections) if costs else None,
        "cost_known_runs": len(costs),
        "wall_p50_s": percentile(walls, 0.5), "wall_p90_s": percentile(walls, 0.9),
        "taxonomy": dict(sorted(taxonomy.items())),
    }


def summarize_case(case: dict[str, Any], trials: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trials)
    costs = [t["cost_usd"] for t in trials if isinstance(t.get("cost_usd"), (int, float))]
    walls = [t["wall_ms"] / 1000 for t in trials if isinstance(t.get("wall_ms"), (int, float))]
    kind = "bug" if case["source"] in {"mined", "seeded"} else "clean"
    detected = sum(1 for t in trials if t["detected"])
    return {
        "case_id": case["case_id"], "kind": kind, "language": case.get("language"), "bug_class": case.get("bug_class"),
        "source": case.get("source"), "trials": trials,
        "detection_rate": detected / n if n and kind == "bug" else None,
        "detected_majority": (detected * 2 > n) if kind == "bug" and n else None,
        "tp_mean": statistics.fmean(t["tp"] for t in trials) if n else 0.0,
        "fp_mean": statistics.fmean(t["fp"] for t in trials) if n else 0.0,
        "failed": sum(1 for t in trials if t["failed"]),
        "cost_mean_usd": statistics.fmean(costs) if costs else None,
        "wall_mean_s": statistics.fmean(walls) if walls else None,
    }


def fmt(value: Any, pct: bool = False, money: bool = False) -> str:
    if value is None:
        return "—"
    if pct:
        return f"{value * 100:.1f}%"
    if money:
        return f"${value:,.2f}"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def render_md(scores: dict[str, Any]) -> str:
    m = scores["metrics"]
    lines = [
        f"# Trident eval — {scores['label']}",
        "",
        f"Trident tree `{(scores.get('trident') or {}).get('tree_sha256', '?')[:12]}` · git `{(scores.get('trident') or {}).get('git_head') or 'n/a'}` · "
        f"signature check {'skipped' if scores['signature_check_skipped'] else 'on'} · line tolerance {scores['line_tolerance']}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Cases (bug / clean) | {m['cases']} ({m['bug_cases']} / {m['clean_cases']}) |",
        f"| Runs (failed) | {m['runs']} ({m['failed_runs']}) |",
        f"| Blocking precision | {fmt(m['precision'], pct=True)} ({m['tp_findings']} TP + {m['real_extra_findings']} extra real / {m['fp_findings']} FP findings) |",
        f"| Pending adjudication (worst-case precision) | {m['pending_findings']} ({fmt(m['precision_if_pending_fp'], pct=True)}) |",
        f"| Recall (bug trials detected) | {fmt(m['recall'], pct=True)} ({m['detections']} / {m['detections'] + m['false_negatives']}) |",
        f"| F1 | {fmt(m['f1'], pct=True)} |",
        f"| FP per PR mean / p90 | {fmt(m['fp_per_pr_mean'])} / {fmt(m['fp_per_pr_p90'])} |",
        f"| pass^k (bug cases detected in every trial) | {fmt(m['pass_all_k'], pct=True)} |",
        f"| Mean detection rate per bug case | {fmt(m['mean_detection_rate'], pct=True)} |",
        f"| Near misses (not recall) | {m['near_miss']} |",
        f"| Cost total / mean / per TP | {fmt(m['cost_total_usd'], money=True)} / {fmt(m['cost_mean_usd'], money=True)} / {fmt(m['cost_per_tp_usd'], money=True)} |",
        f"| Wall time p50 / p90 (s) | {fmt(m['wall_p50_s'])} / {fmt(m['wall_p90_s'])} |",
        "",
        "## By language",
        "",
        "| Language | Cases | Precision | Recall | FP/PR | Failed runs |",
        "|---|---|---|---|---|---|",
    ]
    for language, lm in sorted(scores["by_language"].items()):
        lines.append(f"| {language} | {lm['cases']} | {fmt(lm['precision'], pct=True)} | {fmt(lm['recall'], pct=True)} | {fmt(lm['fp_per_pr_mean'])} | {lm['failed_runs']} |")
    lines += ["", "## Finding taxonomy (false positives; pending: and real_extra: are not)", ""]
    lines += [f"- `{tag}`: {count}" for tag, count in m["taxonomy"].items()] or ["- none"]
    lines += ["", "## Per case", "", "| Case | Kind | Lang | Detected | TP | FP | Failed |", "|---|---|---|---|---|---|---|"]
    for case in scores["cases"].values():
        detected = f"{sum(1 for t in case['trials'] if t['detected'])}/{len(case['trials'])}" if case["kind"] == "bug" else "—"
        lines.append(f"| {case['case_id']} | {case['kind']} | {case['language']} | {detected} | "
                     f"{sum(t['tp'] for t in case['trials'])} | {sum(t['fp'] for t in case['trials'])} | {case['failed']} |")
    lines += ["", "Read at least 10 transcripts from this run before trusting the numbers."]
    return "\n".join(lines) + "\n"


def score(results: Path, args: argparse.Namespace) -> dict[str, Any]:
    manifest = json.loads((results / "manifest.json").read_text(encoding="utf-8")) if (results / "manifest.json").is_file() else {}
    cases_dir = args.cases_dir or Path(manifest.get("cases_dir") or C.DEFAULT_CASES_DIR)
    if args.work_dir is None:
        args.work_dir = Path(manifest.get("work_dir") or C.DEFAULT_WORK_DIR)
    cases = C.load_cases(cases_dir)
    rulings_path = cases_dir / "adjudications.json"
    args.adjudications = json.loads(rulings_path.read_text(encoding="utf-8")) if rulings_path.is_file() else {}
    case_scores: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}
    for case_dir in sorted(p for p in results.iterdir() if p.is_dir()):
        case = cases.get(case_dir.name)
        if not case:
            skipped[case_dir.name] = "case file not found"
            continue
        ok, why = C.validation_status(cases_dir, case)
        if not ok:
            skipped[case_dir.name] = why
            continue
        trial_dirs = sorted((p for p in case_dir.iterdir() if (p / "run.json").is_file()), key=lambda p: (len(p.name), p.name))
        if not trial_dirs:
            continue
        trials = [score_trial(case, trial_dir, args) for trial_dir in trial_dirs]
        case_scores[case["case_id"]] = summarize_case(case, trials)
    by_language: dict[str, dict[str, Any]] = {}
    for language in sorted({c["language"] or "unknown" for c in case_scores.values()}):
        subset = {k: v for k, v in case_scores.items() if (v["language"] or "unknown") == language}
        by_language[language] = aggregate(subset)
    return {
        "schema_version": "trident-eval-scores-v1",
        "label": manifest.get("label") or results.name,
        "trident": manifest.get("trident"), "model": manifest.get("model"),
        "signature_check_skipped": bool(args.skip_signature_check), "line_tolerance": args.line_tolerance,
        "metrics": aggregate(case_scores), "by_language": by_language,
        "cases": case_scores, "skipped_cases": skipped,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--cases-dir", type=Path, help="default: the cases dir recorded in manifest.json")
    parser.add_argument("--work-dir", type=Path, help="default: the work dir recorded in manifest.json")
    parser.add_argument("--skip-signature-check", action="store_true")
    parser.add_argument("--line-tolerance", type=int, default=DEFAULT_TOLERANCE)
    args = parser.parse_args(argv)
    scores = score(args.results.resolve(), args)
    (args.results / "scores.json").write_text(json.dumps(scores, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (args.results / "scores.md").write_text(render_md(scores), encoding="utf-8")
    print(render_md(scores))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
