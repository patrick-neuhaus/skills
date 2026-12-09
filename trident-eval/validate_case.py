#!/usr/bin/env python3
"""Run each case's oracle at base, buggy head and fix, and mark the case valid or invalid.

Bug cases (mined, seeded) are valid only when the oracle passes at base, fails
at the buggy head with output matching ``failure_signature``, and passes at
fix. Clean cases are valid when their SHAs resolve and, if an oracle is given,
it passes at base and head.

The result is written to ``<cases_dir>/validation/<case_id>.json`` together with
the case file's sha256, so editing a case invalidates it until it is rerun.
run_eval.py and score.py only use cases marked valid.

Each point runs in a fresh detached worktree of the case's mirror clone through
Trident's own ``replay_proofs.run_side`` (imported, not copied).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cases as C  # noqa: E402


EXCERPT = 1500


def _point(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "sha": result.get("sha"),
        "expected": result.get("expected"),
        "outcome": result.get("outcome"),
        "exit_code": result.get("exit_code"),
        "signature_matched": result.get("signature_matched"),
        "matches_expectation": result.get("matches_expectation"),
        "reason": result.get("reason"),
        "excerpt": (result.get("excerpt") or "")[-EXCERPT:],
    }


def check_case(case: dict[str, Any], work_dir: Path) -> dict[str, Any]:
    record: dict[str, Any] = {
        "case_id": case.get("case_id"), "case_hash": case.get("_hash"), "source": case.get("source"),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "points": {},
    }
    errors = C.validate_case_data(case)
    if errors:
        record.update(valid=False, reason="; ".join(errors))
        return record
    try:
        resolved = C.materialize(case, work_dir)
    except C.CaseError as exc:
        record.update(valid=False, reason=str(exc))
        return record
    record["resolved"] = resolved.as_dict()
    oracle = case.get("oracle")
    if not oracle:
        record.update(valid=True, reason="clean case without oracle; SHAs resolve")
        return record
    plan = [("base", resolved.base, "pass")]
    if case["source"] == "clean":
        plan.append(("head", resolved.buggy_head, "pass"))
    else:
        plan += [("head", resolved.buggy_head, "fail"), ("fix", resolved.fix, "pass")]
    scratch = work_dir / "scratch" / "validate" / case["case_id"]
    proof_root = C.case_folder(case)
    proof_root.mkdir(parents=True, exist_ok=True)
    for side, sha, expected in plan:
        result = C.run_recipe_at(resolved.mirror, sha, oracle, expected, proof_root, scratch, side)
        record["points"][side] = _point(result)
        if not result.get("matches_expectation"):
            if result.get("outcome") in {"blocked", "timeout"}:
                why = f"oracle {result['outcome']} at {side}: {result.get('reason') or 'timed out'}"
            elif expected == "fail" and result.get("outcome") == "fail":
                why = f"oracle fails at {side} but its output does not match failure_signature"
            else:
                why = f"oracle expected {expected} at {side} but got {result.get('outcome')}"
            record.update(valid=False, reason=why)
            return record
    record.update(valid=True, reason="three-point oracle holds" if case["source"] != "clean" else "oracle passes at base and head")
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases-dir", type=Path, default=C.DEFAULT_CASES_DIR)
    parser.add_argument("--work-dir", type=Path, default=C.DEFAULT_WORK_DIR)
    parser.add_argument("--all", action="store_true", help="validate every case in the cases dir")
    parser.add_argument("case_ids", nargs="*")
    args = parser.parse_args()
    cases = C.load_cases(args.cases_dir)
    ids = sorted(cases) if args.all or not args.case_ids else args.case_ids
    summary = {}
    for case_id in ids:
        case = cases.get(case_id)
        record = check_case(case, args.work_dir) if case else {"case_id": case_id, "valid": False, "reason": "case file not found"}
        if case:
            out = C.validation_path(args.cases_dir, case_id)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        summary[case_id] = {"valid": record["valid"], "reason": record["reason"]}
        print(f"{'VALID  ' if record['valid'] else 'INVALID'} {case_id}: {record['reason']}", file=sys.stderr)
    json.dump(summary, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if all(item["valid"] for item in summary.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
