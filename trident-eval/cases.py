#!/usr/bin/env python3
"""Load and validate Trident eval cases, and materialize their three commits.

A case is one JSON file, ``<cases_dir>/cases/<case_id>.json``, plus an optional
folder ``<cases_dir>/cases/<case_id>/`` holding oracle files and the seed patch.
See README.md for the format.

Every repository is used through a private mirror clone under the work dir
(``git clone --shared`` for local paths, so objects are borrowed, not copied).
The source clone's branches and working tree are never touched; all checkouts
are detached worktrees of the mirror.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


HERE = Path(__file__).resolve().parent
TRIDENT_SCRIPTS = HERE.parent / "trident" / "scripts"
DEFAULT_CASES_DIR = Path(os.environ.get("TRIDENT_EVAL_CASES") or Path.home() / "projetos" / "ia" / "trident-eval-cases")
DEFAULT_WORK_DIR = Path.home() / ".cache" / "trident-eval" / "work"

SOURCES = {"mined", "seeded", "clean"}
REQUIRED = ("case_id", "repo", "language", "source", "base_sha", "head_sha")
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
# Fixed identity and dates make the seeded commit reproducible: same case, same SHA.
SEED_ENV = {
    "GIT_AUTHOR_NAME": "trident-eval", "GIT_AUTHOR_EMAIL": "trident-eval@localhost",
    "GIT_COMMITTER_NAME": "trident-eval", "GIT_COMMITTER_EMAIL": "trident-eval@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def repo_lock(path: Path) -> threading.Lock:
    """One lock per mirror: git worktree add/remove is not safe to run concurrently."""
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def import_replay():
    """Import Trident's replay_proofs module (reused, never copied or modified)."""
    if str(TRIDENT_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(TRIDENT_SCRIPTS))
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # leave no __pycache__ in trident/
    try:
        import replay_proofs  # noqa: PLC0415
    finally:
        sys.dont_write_bytecode = previous

    return replay_proofs


class CaseError(Exception):
    pass


def git(cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=False,
        env={**os.environ, **(env or {})}, input=input_text,
    )
    if check and result.returncode != 0:
        raise CaseError(f"git {' '.join(args)} failed in {cwd}: {result.stderr.strip()[-2000:]}")
    return result.stdout.strip()


# ---------------------------------------------------------------- load/validate

def case_folder(case: dict[str, Any]) -> Path:
    return Path(case["_dir"])


def validate_case_data(case: dict[str, Any]) -> list[str]:
    """Static checks on the case JSON. Returns a list of problems (empty = ok)."""
    errors: list[str] = []
    for key in REQUIRED:
        if not case.get(key):
            errors.append(f"missing {key}")
    if case.get("case_id") and not CASE_ID_RE.match(str(case["case_id"])):
        errors.append("case_id may only use letters, digits, '.', '_' and '-'")
    source = case.get("source")
    if source and source not in SOURCES:
        errors.append(f"source must be one of {sorted(SOURCES)}")
    for key in ("base_sha", "head_sha", "fix_sha"):
        if case.get(key) and not SHA_RE.match(str(case[key])):
            errors.append(f"{key} is not a hex SHA")
    oracle = case.get("oracle")
    if source == "mined" and not case.get("fix_sha"):
        errors.append("mined case needs fix_sha")
    if source == "seeded" and not case.get("seed_patch"):
        errors.append("seeded case needs seed_patch")
    if source in {"mined", "seeded"}:
        gt = case.get("ground_truth") or {}
        if not gt.get("files"):
            errors.append("bug case needs ground_truth.files")
        for path, ranges in (gt.get("lines") or {}).items():
            if path not in (gt.get("files") or []):
                errors.append(f"ground_truth.lines path {path} is not in ground_truth.files")
            for item in ranges or []:
                if not (isinstance(item, list) and len(item) == 2 and all(isinstance(n, int) for n in item) and item[0] <= item[1]):
                    errors.append(f"ground_truth.lines[{path}] range {item!r} must be [start, end]")
        if not oracle:
            errors.append("bug case needs an oracle")
    if oracle:
        if not oracle.get("command"):
            errors.append("oracle needs command")
        if source in {"mined", "seeded"} and not oracle.get("failure_signature"):
            errors.append("bug oracle needs failure_signature")
        if oracle.get("failure_signature"):
            try:
                re.compile(oracle["failure_signature"])
            except re.error as exc:
                errors.append(f"oracle.failure_signature is not a valid regex: {exc}")
        for item in oracle.get("files") or []:
            if not isinstance(item, dict) or not item.get("source") or not item.get("dest"):
                errors.append("oracle.files entries need source and dest")
    return errors


