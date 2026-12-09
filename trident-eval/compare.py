#!/usr/bin/env python3
"""Compare two scored runs (A = baseline, B = candidate), paired by case.

Each case contributes its per-trial means. A paired bootstrap (10,000 resamples
over cases, fixed seed) gives 95% CIs for B - A in blocking precision, recall,
false positives per PR, $ per true positive and wall time. An exact McNemar test
compares per-case detection (majority of trials) on bug cases.

The decision rule is printed before the numbers and is fixed by flags, so it
is pre-registered. Default: B wins if the recall CI lower bound > -0.05 AND
the precision CI lower bound > -0.05 AND ($/TP falls OR the recall CI lower
bound > 0).
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from pathlib import Path
from typing import Any, Callable


SMALL_SUITE = 30


def load_scores(path: Path) -> dict[str, Any]:
    if path.is_dir():
        path = path / "scores.json"
    return json.loads(path.read_text(encoding="utf-8"))


def pair_cases(a: dict[str, Any], b: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    shared = sorted(set(a["cases"]) & set(b["cases"]))
    return [(a["cases"][cid], b["cases"][cid]) for cid in shared if a["cases"][cid]["kind"] == b["cases"][cid]["kind"]]


def _safe_div(num: float, den: float) -> float | None:
    return num / den if den else None


# Metric functions take a list of per-case summaries and return a value or None.
def precision(cases: list[dict[str, Any]]) -> float | None:
    return _safe_div(sum(c["tp_mean"] for c in cases), sum(c["tp_mean"] + c["fp_mean"] for c in cases))


def recall(cases: list[dict[str, Any]]) -> float | None:
    bug = [c["detection_rate"] for c in cases if c["kind"] == "bug" and c["detection_rate"] is not None]
    return statistics.fmean(bug) if bug else None


def fp_per_pr(cases: list[dict[str, Any]]) -> float | None:
    return statistics.fmean(c["fp_mean"] for c in cases) if cases else None


def cost_per_tp(cases: list[dict[str, Any]]) -> float | None:
    costs = [c for c in cases if c.get("cost_mean_usd") is not None]
    if not costs:
        return None
    detections = sum(c["detection_rate"] or 0 for c in costs if c["kind"] == "bug")
    return _safe_div(sum(c["cost_mean_usd"] for c in costs), detections)


def wall_time(cases: list[dict[str, Any]]) -> float | None:
    walls = [c["wall_mean_s"] for c in cases if c.get("wall_mean_s") is not None]
    return statistics.fmean(walls) if walls else None


METRICS: dict[str, Callable[[list[dict[str, Any]]], float | None]] = {
    "precision": precision, "recall": recall, "fp_per_pr": fp_per_pr, "cost_per_tp_usd": cost_per_tp, "wall_mean_s": wall_time,
}


def bootstrap(pairs: list[tuple[dict[str, Any], dict[str, Any]]], resamples: int, seed: int) -> dict[str, dict[str, Any]]:
    rng = random.Random(seed)
    n = len(pairs)
    diffs: dict[str, list[float]] = {name: [] for name in METRICS}
    for _ in range(resamples):
        sample = [pairs[rng.randrange(n)] for _ in range(n)] if n else []
        a_cases = [p[0] for p in sample]
        b_cases = [p[1] for p in sample]
        for name, fn in METRICS.items():
            va, vb = fn(a_cases), fn(b_cases)
            if va is not None and vb is not None:
                diffs[name].append(vb - va)
    out = {}
    a_all, b_all = [p[0] for p in pairs], [p[1] for p in pairs]
    for name, fn in METRICS.items():
        va, vb = fn(a_all), fn(b_all)
        values = sorted(diffs[name])
        lo = values[int(0.025 * (len(values) - 1))] if values else None
        hi = values[int(math.ceil(0.975 * (len(values) - 1)))] if values else None
        out[name] = {"a": va, "b": vb, "diff": (vb - va) if va is not None and vb is not None else None,
                     "ci95": [lo, hi], "valid_resamples": len(values)}
    return out


def mcnemar_exact(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    bug = [(a, b) for a, b in pairs if a["kind"] == "bug"]
    only_a = sum(1 for a, b in bug if a["detected_majority"] and not b["detected_majority"])
    only_b = sum(1 for a, b in bug if b["detected_majority"] and not a["detected_majority"])
    n = only_a + only_b
    if n == 0:
        p = 1.0
    else:
        k = min(only_a, only_b)
        p = min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)
    return {"bug_cases": len(bug), "only_a_detects": only_a, "only_b_detects": only_b, "p_value": p}


def decide(stats: dict[str, dict[str, Any]], args: argparse.Namespace) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    recall_lo = stats["recall"]["ci95"][0]
    precision_lo = stats["precision"]["ci95"][0]
    ok = True
    if recall_lo is None or recall_lo <= -args.recall_margin:
        ok = False
        reasons.append(f"recall CI lower bound {fmt(recall_lo)} is not > -{args.recall_margin}")
    if precision_lo is None or precision_lo <= -args.precision_margin:
        ok = False
        reasons.append(f"precision CI lower bound {fmt(precision_lo)} is not > -{args.precision_margin}")
    if args.require_gain:
        cost = stats["cost_per_tp_usd"]
        cost_falls = cost["a"] is not None and cost["b"] is not None and cost["b"] < cost["a"]
        recall_gain = recall_lo is not None and recall_lo > 0
        if not (cost_falls or recall_gain):
            ok = False
            reasons.append("neither $/TP falls nor recall CI lower bound > 0")
    if ok:
        reasons.append("all pre-registered conditions hold")
    return ok, reasons


def fmt(value: Any) -> str:
    return "n/a" if value is None else f"{value:+.3f}" if isinstance(value, float) else str(value)


def rule_text(args: argparse.Namespace) -> str:
    text = f"B wins if recall CI lower bound > -{args.recall_margin} AND precision CI lower bound > -{args.precision_margin}"
    if args.require_gain:
        text += " AND ($/TP falls OR recall CI lower bound > 0)"
    return text


def compare(a: dict[str, Any], b: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    pairs = pair_cases(a, b)
    stats = bootstrap(pairs, args.resamples, args.seed)
    wins, reasons = decide(stats, args)
    warnings = []
    if len(pairs) < SMALL_SUITE:
        warnings.append(f"only {len(pairs)} paired cases (< {SMALL_SUITE}): this comparison cannot detect differences under ~20 points")
    unpaired = sorted(set(a["cases"]) ^ set(b["cases"]))
    if unpaired:
        warnings.append(f"{len(unpaired)} cases appear in only one run and were left out: {', '.join(unpaired[:10])}")
    if a.get("signature_check_skipped") != b.get("signature_check_skipped"):
        warnings.append("A and B were scored with different signature-check settings")
    return {
        "a": a.get("label"), "b": b.get("label"), "paired_cases": len(pairs), "rule": rule_text(args),
        "resamples": args.resamples, "seed": args.seed, "metrics": stats, "mcnemar": mcnemar_exact(pairs),
        "decision": "B wins" if wins else "no change (keep A)", "reasons": reasons, "warnings": warnings,
    }


def render(result: dict[str, Any]) -> str:
    lines = [f"Pre-registered rule: {result['rule']}", "",
             f"A = {result['a']}   B = {result['b']}   paired cases = {result['paired_cases']}   bootstrap = {result['resamples']} (seed {result['seed']})", "",
             f"{'metric':18} {'A':>10} {'B':>10} {'B-A':>10}   95% CI"]
    for name, s in result["metrics"].items():
        lo, hi = s["ci95"]
        a = "n/a" if s["a"] is None else f"{s['a']:.3f}"
        b = "n/a" if s["b"] is None else f"{s['b']:.3f}"
        lines.append(f"{name:18} {a:>10} {b:>10} {fmt(s['diff']):>10}   [{fmt(lo)}, {fmt(hi)}]")
    m = result["mcnemar"]
    lines += ["", f"McNemar (bug cases, majority detection): only A {m['only_a_detects']}, only B {m['only_b_detects']}, exact p = {m['p_value']:.4f}",
              "", f"Decision: {result['decision']}"]
    lines += [f"  - {r}" for r in result["reasons"]]
    lines += [f"WARNING: {w}" for w in result["warnings"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--a", type=Path, required=True, help="baseline scores.json or results dir")
    parser.add_argument("--b", type=Path, required=True, help="candidate scores.json or results dir")
    parser.add_argument("--resamples", type=int, default=10_000)
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--recall-margin", type=float, default=0.05)
    parser.add_argument("--precision-margin", type=float, default=0.05)
    parser.add_argument("--no-gain-clause", dest="require_gain", action="store_false",
                        help="drop the '($/TP falls OR recall CI lower bound > 0)' condition")
    parser.add_argument("--json", type=Path, help="also write the comparison as JSON")
    args = parser.parse_args(argv)
    result = compare(load_scores(args.a), load_scores(args.b), args)
    sys.stdout.write(render(result))
    if args.json:
        args.json.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
