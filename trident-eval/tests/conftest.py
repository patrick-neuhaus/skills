from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.dont_write_bytecode = True  # keep trident/ and this folder free of __pycache__

EVAL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVAL))

PY = shlex.quote(sys.executable)
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

BASE_CALC = "def total(items):\n    return sum(items)\n"
HEAD_CALC = "def total(items):\n    # skip missing values\n    return sum(i for i in items if i is not None)\n"
SEED_PATCH = """--- a/calc.py
+++ b/calc.py
@@ -1,3 +1,3 @@
 def total(items):
     # skip missing values
-    return sum(i for i in items if i is not None)
+    return sum(i for i in items[1:] if i is not None)
"""
ORACLE = """import calc
got = calc.total([1, 2, 3])
if got != 6:
    print(f"TOTAL_WRONG: total([1, 2, 3]) == {got}")
    raise SystemExit(1)
print("ok")
"""
ALWAYS_PASS = "print('fine')\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def commit_file(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def oracle_spec(signature: str = "TOTAL_WRONG") -> dict:
    return {"files": [{"source": "oracle.py", "dest": "trident_oracle.py"}], "setup": [],
            "command": f"{PY} trident_oracle.py", "cwd": ".", "timeout_seconds": 60, "failure_signature": signature}


def write_case(cases_dir: Path, case: dict, files: dict[str, str] | None = None) -> None:
    folder = cases_dir / "cases"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case['case_id']}.json").write_text(json.dumps(case, indent=2), encoding="utf-8")
    for rel, content in (files or {}).items():
        path = folder / case["case_id"] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.repo = tmp / "src-repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.base = commit_file(self.repo, "calc.py", BASE_CALC, "add total")
        self.head = commit_file(self.repo, "calc.py", HEAD_CALC, "total skips None")
        self.cases_dir = tmp / "cases"
        self.work_dir = tmp / "work"
        self.seeded = {
            "case_id": "py-seeded-1", "repo": str(self.repo), "language": "python", "source": "seeded",
            "bug_class": "off-by-one", "base_sha": self.base, "head_sha": self.head, "seed_patch": "seed.patch",
            "ground_truth": {"files": ["calc.py"], "lines": {"calc.py": [[3, 3]]}},
            "oracle": oracle_spec(), "notes": "slice drops the first item",
        }
        self.clean = {
            "case_id": "py-clean-1", "repo": str(self.repo), "language": "python", "source": "clean",
            "bug_class": None, "base_sha": self.base, "head_sha": self.head,
            "ground_truth": {"files": [], "lines": {}}, "oracle": {**oracle_spec(), "failure_signature": None},
        }
        write_case(self.cases_dir, self.seeded, {"seed.patch": SEED_PATCH, "oracle.py": ORACLE})
        write_case(self.cases_dir, self.clean, {"oracle.py": ORACLE})
        self.trident = tmp / "trident-under-test"
        (self.trident / "scripts").mkdir(parents=True)
        (self.trident / "SKILL.md").write_text("# fake trident\n", encoding="utf-8")
        # Stub verifier: valid unless the envelope says it was tampered with.
        (self.trident / "scripts" / "review_state.py").write_text(
            "import json, sys\n"
            "assert sys.argv[1] == 'verify'\n"
            "data = json.load(open(sys.argv[sys.argv.index('--input') + 1]))\n"
            "sys.exit(3 if data.get('tampered') else 0)\n", encoding="utf-8")

    def source_state(self) -> tuple[str, str, str]:
        return git(self.repo, "rev-parse", "HEAD"), git(self.repo, "status", "--porcelain"), git(self.repo, "branch", "--list")


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)