def load_case(path: Path) -> dict[str, Any]:
    case = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(case, dict):
        raise CaseError(f"{path} is not a JSON object")
    if case.get("case_id") and case["case_id"] != path.stem:
        raise CaseError(f"{path}: case_id {case['case_id']!r} does not match the file name")
    case["_file"] = str(path.resolve())
    case["_dir"] = str((path.parent / path.stem).resolve())
    case["_hash"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return case


def load_cases(cases_dir: Path) -> dict[str, dict[str, Any]]:
    folder = cases_dir / "cases"
    if not folder.is_dir():
        return {}
    return {p.stem: load_case(p) for p in sorted(folder.glob("*.json"))}


def read_suite(spec: str, cases_dir: Path) -> list[str]:
    """A suite is 'all' or a file of case ids (one per line, '#' comments)."""
    if spec == "all":
        return sorted(load_cases(cases_dir))
    path = Path(spec)
    if not path.is_file() and (cases_dir / "suites" / spec).is_file():
        path = cases_dir / "suites" / spec
    ids = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            ids.append(line)
    return ids


# ---------------------------------------------------------------- validation status

def validation_path(cases_dir: Path, case_id: str) -> Path:
    return cases_dir / "validation" / f"{case_id}.json"


def validation_status(cases_dir: Path, case: dict[str, Any]) -> tuple[bool, str]:
    """A case is usable only if validate_case.py marked it valid for this exact case file."""
    path = validation_path(cases_dir, case["case_id"])
    if not path.is_file():
        return False, "not validated; run validate_case.py"
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("case_hash") != case.get("_hash"):
        return False, "case file changed since validation; rerun validate_case.py"
    if not record.get("valid"):
        return False, f"invalid: {record.get('reason')}"
    return True, "valid"


# ---------------------------------------------------------------- mirror + commits

def is_local(repo: str) -> bool:
    return "://" not in repo and not re.match(r"^[\w.-]+@[\w.-]+:", repo)


def mirror_path(work_dir: Path, repo: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(repo.rstrip("/")).name.removesuffix(".git"))[:40] or "repo"
    digest = hashlib.sha256(repo.encode()).hexdigest()[:10]
    return work_dir / "mirrors" / f"{name}-{digest}"


def has_commit(mirror: Path, sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=mirror, capture_output=True, check=False).returncode == 0


def ensure_mirror(repo: str, work_dir: Path) -> Path:
    """Create (once) a private clone of ``repo``; never touches the source clone."""
    mirror = mirror_path(work_dir, repo)
    with repo_lock(mirror):
        if not (mirror / ".git").exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            source = str(Path(repo).expanduser().resolve()) if is_local(repo) else repo
            if is_local(repo) and not Path(source).exists():
                raise CaseError(f"repo {repo} does not exist")
            args = ["clone", "--quiet", "--no-checkout"] + (["--shared"] if is_local(repo) else []) + [source, str(mirror)]
            tmp = mirror.with_name(mirror.name + ".tmp")
            shutil.rmtree(tmp, ignore_errors=True)
            args[-1] = str(tmp)
            git(work_dir, *args)
            tmp.rename(mirror)
    return mirror


def ensure_commit(mirror: Path, sha: str) -> str:
    if not has_commit(mirror, sha):
        git(mirror, "fetch", "--quiet", "origin", check=False)
        if not has_commit(mirror, sha):
            git(mirror, "fetch", "--quiet", "origin", sha, check=False)
    if not has_commit(mirror, sha):
        raise CaseError(f"commit {sha} not found in {mirror}")
    return git(mirror, "rev-parse", f"{sha}^{{commit}}")


def seed_patch_text(case: dict[str, Any]) -> str:
    patch = str(case.get("seed_patch") or "")
    if "\n" in patch:
        return patch if patch.endswith("\n") else patch + "\n"
    path = (case_folder(case) / patch).resolve()
    if not path.is_file():
        raise CaseError(f"seed_patch {patch} not found in {case_folder(case)}")
    return path.read_text(encoding="utf-8")


def seed_ref(case_id: str) -> str:
    return f"refs/trident-eval/{case_id}/head"


def make_seeded_head(mirror: Path, case: dict[str, Any], head: str) -> str:
    """Commit seed_patch on top of head without a checkout, using a private index."""
    patch = seed_patch_text(case)
    with tempfile.TemporaryDirectory(prefix="trident-eval-index-") as tmp:
        env = {**SEED_ENV, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(mirror, "read-tree", head, env=env)
        patch_file = Path(tmp) / "seed.patch"
        patch_file.write_text(patch, encoding="utf-8")
        result = subprocess.run(["git", "apply", "--cached", "--whitespace=nowarn", str(patch_file)], cwd=mirror, text=True,
                                capture_output=True, env={**os.environ, **env}, check=False)
        if result.returncode != 0:
            raise CaseError(f"seed_patch does not apply on {head[:12]}: {result.stderr.strip()[-1000:]}")
        tree = git(mirror, "write-tree", env=env)
    if tree == git(mirror, "rev-parse", f"{head}^{{tree}}"):
        raise CaseError("seed_patch produces no change")
    commit = git(mirror, "commit-tree", tree, "-p", head, "-m", f"trident-eval seeded bug {case['case_id']}", env=SEED_ENV)
    git(mirror, "update-ref", seed_ref(case["case_id"]), commit)
    return commit


@dataclass
class Resolved:
    case_id: str
    mirror: Path
    base: str
    buggy_head: str
    fix: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"mirror": str(self.mirror), "base": self.base, "buggy_head": self.buggy_head, "fix": self.fix}


def materialize(case: dict[str, Any], work_dir: Path) -> Resolved:
    """Return (base, buggy head, fix) SHAs inside the case's mirror clone.

    mined: buggy head = head_sha, fix = fix_sha.
    seeded: buggy head = head_sha + seed_patch (ref refs/trident-eval/<id>/head), fix = head_sha.
    clean: buggy head = head_sha, fix = None.
    """
    errors = validate_case_data(case)
    if errors:
        raise CaseError("; ".join(errors))
    mirror = ensure_mirror(case["repo"], work_dir)
    with repo_lock(mirror):
        base = ensure_commit(mirror, case["base_sha"])
        head = ensure_commit(mirror, case["head_sha"])
        if case["source"] == "seeded":
            return Resolved(case["case_id"], mirror, base, make_seeded_head(mirror, case, head), head)
        if case["source"] == "mined":
            return Resolved(case["case_id"], mirror, base, head, ensure_commit(mirror, case["fix_sha"]))
        return Resolved(case["case_id"], mirror, base, head, None)


@contextlib.contextmanager
def detached_worktree(mirror: Path, sha: str, parent: Path, name: str = "wt") -> Iterator[Path]:
    """A fresh detached worktree of the mirror at sha, removed afterwards."""
    parent.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=parent))
    path.rmdir()
    with repo_lock(mirror):
        git(mirror, "worktree", "add", "--quiet", "--detach", str(path), sha)
    try:
        yield path
    finally:
        with repo_lock(mirror):
            git(mirror, "worktree", "remove", "--force", str(path), check=False)
            shutil.rmtree(path, ignore_errors=True)
            git(mirror, "worktree", "prune", check=False)


