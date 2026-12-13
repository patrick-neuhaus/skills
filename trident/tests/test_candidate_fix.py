"""Candidate Fix: a failing proof must pass once the claimed defect is fixed."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from replay_proofs import replay  # noqa: E402
from run_ledger import fix_check_problem  # noqa: E402


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True).stdout


class ReplayFixSideTests(unittest.TestCase):
    """A real repo: calc.py doubles a charge; the proof asserts the charge and, optionally, an incidental log line."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "calc.py").write_text("def charge(n):\n    print('charging')\n    return n * 2\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "buggy")
        self.head = base / "head"
        git(self.repo, "worktree", "add", "--detach", str(self.head), "HEAD", "-q")
        self.proofs = base / "proofs"
        (self.proofs / "p").mkdir(parents=True)
        # The smallest fix also drops the log line, as a real fix might.
        (self.proofs / "p" / "fix.patch").write_text(
            "--- a/calc.py\n+++ b/calc.py\n@@ -1,3 +1,2 @@\n def charge(n):\n-    print('charging')\n-    return n * 2\n+    return n\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def proof(self, test_body: str) -> dict:
        (self.proofs / "p" / "t.py").write_text(test_body)
        return {"id": "COR-1", "recipe": {
            "files": [{"source": "p/t.py", "dest": "trident_proof_t.py"}],
            "command": "python3 trident_proof_t.py", "candidate_fix": {"patch": "p/fix.patch"},
            "expect": {"head": "fail", "fix": "pass", "failure_signature": "charged 2 times"}}}

    def test_specific_proof_is_confirmed_and_the_fix_is_reverted(self) -> None:
        body = "import calc,sys\nif calc.charge(1) != 1: sys.exit('charged 2 times')\n"
        report = replay([self.proof(body)], self.head, None, self.proofs)
        result = report["results"][0]
        self.assertEqual(result["state"], "confirmed", json.dumps(result, indent=1))
        self.assertEqual(result["fix"]["outcome"], "pass")
        self.assertEqual(git(self.head, "status", "--porcelain"), "")

    def test_proof_that_pins_incidental_output_is_overfit(self) -> None:
        body = ("import calc,sys,io,contextlib\nbuf=io.StringIO()\nwith contextlib.redirect_stdout(buf): r=calc.charge(1)\n"
                "if 'charging' not in buf.getvalue(): sys.exit('log line missing')\nif r != 1: sys.exit('charged 2 times')\n")
        report = replay([self.proof(body)], self.head, None, self.proofs)
        self.assertEqual(report["results"][0]["state"], "overfit")
        self.assertEqual(report["summary"]["overfit"], 1)
        self.assertEqual(git(self.head, "status", "--porcelain"), "")


class FixCheckRuleTests(unittest.TestCase):
    def item(self, recipe: dict, classification: str = "P2") -> dict:
        return {"axis": "correctness", "classification": classification, "proof": {"recipe": recipe}}

    BASE = {"command": "x", "expect": {"head": "fail", "failure_signature": "s"}}

    def test_blocking_claim_without_fix_or_reason_is_refused(self) -> None:
        self.assertIsNotNone(fix_check_problem(self.item(self.BASE), {"fix_outcome": None}))

    def test_short_reason_is_not_enough(self) -> None:
        self.assertIsNotNone(fix_check_problem(self.item({**self.BASE, "candidate_fix": {"none": "hard"}}), None))

    def test_reason_or_passing_fix_is_accepted(self) -> None:
        reason = {**self.BASE, "candidate_fix": {"none": "needs a product decision on retry semantics"}}
        self.assertIsNone(fix_check_problem(self.item(reason), None))
        patched = {**self.BASE, "candidate_fix": {"patch": "p/fix.patch"}}
        self.assertIsNone(fix_check_problem(self.item(patched), {"fix_outcome": "pass"}))
        self.assertIsNotNone(fix_check_problem(self.item(patched), {"fix_outcome": "fail"}))

    def test_non_blocking_or_behavior_proofs_are_exempt(self) -> None:
        self.assertIsNone(fix_check_problem(self.item(self.BASE, "P3"), None))
        self.assertIsNone(fix_check_problem(self.item({"command": "x", "expect": {"head": "pass"}}), None))


if __name__ == "__main__":
    unittest.main()
