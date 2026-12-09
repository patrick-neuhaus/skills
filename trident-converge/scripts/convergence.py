#!/usr/bin/env python3
"""Deterministic ledger and stop decisions for Trident convergence campaigns."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any


SCHEMA = "trident-convergence-v1"
DELIVERY_STATUSES = {"fixed", "stale", "disproven", "blocked"}
CONTINUABLE = {"repeat_prior", "root_cause_not_fixed", "fix_regression"}
CLASSIFICATIONS = {
    "correctness": {"P0", "P1", "P2", "P3"},
    "maintainability": {"blocker", "major", "advisory"},
    "spec_alignment": {"missing", "partial", "wrong", "scope_creep"},
    "removal": {"safe", "defer", "insufficient", "not_removable"},
}


def _normalize(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def semantic_fingerprint(result: dict[str, Any]) -> str:
    location = result.get("location") or {}
    identity = {
        "axis": _normalize(result.get("axis")),
        "kind": _normalize(result.get("kind")),
        "path": _normalize(location.get("path")),
        "symbol": _normalize(location.get("symbol")),
        "trigger": _normalize(result.get("trigger")),
        "claim": _normalize(result.get("claim")),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:20]


def is_blocking(result: dict[str, Any]) -> bool:
    axis = result.get("axis")
    classification = result.get("classification")
    if axis == "correctness":
        return classification in {"P0", "P1", "P2"}
    if axis == "maintainability":
        return classification == "blocker"
    return (
        axis == "spec_alignment"
        and result.get("requirement_importance") == "mandatory"
        and classification in {"missing", "wrong"}
    )


def _verified(review: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in review.get("results", []) if item.get("status") == "verified"]


def _trident_scripts() -> Path:
    """Trident's scripts, installed next to this skill (or named by TRIDENT_SCRIPTS_DIR)."""
    override = os.environ.get("TRIDENT_SCRIPTS_DIR")
    candidate = Path(override) if override else Path(__file__).resolve().parents[2] / "trident" / "scripts"
    if not (candidate / "run_ledger.py").is_file():
        raise ValueError(f"cannot find Trident's run_ledger.py at {candidate}; install the trident skill next to trident-converge")
    return candidate


def verify_attestation(review: dict[str, Any]) -> None:
    """Accept only envelopes signed by `review_state.py finalize --run-dir`.

    A hand-written envelope, or one edited after finalize, would let a campaign
    run on a review whose gates, executions, and replays never happened.
    """
    scripts = str(_trident_scripts())
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from run_ledger import verify_envelope

    ok, reason = verify_envelope(review)
    if not ok:
        raise ValueError(f"review is not a verified Trident result: {reason}. Run the full Trident pipeline and pass its final.json")


def _validate_review(review: dict[str, Any]) -> tuple[str, str]:
    if review.get("schema_version") != "trident-result-v1":
        raise ValueError("review schema_version must be trident-result-v1")
    verify_attestation(review)
    snapshot = review.get("review_snapshot") or {}
    base_sha = snapshot.get("base_sha")
    head_sha = snapshot.get("head_sha")
    if not base_sha or not head_sha or snapshot.get("current") is not True:
        raise ValueError("review must have current base_sha and head_sha")
    if (review.get("review_completion") or {}).get("status") != "complete":
        raise ValueError("review_completion.status must be complete")
    results = review.get("results")
    if not isinstance(results, list):
        raise ValueError("review.results must be an array")
    for item in _verified(review):
        if not item.get("id"):
            raise ValueError("every verified result must have a final Trident id")
        axis = item.get("axis")
        if axis not in CLASSIFICATIONS:
            raise ValueError(f"verified result {item.get('id')} has an invalid axis")
        if item.get("classification") not in CLASSIFICATIONS[axis]:
            raise ValueError(f"verified result {item.get('id')} has an invalid classification")
        if not item.get("kind"):
            raise ValueError(f"verified result {item.get('id')} lacks kind")
        location = item.get("location")
        if not isinstance(location, dict) or not location.get("path"):
            raise ValueError(f"verified result {item.get('id')} lacks location.path")
        if not item.get("trigger") or not item.get("claim"):
            raise ValueError(f"verified result {item.get('id')} lacks trigger or claim")
    return str(base_sha), str(head_sha)