def run_recipe_at(mirror: Path, sha: str, recipe: dict[str, Any], expected: str, proof_root: Path,
                  scratch: Path, side: str) -> dict[str, Any]:
    """Run one recipe at one commit in a fresh detached worktree via replay_proofs.run_side.

    ``expected`` is ``pass`` or ``fail``; ``side`` labels the point (base, head, fix)
    and is exported to the command as TRIDENT_SIDE.
    """
    replay_proofs = import_replay()
    proof = {"recipe": {**recipe, "expect": {side: expected, "failure_signature": recipe.get("failure_signature")
                                             or (recipe.get("expect") or {}).get("failure_signature")}}}
    with detached_worktree(mirror, sha, scratch, name=side) as worktree:
        result = replay_proofs.run_side(proof, side, worktree, proof_root)
    result["sha"] = sha
    return result


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Check case JSON files and materialize their commits.")
    parser.add_argument("--cases-dir", type=Path, default=DEFAULT_CASES_DIR)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--materialize", action="store_true", help="also clone mirrors and resolve SHAs")
    parser.add_argument("case_ids", nargs="*")
    args = parser.parse_args()
    cases = load_cases(args.cases_dir)
    report = {}
    for case_id in args.case_ids or sorted(cases):
        case = cases.get(case_id)
        if not case:
            report[case_id] = {"errors": ["case file not found"]}
            continue
        entry: dict[str, Any] = {"errors": validate_case_data(case)}
        if args.materialize and not entry["errors"]:
            try:
                entry["resolved"] = materialize(case, args.work_dir).as_dict()
            except CaseError as exc:
                entry["errors"].append(str(exc))
        report[case_id] = entry
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 1 if any(item["errors"] for item in report.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
