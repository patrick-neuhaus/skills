#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "trident" / "scripts"))
from convergence import advance_campaign, initialize_campaign, semantic_fingerprint  # noqa: E402
from run_ledger import sign_envelope  # noqa: E402

_KEY_DIR = tempfile.TemporaryDirectory()


def setUpModule() -> None:
    os.environ["TRIDENT_CACHE_DIR"] = _KEY_DIR.name


def tearDownModule() -> None:
    os.environ.pop("TRIDENT_CACHE_DIR", None)
    _KEY_DIR.cleanup()


def result(
    finding_id: str,
    *,
    classification: str = "P2",
    path: str = "src/a.py",
    line: int = 10,
    title: str = "Wrong fallback",
    trigger: str = "dependency returns empty",
    claim: str = "fallback must preserve value",
) -> dict:
    return {
        "id": finding_id,
        "axis": "correctness",
        "kind": "correctness_bug",
        "classification": classification,
        "status": "verified",
        "title": title,
        "trigger": trigger,
        "claim": claim,
        "location": {"path": path, "symbol": "resolve", "start_line": line},
        "evidence": [{"path": path, "line": line, "fact": "observable failure"}],
    }


def review(head: str, results: list[dict], *, signed: bool = True) -> dict:
    envelope = {
        "schema_version": "trident-result-v1",
        "review_snapshot": {"base_sha": "a" * 40, "head_sha": head, "current": True},
        "review_completion": {"status": "complete"},
        "results": results,
    }
    return sign_envelope(envelope, {"valid": True}) if signed else envelope


def delivery(campaign: dict, index: int = 0) -> dict:
    entry = campaign["ledger"][index]
    return {"findings": {entry["campaign_key"]: {"status": "fixed", "trident_id": entry["trident_ids"][-1], "evidence": ["focused reproduction passed"]}}}


def delta(old: str, new: str, paths: list[str] | None = None) -> dict:
    return {"from_head": old, "to_head": new, "changed_paths": paths or ["src/a.py"]}