def _ledger_entry(result: dict[str, Any], head: str, classification: str) -> dict[str, Any]:
    location = result.get("location") or {}
    blocking = is_blocking(result)
    fingerprint = semantic_fingerprint(result)
    return {
        "fingerprint": fingerprint,
        "campaign_key": f"TC-{fingerprint}",
        "trident_ids": [result.get("id")],
        "axis": result.get("axis"),
        "kind": result.get("kind"),
        "classification": result.get("classification"),
        "requirement_importance": result.get("requirement_importance"),
        "path": location.get("path"),
        "symbol": location.get("symbol"),
        "trigger": result.get("trigger"),
        "claim": result.get("claim"),
        "blocking": blocking,
        "status": "open" if blocking else "observed_nonblocking",
        "cycle_classification": classification,
        "first_seen_head": head,
        "last_seen_head": head,
        "evidence": result.get("evidence") or [],
    }


def initialize_campaign(review: dict[str, Any], max_fix_cycles: int = 2) -> dict[str, Any]:
    if max_fix_cycles not in {1, 2}:
        raise ValueError("max_fix_cycles must be 1 or 2")
    base_sha, head_sha = _validate_review(review)
    ledger = [_ledger_entry(item, head_sha, "baseline") for item in _verified(review)]
    has_blocker = any(item["blocking"] for item in ledger)
    decision = "needs_fix" if has_blocker else "converged"
    return {
        "schema_version": SCHEMA,
        "base_sha": base_sha,
        "current_head": head_sha,
        "fix_cycles": 0,
        "max_fix_cycles": max_fix_cycles,
        "decision": decision,
        "decision_reason": "baseline has verified blockers" if has_blocker else "baseline has no verified blockers",
        "ledger": ledger,
        "history": [{"stage": "baseline", "head": head_sha, "decision": decision}],
        "blockers": [],
    }


def _provenance_for(provenance: dict[str, Any], result: dict[str, Any], fingerprint: str) -> dict[str, Any]:
    findings = provenance.get("findings") or {}
    value = findings.get(fingerprint, findings.get(str(result.get("id")), {}))
    return value if isinstance(value, dict) else {}


def _delivery_map(delivery: dict[str, Any]) -> dict[str, dict[str, Any]]:
    findings = delivery.get("findings") or {}
    if not isinstance(findings, dict):
        raise ValueError("delivery.findings must be an object")
    return findings


