#!/usr/bin/env python3
"""The Run Ledger turns "I ran it" into something the gates and finalize can check."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from run_ledger import (  # noqa: E402
    exec_entries,
    proof_exec_problems,
    record_gate,
    record_replay,
    recipe_hash,
    replay_records,
    run_exec,
    sign_envelope,
    verify_envelope,
    verify_gate_chain,
)
from stage_gate import gate_prove, gate_replay  # noqa: E402


RECIPE = {"command": "pytest tests/test_x.py", "expect": {"head": "fail", "base": "pass", "failure_signature": "stale"}}


def envelope(run: Path) -> dict:
    """A complete, clean review whose mandatory proofs cite real ledger runs."""
    e2e = run_exec(run, "echo flow ok", run, "affected-flow-e2e")
    tests = run_exec(run, "echo 3 passed", run, "existing-tests-at-head")
    e2e_replay = run_exec(run, "echo flow ok", run, "replay:affected-flow-e2e")
    tests_replay = run_exec(run, "echo 3 passed", run, "replay:existing-tests-at-head")
    return {
        "schema_version": "trident-result-v1",
        "review_snapshot": {"base_sha": "a" * 40, "head_sha": "b" * 40, "current": True, "refresh_count": 0},
        "coverage_manifest": {"status": "complete", "entries": [{"path": "src/a.py", "treatment": "semantic review"}]},
        "gates_resolved": True,
        "cleanup_verified": True,
        "check_dispositions": [],
        "verification": {"independent": True},
        "behavior_proofs": [
            {"proof_id": "affected-flow-e2e", "disposition": "executed", "outcome": "held", "evidence": "echo flow ok -> flow ok",
             "exec_ids": [e2e["exec_id"]], "replay_exec_ids": [e2e_replay["exec_id"]]},
            {"proof_id": "existing-tests-at-head", "disposition": "executed", "outcome": "held", "evidence": "3 passed",
             "exec_ids": [tests["exec_id"]], "replay_exec_ids": [tests_replay["exec_id"]]},
        ],
        "results": [],
    }


class LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name) / "run"
        self.run_dir.mkdir()
        self._old_cache = os.environ.get("TRIDENT_CACHE_DIR")
        os.environ["TRIDENT_CACHE_DIR"] = str(Path(self._tmp.name) / "cache")

    def tearDown(self) -> None:
        if self._old_cache is None:
            os.environ.pop("TRIDENT_CACHE_DIR", None)
        else:
            os.environ["TRIDENT_CACHE_DIR"] = self._old_cache
        self._tmp.cleanup()


class ExecTests(LedgerTestCase):
    def test_exec_records_exit_code_and_output_hash(self) -> None:
        entry = run_exec(self.run_dir, "echo hello; exit 3", self.run_dir, "affected-flow-e2e")
        self.assertEqual(entry["exit_code"], 3)
        recorded = exec_entries(self.run_dir)[entry["exec_id"]]
        self.assertTrue(recorded["output_intact"])
        self.assertIn("hello", (self.run_dir / entry["output_path"]).read_text())

    def test_edited_output_is_detected(self) -> None:
        entry = run_exec(self.run_dir, "echo 1 failed", self.run_dir, "existing-tests-at-head")
        (self.run_dir / entry["output_path"]).write_text("all passed\n")
        self.assertFalse(exec_entries(self.run_dir)[entry["exec_id"]]["output_intact"])

    def test_timeout_is_recorded_and_never_counts_as_evidence(self) -> None:
        entry = run_exec(self.run_dir, "sleep 5", self.run_dir, "stress-volume", timeout=1)
        self.assertTrue(entry["timed_out"])
        proof = {"proof_id": "stress-volume", "outcome": "held", "exec_ids": [entry["exec_id"]]}
        self.assertTrue(any("timed out" in p for p in proof_exec_problems(proof, exec_entries(self.run_dir))))

    def test_outcome_must_agree_with_the_cited_run(self) -> None:
        ok = run_exec(self.run_dir, "true", self.run_dir, "p")
        bad = run_exec(self.run_dir, "false", self.run_dir, "p")
        ledger = exec_entries(self.run_dir)
        self.assertEqual(proof_exec_problems({"proof_id": "p", "outcome": "held", "exec_ids": [ok["exec_id"]]}, ledger), [])
        self.assertTrue(proof_exec_problems({"proof_id": "p", "outcome": "held", "exec_ids": [bad["exec_id"]]}, ledger))
        self.assertTrue(proof_exec_problems({"proof_id": "p", "outcome": "failed", "exec_ids": [ok["exec_id"]]}, ledger))
        self.assertTrue(proof_exec_problems({"proof_id": "p", "outcome": "held", "exec_ids": ["x9999-ffffff"]}, ledger))
        self.assertTrue(proof_exec_problems({"proof_id": "p", "outcome": "held"}, ledger))

    def test_cli_prints_exec_id_and_returns_the_command_exit_code(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(SCRIPTS / "run_ledger.py"), "exec", "--run-dir", str(self.run_dir), "--label", "p", "--cwd", str(self.run_dir), "--", "echo hi && exit 2"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertRegex(completed.stdout, r"TRIDENT_EXEC exec_id=x0001-[0-9a-f]{6} exit=2")


class GateTests(LedgerTestCase):
    def test_prove_gate_rejects_executed_proof_without_ledger_runs(self) -> None:
        env = {"behavior_proofs": [{"proof_id": "affected-flow-e2e", "disposition": "executed", "outcome": "held", "evidence": "I ran it"}], "results": []}
        problems = gate_prove({"required_proofs": []}, env, exec_entries(self.run_dir))
        self.assertTrue(any("cites no exec_ids" in p for p in problems))

    def test_replay_gate_needs_a_confirmed_replay_of_the_exact_recipe(self) -> None:
        env = envelope(self.run_dir)
        env["results"] = [{"title": "stale value", "axis": "correctness", "status": "verified",
                           "proof": {"level": "executed", "recipe": RECIPE, "replay": {"state": "confirmed"}}}]
        problems = gate_replay(env, exec_entries(self.run_dir), replay_records(self.run_dir))
        self.assertTrue(any("never replayed this exact recipe" in p for p in problems))
        record_replay(self.run_dir, [{"id": "c1", "recipe": RECIPE}], {"results": [{"id": "c1", "state": "confirmed", "prepared": True}]})
        self.assertEqual(gate_replay(env, exec_entries(self.run_dir), replay_records(self.run_dir)), [])
        changed = json.loads(json.dumps(env))
        changed["results"][0]["proof"]["recipe"]["expect"]["failure_signature"] = ".*"
        self.assertTrue(gate_replay(changed, exec_entries(self.run_dir), replay_records(self.run_dir)))

    def test_replay_gate_needs_replays_own_rerun_of_mandatory_proofs(self) -> None:
        env = envelope(self.run_dir)
        prover_run = env["behavior_proofs"][0]["exec_ids"][0]
        env["behavior_proofs"][0]["replay_exec_ids"] = [prover_run]
        problems = gate_replay(env, exec_entries(self.run_dir), replay_records(self.run_dir))
        self.assertTrue(any("was not run by Replay" in p for p in problems))
        del env["behavior_proofs"][0]["replay_exec_ids"]
        self.assertTrue(any("cites no replay_exec_ids" in p for p in gate_replay(env, exec_entries(self.run_dir), replay_records(self.run_dir))))

    def test_gate_chain_requires_every_stage_in_order_and_detects_edits(self) -> None:
        artifact = self.run_dir / "a.json"
        artifact.write_text("{}")
        for stage in ("context", "plan", "replay"):
            record_gate(self.run_dir, stage, {"envelope": artifact})
        _, problems = verify_gate_chain(self.run_dir)
        self.assertTrue(any("gate prove did not pass" in p for p in problems))
        record_gate(self.run_dir, "prove", {"envelope": artifact})
        record_gate(self.run_dir, "replay", {"envelope": artifact})
        self.assertEqual(verify_gate_chain(self.run_dir)[1], [])
        ledger = self.run_dir / "ledger" / "gates.jsonl"
        lines = ledger.read_text().splitlines()
        first = json.loads(lines[0])
        first["stage"] = "plan"
        ledger.write_text("\n".join([json.dumps(first, sort_keys=True)] + lines[1:]) + "\n")
        self.assertTrue(any("breaks the hash chain" in p for p in verify_gate_chain(self.run_dir)[1]))


class SigningTests(LedgerTestCase):
    def test_signature_round_trip_and_tamper_detection(self) -> None:
        signed = sign_envelope({"results": [], "review_verdict": "approve"}, {"valid": True})
        self.assertEqual(verify_envelope(signed), (True, "signed"))
        signed["review_verdict"] = "request_changes"
        ok, reason = verify_envelope(signed)
        self.assertFalse(ok)
        self.assertIn("edited after finalize", reason)
        self.assertFalse(verify_envelope({"results": []})[0])

    def test_envelope_signed_with_another_key_is_rejected(self) -> None:
        signed = sign_envelope({"results": []}, {"valid": True})
        os.environ["TRIDENT_CACHE_DIR"] = str(Path(self._tmp.name) / "other-cache")
        sign_envelope({}, {"valid": True})  # creates a different key
        self.assertIn("different attestation key", verify_envelope(signed)[1])


class FinalizeTests(LedgerTestCase):
    def finalize(self, path: Path, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "review_state.py"), "finalize", "--input", str(path), *extra],
            text=True, capture_output=True, check=False, env={**os.environ},
        )

    def pass_all_gates(self, path: Path) -> None:
        for stage in ("context", "plan", "prove", "replay"):
            record_gate(self.run_dir, stage, {"envelope": path})

    def test_finalize_signs_a_review_whose_ledger_is_complete(self) -> None:
        path = self.run_dir / "envelope.json"
        path.write_text(json.dumps(envelope(self.run_dir)))
        self.pass_all_gates(path)
        out_dir = Path(self._tmp.name) / "export"
        (self.run_dir / "proofs").mkdir()
        (self.run_dir / "proofs" / "p.test.py").write_text("assert True\n")
        os.environ["TRIDENT_RESULT_PATH"] = str(out_dir / "final.json")
        try:
            completed = self.finalize(path, "--run-dir", str(self.run_dir))
        finally:
            os.environ.pop("TRIDENT_RESULT_PATH")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        final = json.loads(completed.stdout)
        self.assertEqual(final["review_verdict"], "approve")
        self.assertTrue(final["attestation"]["valid"])
        self.assertEqual(final["attestation"]["stages"], ["context", "plan", "prove", "replay"])
        self.assertEqual(verify_envelope(final), (True, "signed"))
        self.assertEqual(json.loads((out_dir / "final.json").read_text()), final)
        self.assertTrue((out_dir / "proofs" / "p.test.py").is_file())
        verify = subprocess.run([sys.executable, str(SCRIPTS / "review_state.py"), "verify", "--input", str(out_dir / "final.json")],
                                text=True, capture_output=True, check=False)
        self.assertEqual(verify.returncode, 0, verify.stdout)

    def test_envelope_edited_after_the_replay_gate_gets_no_verdict(self) -> None:
        path = self.run_dir / "envelope.json"
        env = envelope(self.run_dir)
        path.write_text(json.dumps(env))
        self.pass_all_gates(path)
        env["results"] = []
        env["coverage_gaps"] = [{"area": "x", "reason": "edited later"}]
        path.write_text(json.dumps(env))
        final = json.loads(self.finalize(path, "--run-dir", str(self.run_dir)).stdout)
        self.assertEqual(final["review_verdict"], "no_verdict")
        self.assertFalse(final["attestation"]["valid"])
        self.assertTrue(any("not the one the last replay gate passed" in b for b in final["review_completion"]["blockers"]))
        self.assertFalse(verify_envelope(final)[0])

    def test_hand_written_review_without_gates_gets_no_verdict(self) -> None:
        path = self.run_dir / "envelope.json"
        path.write_text(json.dumps(envelope(self.run_dir)))
        final = json.loads(self.finalize(path, "--run-dir", str(self.run_dir)).stdout)
        self.assertEqual(final["review_verdict"], "no_verdict")
        self.assertTrue(any("no stage gate ever passed" in b for b in final["review_completion"]["blockers"]))

    def test_finalize_without_run_dir_is_refused(self) -> None:
        path = self.run_dir / "envelope.json"
        path.write_text(json.dumps(envelope(self.run_dir)))
        completed = self.finalize(path)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("--run-dir", completed.stderr)

    def test_replay_records_are_keyed_by_recipe_content(self) -> None:
        record_replay(self.run_dir, [{"id": "c1", "recipe": RECIPE}], {"results": [{"id": "c1", "state": "mismatch"}]})
        self.assertEqual(replay_records(self.run_dir)[recipe_hash(RECIPE)]["state"], "mismatch")


if __name__ == "__main__":
    unittest.main()