class ConvergenceTests(unittest.TestCase):
    def test_fingerprint_ignores_ordinal_line_and_title(self) -> None:
        first = result("COR-1", line=10, title="First wording")
        second = result("COR-9", line=44, title="Reworded")
        self.assertEqual(semantic_fingerprint(first), semantic_fingerprint(second))

    def test_clean_or_nonblocking_baseline_converges(self) -> None:
        state = initialize_campaign(review("b" * 40, [result("COR-1", classification="P3")]))
        self.assertEqual(state["decision"], "converged")

    def test_campaign_ceiling_cannot_exceed_two_cycles(self) -> None:
        with self.assertRaisesRegex(ValueError, "must be 1 or 2"):
            initialize_campaign(review("b" * 40, [result("COR-1")]), max_fix_cycles=3)

    def test_fixed_finding_seen_again_is_root_cause_not_fixed(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        state = advance_campaign(campaign, review(new, [result("COR-7", line=30)]), delivery(campaign), delta(old, new), {"findings": {}})
        self.assertEqual(state["decision"], "needs_fix")
        self.assertEqual(state["ledger"][0]["cycle_classification"], "root_cause_not_fixed")

    def test_proven_semantic_alias_survives_rewording(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        fingerprint = campaign["ledger"][0]["fingerprint"]
        rewritten = result("COR-7", trigger="empty dependency response", claim="retain the existing value")
        state = advance_campaign(
            campaign,
            review(new, [rewritten]),
            delivery(campaign),
            delta(old, new),
            {"findings": {"COR-7": {"same_as_fingerprint": fingerprint, "evidence": ["same differential reproduction"]}}},
        )
        self.assertEqual(state["decision"], "needs_fix")
        self.assertEqual(len(state["ledger"]), 1)
        self.assertEqual(state["ledger"][0]["cycle_classification"], "root_cause_not_fixed")

    def test_nonblocking_baseline_entry_can_become_blocking(self) -> None:
        old, new = "b" * 40, "c" * 40
        blocker = result("COR-1")
        observation = result(
            "COR-2",
            classification="P3",
            path="src/b.py",
            trigger="cache miss",
            claim="preserve cached value",
        )
        campaign = initialize_campaign(review(old, [blocker, observation]))
        closure = result(
            "COR-9",
            classification="P2",
            path="src/b.py",
            trigger="cache miss",
            claim="preserve cached value",
        )
        state = advance_campaign(campaign, review(new, [closure]), delivery(campaign), delta(old, new), {"findings": {}})
        self.assertEqual(state["decision"], "needs_fix")
        self.assertTrue(state["ledger"][1]["blocking"])

    def test_changed_and_proven_absent_finding_is_fix_regression(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        new_finding = result("COR-2", trigger="timeout", claim="retry once")
        state = advance_campaign(
            campaign,
            review(new, [new_finding]),
            delivery(campaign),
            delta(old, new),
            {"findings": {"COR-2": {"present_before_fix": False, "evidence": ["differential repro"]}}},
        )
        self.assertEqual(state["decision"], "needs_fix")
        self.assertEqual(state["ledger"][-1]["cycle_classification"], "fix_regression")

    def test_preexisting_uncovered_blocker_stops_campaign(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        new_finding = result("COR-2", path="src/legacy.py", trigger="legacy input", claim="reject invalid input")
        state = advance_campaign(
            campaign,
            review(new, [new_finding]),
            delivery(campaign),
            delta(old, new),
            {"findings": {"COR-2": {"present_before_fix": True, "evidence": ["fails at from_head"]}}},
        )
        self.assertEqual(state["decision"], "discovery_incomplete")

    def test_unknown_new_blocker_stops_as_blocked(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        new_finding = result("COR-2", trigger="unknown origin", claim="preserve contract")
        state = advance_campaign(campaign, review(new, [new_finding]), delivery(campaign), delta(old, new), {"findings": {}})
        self.assertEqual(state["decision"], "blocked")

    def test_second_cycle_with_blocker_is_non_convergent(self) -> None:
        first, second, third = "b" * 40, "c" * 40, "d" * 40
        campaign = initialize_campaign(review(first, [result("COR-1")]))
        first_delivery = delivery(campaign)
        campaign = advance_campaign(campaign, review(second, [result("COR-2", line=20)]), first_delivery, delta(first, second), {"findings": {}})
        state = advance_campaign(campaign, review(third, [result("COR-3", line=30)]), delivery(campaign), delta(second, third), {"findings": {}})
        self.assertEqual(state["decision"], "non_convergent")
        self.assertEqual(state["fix_cycles"], 2)

    def test_missing_delivery_blocks_advance(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        state = advance_campaign(campaign, review(new, []), {"findings": {}}, delta(old, new), {"findings": {}})
        self.assertEqual(state["decision"], "blocked")
        self.assertIn("missing delivery", state["decision_reason"])

    def test_stale_trident_id_cannot_satisfy_current_campaign_delivery(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        stale = {"findings": {"COR-1": {"status": "fixed", "evidence": ["old evidence"]}}}
        state = advance_campaign(campaign, review(new, []), stale, delta(old, new), {"findings": {}})
        self.assertEqual(state["decision"], "blocked")
        self.assertIn(campaign["ledger"][0]["campaign_key"], state["decision_reason"])

    def test_rejects_noncanonical_or_malformed_review(self) -> None:
        malformed = review("b" * 40, [result("COR-1")])
        del malformed["schema_version"]
        with self.assertRaisesRegex(ValueError, "schema_version"):
            initialize_campaign(malformed)

        no_trigger = result("COR-1")
        del no_trigger["trigger"]
        with self.assertRaisesRegex(ValueError, "trigger or claim"):
            initialize_campaign(review("b" * 40, [no_trigger]))

    def test_rejects_review_not_signed_by_finalize(self) -> None:
        with self.assertRaisesRegex(ValueError, "not a verified Trident result: no Trident attestation"):
            initialize_campaign(review("b" * 40, [result("COR-1")], signed=False))

    def test_rejects_review_edited_after_finalize(self) -> None:
        tampered = review("b" * 40, [result("COR-1")])
        tampered["results"][0]["classification"] = "P3"
        with self.assertRaisesRegex(ValueError, "signature does not match"):
            initialize_campaign(tampered)

    def test_rejects_unsigned_closure_review(self) -> None:
        old, new = "b" * 40, "c" * 40
        campaign = initialize_campaign(review(old, [result("COR-1")]))
        with self.assertRaisesRegex(ValueError, "not a verified Trident result"):
            advance_campaign(campaign, review(new, [], signed=False), delivery(campaign), delta(old, new), {"findings": {}})


if __name__ == "__main__":
    unittest.main()