def advance_campaign(
    campaign: dict[str, Any],
    review: dict[str, Any],
    delivery: dict[str, Any],
    fix_delta: dict[str, Any],
    provenance: dict[str, Any],
) -> dict[str, Any]:
    state = deepcopy(campaign)
    if state.get("schema_version") != SCHEMA:
        raise ValueError(f"campaign schema must be {SCHEMA}")
    if state.get("decision") != "needs_fix":
        raise ValueError("only a needs_fix campaign may advance")

    base_sha, new_head = _validate_review(review)
    if base_sha != state.get("base_sha"):
        raise ValueError("closure review base_sha differs from campaign base_sha")
    if fix_delta.get("from_head") != state.get("current_head"):
        raise ValueError("fix_delta.from_head differs from campaign current_head")
    if fix_delta.get("to_head") != new_head:
        raise ValueError("fix_delta.to_head differs from closure review head_sha")

    delivery_map = _delivery_map(delivery)
    blockers: list[str] = []
    open_entries = [item for item in state.get("ledger", []) if item.get("blocking") and item.get("status") == "open"]
    for entry in open_entries:
        prior_ids = [str(value) for value in entry.get("trident_ids", []) if value]
        outcome = delivery_map.get(entry["campaign_key"])
        if not outcome:
            blockers.append(f"missing delivery for {entry['campaign_key']}")
            continue
        status = outcome.get("status")
        if status not in DELIVERY_STATUSES:
            blockers.append(f"invalid delivery status for {prior_ids[-1]}")
            continue
        if status == "fixed" and not outcome.get("evidence"):
            blockers.append(f"fixed delivery lacks behavioral evidence for {prior_ids[-1]}")
            continue
        entry["status"] = status
        entry["delivery_evidence"] = outcome.get("evidence") or []
        if status == "blocked":
            blockers.append(f"remediation blocked for {prior_ids[-1]}")

    changed_paths = {str(path) for path in fix_delta.get("changed_paths", [])}
    by_fingerprint = {item["fingerprint"]: item for item in state.get("ledger", [])}
    closure_classes: list[str] = []
    blocking_classes: list[str] = []

    for result in _verified(review):
        computed_fingerprint = semantic_fingerprint(result)
        provenance_item = _provenance_for(provenance, result, computed_fingerprint)
        alias = provenance_item.get("same_as_fingerprint")
        if alias is not None:
            if alias not in by_fingerprint:
                blockers.append(f"semantic alias for {result.get('id')} does not exist in the ledger")
                fingerprint = computed_fingerprint
            elif not provenance_item.get("evidence"):
                blockers.append(f"semantic alias for {result.get('id')} lacks equivalence evidence")
                fingerprint = computed_fingerprint
            else:
                fingerprint = str(alias)
        else:
            fingerprint = computed_fingerprint
        existing = by_fingerprint.get(fingerprint)
        if existing:
            cycle_class = "root_cause_not_fixed" if existing.get("status") == "fixed" else "repeat_prior"
            blocking = is_blocking(result)
            existing.update({
                "classification": result.get("classification"),
                "requirement_importance": result.get("requirement_importance"),
                "blocking": blocking,
                "status": "open" if blocking else "observed_nonblocking",
            })
            existing["cycle_classification"] = cycle_class
            existing["last_seen_head"] = new_head
            if result.get("id") not in existing["trident_ids"]:
                existing["trident_ids"].append(result.get("id"))
            entry = existing
        else:
            present_before = provenance_item.get("present_before_fix")
            path = (result.get("location") or {}).get("path")
            if present_before is True:
                cycle_class = "preexisting_uncovered"
            elif present_before is False and path in changed_paths:
                cycle_class = "fix_regression"
            else:
                cycle_class = "insufficient_provenance"
            entry = _ledger_entry(result, new_head, cycle_class)
            entry["provenance_evidence"] = provenance_item.get("evidence") or []
            state["ledger"].append(entry)
            by_fingerprint[fingerprint] = entry
        closure_classes.append(cycle_class)
        if entry["blocking"]:
            blocking_classes.append(cycle_class)

    cycles = int(state.get("fix_cycles", 0)) + 1
    max_cycles = int(state.get("max_fix_cycles", 2))
    if blockers:
        decision = "blocked"
        reason = "; ".join(blockers)
    elif "insufficient_provenance" in blocking_classes:
        decision = "blocked"
        reason = "a new blocking finding lacks differential provenance"
    elif "preexisting_uncovered" in blocking_classes:
        decision = "discovery_incomplete"
        reason = "a blocking finding predates the fix and escaped the baseline review"
    elif any(value in CONTINUABLE for value in blocking_classes):
        if cycles >= max_cycles:
            decision = "non_convergent"
            reason = "verified blockers remain at the correction-cycle ceiling"
        else:
            decision = "needs_fix"
            reason = "closure found an admitted blocking regression or unresolved root cause"
    else:
        decision = "converged"
        reason = "closure has no verified blocking findings"

    state.update({
        "current_head": new_head,
        "fix_cycles": cycles,
        "decision": decision,
        "decision_reason": reason,
        "blockers": blockers,
    })
    state.setdefault("history", []).append({
        "stage": "closure",
        "head": new_head,
        "fix_cycle": cycles,
        "classifications": closure_classes,
        "decision": decision,
    })
    return state


def _read(path: str) -> dict[str, Any]:
    with Path(path).open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def _write(path: str, value: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    init_parser = subparsers.add_parser("init", help="initialize a convergence campaign")
    init_parser.add_argument("--review", required=True)
    init_parser.add_argument("--output", required=True)
    init_parser.add_argument("--max-fix-cycles", type=int, default=2)

    advance_parser = subparsers.add_parser("advance", help="classify a closure review and decide continuation")
    advance_parser.add_argument("--campaign", required=True)
    advance_parser.add_argument("--review", required=True)
    advance_parser.add_argument("--delivery", required=True)
    advance_parser.add_argument("--fix-delta", required=True)
    advance_parser.add_argument("--provenance", required=True)
    advance_parser.add_argument("--output", required=True)

    args = parser.parse_args()
    if args.command == "init":
        result = initialize_campaign(_read(args.review), args.max_fix_cycles)
    else:
        result = advance_campaign(
            _read(args.campaign),
            _read(args.review),
            _read(args.delivery),
            _read(args.fix_delta),
            _read(args.provenance),
        )
    _write(args.output, result)
    print(json.dumps({"decision": result["decision"], "output": args.output}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
