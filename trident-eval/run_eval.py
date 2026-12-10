#!/usr/bin/env python3
"""Run one Trident version over a suite of valid cases, N trials each.

Layout written under --out (one results dir per label):

    <out>/manifest.json                     label, runner, model, Trident provenance
    <out>/<case_id>/<trial>/run.json        cost, duration, turns, usage, exit, timeout, stderr tail
    <out>/<case_id>/<trial>/final.json      Trident's trident-result-v1 envelope
    <out>/<case_id>/<trial>/proofs/         Trident's $RUN_DIR/proofs (recipe files)

Runner ``claude`` runs headless Claude Code in a fresh detached worktree of the
case mirror at the buggy head, with TRIDENT_RESULT_PATH pointing at final.json.
The prompt pins the Trident version by path, so the installed skill is not used.
Runner ``fixture`` copies a canned final.json (+ proofs/) instead; it is for tests.

Starting again is safe: a case/trial that already has run.json is skipped
unless --force. Each real run can take 20-60 minutes of a frontier model.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cases as C  # noqa: E402


STDERR_TAIL = 4000
PROMPT = (
    "Read {trident}/SKILL.md and follow it exactly, using the scripts in {trident}/scripts, "
    "to review the local range {base}..{head} in this repository (deep depth). Do not publish anything. "
    "This is an unattended run: start every subagent in the foreground and wait for it to finish; "
    "the session ends when you stop, so never leave Provers or Replay running in the background."
)


def trident_provenance(trident_dir: Path) -> dict[str, Any]:
    """sha256 over the Trident tree (paths + contents) and the git HEAD of its repo, if any."""
    digest = hashlib.sha256()
    files = sorted(
        p for p in trident_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc" and ".git" not in p.parts
    )
    for path in files:
        digest.update(path.relative_to(trident_dir).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=trident_dir, text=True, capture_output=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain", "--", "."], cwd=trident_dir, text=True, capture_output=True, check=False)
    return {
        "dir": str(trident_dir),
        "tree_sha256": digest.hexdigest(),
        "file_count": len(files),
        "git_head": head.stdout.strip() if head.returncode == 0 else None,
        "git_dirty": bool(dirty.stdout.strip()) if head.returncode == 0 else None,
    }


def build_prompt(trident_dir: Path, base: str, head: str) -> str:
    return PROMPT.format(trident=trident_dir, base=base, head=head)


def run_claude(case: dict[str, Any], resolved: C.Resolved, trial_dir: Path, args: argparse.Namespace) -> dict[str, Any]:
    final_path = (trial_dir / "final.json").resolve()
    prompt = build_prompt(args.trident_dir, resolved.base, resolved.buggy_head)
    command = [args.claude_bin, "-p", prompt, "--output-format", "json", "--permission-mode", "bypassPermissions"]
    if args.model:
        command += ["--model", args.model]
    env = {**os.environ, "TRIDENT_RESULT_PATH": str(final_path), "TRIDENT_EVAL": "1",
           # Headless Claude Code stops background subagents 10 minutes after the last turn.
           "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}
    scratch = args.work_dir / "scratch" / "runs" / args.label / case["case_id"]
    record: dict[str, Any] = {"prompt": prompt, "command": command[:1] + ["-p", "<prompt>"] + command[3:]}
    with C.detached_worktree(resolved.mirror, resolved.buggy_head, scratch, name=f"t{trial_dir.name}") as worktree:
        record["cwd"] = str(worktree)
        started = time.monotonic()
        process = subprocess.Popen(command, cwd=worktree, env=env, text=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=args.timeout_min * 60)
            record["timed_out"] = False
        except subprocess.TimeoutExpired:
            with_group(process.pid, signal.SIGTERM)
            try:
                stdout, stderr = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                with_group(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate()
            record["timed_out"] = True
        record["wall_ms"] = int((time.monotonic() - started) * 1000)
    record["exit_code"] = process.returncode
    record["stderr_tail"] = (stderr or "")[-STDERR_TAIL:]
    record["claude"] = parse_claude_output(stdout or "")
    (trial_dir / "claude-output.json").write_text(stdout or "", encoding="utf-8")
    return record


def with_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def parse_claude_output(stdout: str) -> dict[str, Any]:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        lines = [line for line in stdout.splitlines() if line.strip().startswith("{")]
        try:
            data = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            data = None
    if isinstance(data, list):
        data = next((item for item in reversed(data) if isinstance(item, dict) and item.get("type") == "result"), None)
    if not isinstance(data, dict):
        return {"parsed": False}
    keys = ("total_cost_usd", "duration_ms", "duration_api_ms", "num_turns", "usage", "is_error", "subtype", "session_id")
    return {"parsed": True, **{key: data.get(key) for key in keys}}


def fixture_source(case: dict[str, Any], trial: int, fixture_dir: Path | None) -> Path | None:
    candidates = []
    if fixture_dir:
        candidates += [fixture_dir / case["case_id"] / str(trial), fixture_dir / case["case_id"]]
    candidates += [C.case_folder(case) / "fixture" / str(trial), C.case_folder(case) / "fixture"]
    return next((path for path in candidates if path.is_dir()), None)


def run_fixture(case: dict[str, Any], resolved: C.Resolved, trial_dir: Path, args: argparse.Namespace) -> dict[str, Any]:
    started = time.monotonic()
    source = fixture_source(case, int(trial_dir.name), args.fixture_dir)
    record: dict[str, Any] = {"fixture": str(source) if source else None, "timed_out": False, "stderr_tail": ""}
    meta: dict[str, Any] = {}
    if source:
        if (source / "final.json").is_file():
            shutil.copy2(source / "final.json", trial_dir / "final.json")
        if (source / "proofs").is_dir():
            shutil.copytree(source / "proofs", trial_dir / "proofs", dirs_exist_ok=True)
        if (source / "run_meta.json").is_file():
            meta = json.loads((source / "run_meta.json").read_text(encoding="utf-8"))
    record["exit_code"] = int(meta.get("exit_code", 0 if source else 1))
    record["timed_out"] = bool(meta.get("timed_out", False))
    record["claude"] = {"parsed": bool(meta), **{k: meta.get(k) for k in ("total_cost_usd", "duration_ms", "num_turns", "usage")}}
    record["wall_ms"] = int(meta.get("wall_ms", (time.monotonic() - started) * 1000))
    return record


RUNNERS = {"claude": run_claude, "fixture": run_fixture}


def run_one(case: dict[str, Any], resolved: C.Resolved, trial: int, args: argparse.Namespace, provenance: dict[str, Any]) -> str:
    trial_dir = args.out / case["case_id"] / str(trial)
    if (trial_dir / "run.json").is_file() and not args.force:
        return "skipped"
    if trial_dir.exists():
        shutil.rmtree(trial_dir)
    trial_dir.mkdir(parents=True)
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        record = RUNNERS[args.runner](case, resolved, trial_dir, args)
    except (FileNotFoundError, PermissionError) as exc:
        # The runner could not even start (e.g. `claude` not on PATH under launchd).
        # That says nothing about Trident: leave no run.json so a resume retries it.
        shutil.rmtree(trial_dir, ignore_errors=True)
        raise SystemExit(f"runner could not start for {case['case_id']} trial {trial}: {exc}")
    except Exception as exc:  # noqa: BLE001 - a crash is recorded as a failed run, never as clean
        record = {"exit_code": None, "timed_out": False, "error": f"{type(exc).__name__}: {exc}", "claude": {"parsed": False}}
    run = {
        "schema_version": "trident-eval-run-v1",
        "label": args.label, "case_id": case["case_id"], "trial": trial, "runner": args.runner, "model": args.model,
        "language": case.get("language"), "source": case.get("source"), "case_hash": case.get("_hash"),
        "base": resolved.base, "buggy_head": resolved.buggy_head, "fix": resolved.fix,
        "started_at": started_at, "trident": provenance,
        "final_json_present": (trial_dir / "final.json").is_file(),
        "proofs_present": (trial_dir / "proofs").is_dir(),
        **record,
    }
    tmp = trial_dir / "run.json.tmp"
    tmp.write_text(json.dumps(run, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.rename(trial_dir / "run.json")
    return "done"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", required=True, help='file of case ids, a name under <cases-dir>/suites/, or "all"')
    parser.add_argument("--label", required=True)
    parser.add_argument("--trident-dir", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--runner", choices=sorted(RUNNERS), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model")
    parser.add_argument("--timeout-min", type=float, default=90)
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--force", action="store_true", help="rerun case/trials that already have run.json")
    parser.add_argument("--cases-dir", type=Path, default=C.DEFAULT_CASES_DIR)
    parser.add_argument("--work-dir", type=Path, default=C.DEFAULT_WORK_DIR)
    parser.add_argument("--fixture-dir", type=Path, help="fixture runner: <dir>/<case_id>/[<trial>/]final.json")
    parser.add_argument("--claude-bin", default="claude")
    args = parser.parse_args(argv)
    args.trident_dir = args.trident_dir.resolve()
    args.out = args.out.resolve()
    if not (args.trident_dir / "SKILL.md").is_file():
        parser.error(f"{args.trident_dir} has no SKILL.md")
    cases = C.load_cases(args.cases_dir)
    provenance = trident_provenance(args.trident_dir)
    args.out.mkdir(parents=True, exist_ok=True)
    manifest_path = args.out / "manifest.json"
    if manifest_path.is_file():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        if previous.get("trident", {}).get("tree_sha256") != provenance["tree_sha256"] and not args.force:
            print(f"warning: {args.out} was started with a different Trident tree "
                  f"({previous.get('trident', {}).get('tree_sha256', '?')[:12]}); new runs record their own provenance", file=sys.stderr)
    manifest = {
        "schema_version": "trident-eval-manifest-v1", "label": args.label, "runner": args.runner, "model": args.model,
        "trials": args.trials, "suite": args.suite, "cases_dir": str(args.cases_dir.resolve()),
        "work_dir": str(args.work_dir.resolve()), "trident": provenance, "timeout_min": args.timeout_min,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    jobs = []
    for case_id in C.read_suite(args.suite, args.cases_dir):
        case = cases.get(case_id)
        if not case:
            print(f"skip {case_id}: case file not found", file=sys.stderr)
            continue
        ok, why = C.validation_status(args.cases_dir, case)
        if not ok:
            print(f"skip {case_id}: {why}", file=sys.stderr)
            continue
        try:
            resolved = C.materialize(case, args.work_dir)
        except C.CaseError as exc:
            print(f"skip {case_id}: {exc}", file=sys.stderr)
            continue
        jobs += [(case, resolved, trial) for trial in range(1, args.trials + 1)]

    def work(job: tuple[dict[str, Any], C.Resolved, int]) -> tuple[str, int, str]:
        case, resolved, trial = job
        return case["case_id"], trial, run_one(case, resolved, trial, args, provenance)

    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        for case_id, trial, status in pool.map(work, jobs):
            print(f"{status:7} {case_id} trial {trial}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
