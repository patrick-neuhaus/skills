#!/usr/bin/env python3
"""Create a tiny throwaway repo and two eval cases, to try the harness end to end.

Writes <out>/repo (a git repo) and <out>/cases (one seeded bug, one clean
control, and suites/demo.txt). Standard library only; never calls a model.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


GIT_ENV = {"GIT_AUTHOR_NAME": "demo", "GIT_AUTHOR_EMAIL": "demo@localhost",
           "GIT_COMMITTER_NAME": "demo", "GIT_COMMITTER_EMAIL": "demo@localhost"}
BASE = '''def total(prices):
    """Sum of every price in the cart."""
    return sum(prices)
'''
HEAD = '''def total(prices):
    """Sum of every price in the cart; missing prices (None) are ignored."""
    return sum(price for price in prices if price is not None)
'''
SEED_PATCH = '''--- a/cart.py
+++ b/cart.py
@@ -1,3 +1,3 @@
 def total(prices):
     """Sum of every price in the cart; missing prices (None) are ignored."""
-    return sum(price for price in prices if price is not None)
+    return sum(price for price in prices[1:] if price is not None)
'''
ORACLE = '''import cart

got = cart.total([10, 20, 30])
if got != 60:
    print(f"WRONG_TOTAL: total([10, 20, 30]) == {got}")
    raise SystemExit(1)
print("ok")
'''


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def commit(repo: Path, content: str, message: str) -> str:
    (repo / "cart.py").write_text(content, encoding="utf-8")
    git(repo, "add", "cart.py")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def make_demo(out: Path) -> Path:
    """Build the demo under ``out`` (must be new or empty) and return the cases dir."""
    out = out.expanduser().resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty; choose a new folder")
    repo, cases = out / "repo", out / "cases"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    base = commit(repo, BASE, "add cart total")
    head = commit(repo, HEAD, "ignore missing prices")

    common = {"repo": str(repo), "language": "python", "base_sha": base, "head_sha": head}
    oracle = {"files": [{"source": "oracle.py", "dest": "trident_oracle.py"}], "setup": [],
              "command": "python3 trident_oracle.py", "cwd": ".", "timeout_seconds": 60}
    items = [
        {"case_id": "demo-seeded-1", **common, "source": "seeded", "bug_class": "off-by-one",
         "seed_patch": "seed.patch", "ground_truth": {"files": ["cart.py"], "lines": {"cart.py": [[3, 3]]}},
         "oracle": {**oracle, "failure_signature": "WRONG_TOTAL"}, "notes": "the slice drops the first price"},
        {"case_id": "demo-clean-1", **common, "source": "clean", "oracle": oracle, "notes": "the same change, no bug"},
    ]
    for case in items:
        folder = cases / "cases" / case["case_id"]
        folder.mkdir(parents=True)
        (folder / "oracle.py").write_text(ORACLE, encoding="utf-8")
        if case["source"] == "seeded":
            (folder / "seed.patch").write_text(SEED_PATCH, encoding="utf-8")
        folder.with_name(folder.name + ".json").write_text(json.dumps(case, indent=2) + "\n", encoding="utf-8")
    (cases / "suites").mkdir()
    (cases / "suites" / "demo.txt").write_text("demo-seeded-1\ndemo-clean-1\n", encoding="utf-8")
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="new or empty folder")
    print(make_demo(parser.parse_args().out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
