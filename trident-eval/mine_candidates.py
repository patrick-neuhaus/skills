#!/usr/bin/env python3
"""List candidate (bug-introducing commit, fix commit) pairs from git history.

A fix commit is one whose message matches fix|bug|regression|revert|hotfix.
For each, the introducing commit is looked for in three ways:

- revert: "This reverts commit X" names X directly;
- reference: the message mentions #N and another commit (a merge "Merge pull
  request #N" or a squash "(#N)") carries the same number and touched the same
  files;
- blame (light SZZ): the lines the fix removed or changed are blamed at the
  fix's parent; each commit that last touched them is a candidate.

The output is JSON evidence for a human or agent who writes the case and its
oracle. It never writes cases. SZZ labels are noisy (R-SZZ precision is about
66%), so every candidate needs an oracle that passes the three-point check in
validate_case.py before it becomes a case.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


FIX_RE = re.compile(r"\b(fix(es|ed|ing)?|bug(fix)?|regression|revert(s|ed)?|hotfix)\b", re.IGNORECASE)
REVERT_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})", re.IGNORECASE)
REF_RE = re.compile(r"#(\d+)\b")
MAX_BLAME_HUNKS = 40


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=False)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def commits(repo: Path, since: str, rev: str) -> list[dict[str, Any]]:
    out = git(repo, "log", rev, f"--since={since}", "--format=%H%x1f%P%x1f%s%x1f%b%x1e")
    items = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, parents, subject, body = (record.split("\x1f") + ["", "", ""])[:4]
        items.append({"sha": sha, "parents": parents.split(), "subject": subject, "body": body.strip()})
    return items


def changed_files(repo: Path, commit: dict[str, Any]) -> set[str]:
    parent = commit["parents"][0] if commit["parents"] else None
    if parent is None:
        out = git(repo, "show", "--format=", "--name-only", commit["sha"])
    else:
        out = git(repo, "diff", "--name-only", parent, commit["sha"])
    return {line for line in out.splitlines() if line}


def removed_hunks(repo: Path, commit: dict[str, Any]) -> list[tuple[str, int, int]]:
    """(path, start, count) of old-side lines the fix removed or changed."""
    if not commit["parents"]:
        return []
    out = git(repo, "diff", "-U0", "--no-renames", commit["parents"][0], commit["sha"])
    hunks: list[tuple[str, int, int]] = []
    path = None
    for line in out.splitlines():
        if line.startswith("--- "):
            path = None if line[4:] == "/dev/null" else line[4:].removeprefix("a/")
        match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+", line)
        if match and path:
            start, count = int(match.group(1)), int(match.group(2) if match.group(2) is not None else 1)
            if count > 0:
                hunks.append((path, start, count))
    return hunks[:MAX_BLAME_HUNKS]


def blame(repo: Path, parent: str, path: str, start: int, count: int) -> dict[str, int]:
    out = git(repo, "blame", "--porcelain", "-L", f"{start},{start + count - 1}", parent, "--", path, check=False)
    counts: dict[str, int] = {}
    for line in out.splitlines():
        match = re.match(r"^([0-9a-f]{40}) \d+ \d+", line)
        if match:
            counts[match.group(1)] = counts.get(match.group(1), 0) + 1
    return counts


def mine(repo: Path, since: str, rev: str = "HEAD") -> dict[str, Any]:
    history = commits(repo, since, rev)
    by_sha = {c["sha"]: c for c in history}
    ref_index: dict[str, list[dict[str, Any]]] = {}
    for commit in history:
        for number in set(REF_RE.findall(commit["subject"] + "\n" + commit["body"])):
            ref_index.setdefault(number, []).append(commit)
    files_cache: dict[str, set[str]] = {}

    def files(commit: dict[str, Any]) -> set[str]:
        if commit["sha"] not in files_cache:
            files_cache[commit["sha"]] = changed_files(repo, commit)
        return files_cache[commit["sha"]]

    def describe(sha: str) -> dict[str, Any]:
        if sha in by_sha:
            return by_sha[sha]
        line = git(repo, "log", "-1", "--format=%H%x1f%P%x1f%s", sha, check=False).strip()
        if not line:
            return {"sha": sha, "parents": [], "subject": "", "body": ""}
        full, parents, subject = (line.split("\x1f") + ["", ""])[:3]
        return {"sha": full, "parents": parents.split(), "subject": subject, "body": ""}

    found: dict[tuple[str, str], dict[str, Any]] = {}

    def add(fix: dict[str, Any], intro_sha: str, method: str, evidence: dict[str, Any]) -> None:
        intro = describe(intro_sha)
        if intro["sha"] == fix["sha"]:
            return
        key = (intro["sha"], fix["sha"])
        entry = found.setdefault(key, {
            "fix_sha": fix["sha"], "fix_subject": fix["subject"],
            "introducing_sha": intro["sha"], "introducing_subject": intro["subject"],
            "suggested_base_sha": intro["parents"][0] if intro["parents"] else None,
            "suggested_head_sha": intro["sha"],
            "shared_files": sorted(files(fix) & files(intro)) if intro["parents"] else [],
            "methods": [], "evidence": {},
        })
        if method not in entry["methods"]:
            entry["methods"].append(method)
        entry["evidence"].setdefault(method, []).append(evidence)

    for fix in history:
        message = fix["subject"] + "\n" + fix["body"]
        if not FIX_RE.search(message) or len(fix["parents"]) > 1:
            continue
        for sha in REVERT_RE.findall(message):
            add(fix, sha, "revert", {"message": "This reverts commit " + sha})
        for number in set(REF_RE.findall(message)):
            for other in ref_index.get(number, []):
                if other["sha"] == fix["sha"]:
                    continue
                shared = files(fix) & files(other)
                if shared:
                    add(fix, other["sha"], "reference", {"ref": f"#{number}", "shared_files": sorted(shared)})
        parent = fix["parents"][0] if fix["parents"] else None
        if parent:
            for path, start, count in removed_hunks(repo, fix):
                for sha, lines in blame(repo, parent, path, start, count).items():
                    add(fix, sha, "blame", {"path": path, "start": start, "count": count, "blamed_lines": lines})
    candidates = sorted(found.values(), key=lambda c: (-len(c["methods"]), c["fix_sha"], c["introducing_sha"]))
    return {
        "schema_version": "trident-eval-candidates-v1",
        "repo": str(repo),
        "since": since,
        "note": "SZZ-style labels are noisy (R-SZZ precision ~66%). Each candidate needs an oracle that passes at base, fails at the buggy head and passes at fix before it becomes a case.",
        "candidates": candidates,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--since", default="12 months ago")
    parser.add_argument("--rev", default="HEAD", help="history to walk (default HEAD)")
    args = parser.parse_args()
    json.dump(mine(args.repo.resolve(), args.since, args.rev), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
