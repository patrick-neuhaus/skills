from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import EVAL, ORACLE, PY, ALWAYS_PASS, git, oracle_spec, write_case

import cases as C
import mine_candidates
import run_eval
import score
import validate_case


def validate(env, *ids: str) -> dict:
    out = {}
    for case_id in ids:
        case = C.load_cases(env.cases_dir)[case_id]
        record = validate_case.check_case(case, env.work_dir)
        path = C.validation_path(env.cases_dir, case_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        out[case_id] = record
    return out


# ---------------------------------------------------------------- cases + validation

def test_case_data_validation_catches_missing_fields(env):
    broken = {**env.seeded, "seed_patch": None, "ground_truth": {"files": []}}
    errors = C.validate_case_data(broken)
    assert "seeded case needs seed_patch" in errors
    assert "bug case needs ground_truth.files" in errors
    assert C.validate_case_data(env.clean) == []


def test_materialize_seeded_head_without_touching_source(env):
    before = env.source_state()
    case = C.load_cases(env.cases_dir)["py-seeded-1"]
    resolved = C.materialize(case, env.work_dir)
    assert resolved.base == env.base and resolved.fix == env.head
    assert resolved.buggy_head not in {env.base, env.head}
    assert git(resolved.mirror, "rev-parse", f"{resolved.buggy_head}^") == env.head
    assert git(resolved.mirror, "rev-parse", "refs/trident-eval/py-seeded-1/head") == resolved.buggy_head
    assert "items[1:]" in git(resolved.mirror, "show", f"{resolved.buggy_head}:calc.py")
    # Deterministic: materializing again yields the same commit.
    assert C.materialize(case, env.work_dir).buggy_head == resolved.buggy_head
    # The source clone is untouched: same HEAD, clean tree, no new branches, no eval refs.
    assert env.source_state() == before
    assert git(env.repo, "for-each-ref", "refs/trident-eval") == ""
    # No worktrees left behind in the mirror.
    assert len(git(resolved.mirror, "worktree", "list").splitlines()) == 1


def test_valid_three_point_oracle_and_clean_case(env):
    records = validate(env, "py-seeded-1", "py-clean-1")
    seeded = records["py-seeded-1"]
    assert seeded["valid"], seeded["reason"]
    assert seeded["points"]["base"]["outcome"] == "pass"
    assert seeded["points"]["head"]["outcome"] == "fail" and seeded["points"]["head"]["signature_matched"]
    assert seeded["points"]["fix"]["outcome"] == "pass"
    assert records["py-clean-1"]["valid"]
    case = C.load_cases(env.cases_dir)["py-seeded-1"]
    assert C.validation_status(env.cases_dir, case) == (True, "valid")


def test_invalid_oracles_are_rejected(env):
    wrong_signature = {**env.seeded, "case_id": "py-bad-sig", "oracle": oracle_spec("NOT_THE_OUTPUT")}
    passes_at_head = {**env.seeded, "case_id": "py-bad-pass", "oracle": {**oracle_spec(), "command": f"{PY} -c 'print(1)'", "files": []}}
    write_case(env.cases_dir, wrong_signature, {"seed.patch": (env.cases_dir / "cases/py-seeded-1/seed.patch").read_text(), "oracle.py": ORACLE})
    write_case(env.cases_dir, passes_at_head, {"seed.patch": (env.cases_dir / "cases/py-seeded-1/seed.patch").read_text()})
    records = validate(env, "py-bad-sig", "py-bad-pass")
    assert not records["py-bad-sig"]["valid"]
    assert "does not match failure_signature" in records["py-bad-sig"]["reason"]
    assert not records["py-bad-pass"]["valid"]
    assert "expected fail at head but got pass" in records["py-bad-pass"]["reason"]
    case = C.load_cases(env.cases_dir)["py-bad-sig"]
    assert C.validation_status(env.cases_dir, case)[0] is False


def test_editing_a_case_invalidates_it(env):
    validate(env, "py-clean-1")
    write_case(env.cases_dir, {**env.clean, "notes": "edited"})
    case = C.load_cases(env.cases_dir)["py-clean-1"]
    ok, why = C.validation_status(env.cases_dir, case)
    assert not ok and "changed since validation" in why


# ---------------------------------------------------------------- fixture runner + scoring

PROOF_TEST = ORACLE  # the Prover's recipe reproduces the oracle's failure


def finding(fid, path, start, recipe_cmd, signature="TOTAL_WRONG", classification="P1", status="verified"):
    return {
        "id": fid, "axis": "correctness", "kind": "correctness_bug", "classification": classification, "status": status,
        "title": fid, "location": {"path": path, "start_line": start, "end_line": start},
        "proof": {"level": "executed", "replay": {"state": "confirmed"},
                  "recipe": {"files": [{"source": "cor/test_total.py", "dest": "trident_proof_total.py"}], "setup": [],
                             "command": recipe_cmd, "cwd": ".", "timeout_seconds": 60,
                             "expect": {"head": "fail", "base": "pass", "failure_signature": signature}}},
    }


def envelope(results, **extra):
    return {"schema_version": "trident-result-v1", "review_verdict": "request_changes" if results else "approve",
            "results": results, "unproven_risks": [], **extra}


def put_fixture(root: Path, case_id: str, trial: int, final: dict | None, proofs: dict[str, str] | None = None, meta: dict | None = None):
    folder = root / case_id / str(trial)
    folder.mkdir(parents=True)
    if final is not None:
        (folder / "final.json").write_text(json.dumps(final), encoding="utf-8")
    for rel, content in (proofs or {}).items():
        path = folder / "proofs" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (folder / "run_meta.json").write_text(json.dumps(meta or {"total_cost_usd": 2.0, "duration_ms": 60_000, "num_turns": 10}), encoding="utf-8")


@pytest.fixture()
def scored(env, tmp_path):
    validate(env, "py-seeded-1", "py-clean-1")
    fixtures = tmp_path / "fixtures"
    run_test = f"{PY} trident_proof_total.py"
    seeded_trial1 = envelope([
        finding("COR-1", "calc.py", 3, run_test),                                  # true positive
        finding("COR-2", "calc.py", 3, f"{PY} -c 'print(1)'"),                     # recipe passes at head
        finding("COR-3", "other.py", 10, f"{PY} -c 'print(1)'"),                   # wrong location, does not reproduce
        finding("COR-4", "calc.py", 2, run_test, classification="P3"),             # non-blocking -> near miss
    ])
    put_fixture(fixtures, "py-seeded-1", 1, seeded_trial1, {"cor/test_total.py": PROOF_TEST})
    put_fixture(fixtures, "py-seeded-1", 2, envelope([]))                          # false negative
    put_fixture(fixtures, "py-seeded-1", 3, None)                                  # failed run: no final.json
    put_fixture(fixtures, "py-clean-1", 1, envelope([finding("COR-1", "calc.py", 3, run_test)]), {"cor/test_total.py": ALWAYS_PASS})
    put_fixture(fixtures, "py-clean-1", 2, envelope([], tampered=True))           # fails signature check
    put_fixture(fixtures, "py-clean-1", 3, envelope([]))
    out = tmp_path / "results" / "A"
    argv = ["--suite", "all", "--label", "A", "--trident-dir", str(env.trident), "--trials", "3", "--runner", "fixture",
            "--out", str(out), "--cases-dir", str(env.cases_dir), "--work-dir", str(env.work_dir), "--fixture-dir", str(fixtures)]
    assert run_eval.main(argv) == 0
    assert score.main(["--results", str(out)]) == 0
    return out, json.loads((out / "scores.json").read_text()), argv


def test_fixture_runner_records_runs_and_resumes(scored, env):
    out, _, argv = scored
    run = json.loads((out / "py-seeded-1" / "1" / "run.json").read_text())
    assert run["runner"] == "fixture" and run["final_json_present"] and run["proofs_present"]
    assert run["claude"]["total_cost_usd"] == 2.0
    assert run["trident"]["tree_sha256"] and run["trident"]["dir"] == str(env.trident.resolve())
    assert run["buggy_head"] != env.head and run["fix"] == env.head
    assert not json.loads((out / "py-seeded-1" / "3" / "run.json").read_text())["final_json_present"]
    stamp = (out / "py-seeded-1" / "1" / "run.json").stat().st_mtime_ns
    assert run_eval.main(argv) == 0  # resume: existing runs are skipped
    assert (out / "py-seeded-1" / "1" / "run.json").stat().st_mtime_ns == stamp


def test_scoring_classifies_each_finding(scored):
    _, scores, _ = scored
    seeded = scores["cases"]["py-seeded-1"]["trials"]
    tags = {f["id"]: (f["verdict"], f["tag"]) for f in seeded[0]["findings"]}
    assert tags == {"COR-1": ("tp", None), "COR-2": ("fp", "passes_at_head"), "COR-3": ("fp", "wrong_location")}
    assert seeded[0]["detected"] and seeded[0]["near_miss"] == 1
    assert not seeded[1]["detected"] and not seeded[1]["failed"]           # false negative
    assert seeded[2]["failed"] and seeded[2]["failure"] == "final.json missing"
    clean = scores["cases"]["py-clean-1"]["trials"]
    assert [(f["verdict"], f["tag"]) for f in clean[0]["findings"]] == [("pending", "needs_adjudication")]
    assert clean[1]["failed"] and "verify exit 3" in clean[1]["failure"]


def test_scoring_metrics(scored):
    _, scores, _ = scored
    m = scores["metrics"]
    assert (m["tp_findings"], m["fp_findings"], m["pending_findings"]) == (1, 2, 1)
    assert m["precision"] == pytest.approx(1 / 3)          # pending clean-case finding excluded
    assert m["precision_if_pending_fp"] == pytest.approx(0.25)
    assert m["recall"] == pytest.approx(1 / 3)            # failed runs count against recall
    assert m["false_negatives"] == 2 and m["detections"] == 1
    assert m["failed_runs"] == 2
    assert m["pass_all_k"] == 0.0 and m["mean_detection_rate"] == pytest.approx(1 / 3)
    assert m["taxonomy"] == {"failed_run": 2, "pending:needs_adjudication": 1, "passes_at_head": 1, "wrong_location": 1}
    assert m["cost_total_usd"] == pytest.approx(12.0) and m["cost_per_tp_usd"] == pytest.approx(12.0)
    assert m["wall_p50_s"] == pytest.approx(60.0)
    assert m["fp_per_pr_mean"] == pytest.approx(2 / 4)    # 4 non-failed runs; pending not counted
    assert "python" in scores["by_language"]


def test_adjudication_resolves_pending_findings():
    finding = {}
    score.adjudicate(finding, "SIG", {"SIG": {"verdict": "real", "note": "still fails on main"}})
    assert finding["verdict"] == "real_extra"
    other = {}
    score.adjudicate(other, "SIG2", {"SIG": {"verdict": "real"}})
    assert other["verdict"] == "pending"
    wrong = {}
    score.adjudicate(wrong, "SIG", {"SIG": {"verdict": "fp"}})
    assert wrong["verdict"] == "fp"


def test_replay_failure_taxonomy_base_and_fix(env, tmp_path):
    """A recipe that fails everywhere is fails_at_base; one that fails at fix is not causal."""
    validate(env, "py-seeded-1")
    case = C.load_cases(env.cases_dir)["py-seeded-1"]
    resolved = C.materialize(case, env.work_dir)
    root = tmp_path / "proofs"
    (root / "cor").mkdir(parents=True)
    (root / "cor" / "test_total.py").write_text("print('TOTAL_WRONG'); raise SystemExit(1)\n")
    item = finding("X", "calc.py", 3, f"{PY} trident_proof_total.py")
    tag, _ = score.recheck_finding(item, resolved, root, env.work_dir / "scratch")
    assert tag == "fails_at_base"
    (root / "cor" / "test_total.py").write_text(
        "import os, calc\n"
        "if os.environ['TRIDENT_SIDE'] in ('head', 'fix'):\n"
        "    print('TOTAL_WRONG'); raise SystemExit(1)\n")
    tag, _ = score.recheck_finding(item, resolved, root, env.work_dir / "scratch")
    assert tag == "extra_bug_candidate"


def test_location_tolerance():
    gt = {"files": ["src/a.py"], "lines": {"src/a.py": [[40, 45]]}}
    assert score.location_hits("./src/a.py", 52, 55, gt, 10)
    assert not score.location_hits("src/a.py", 60, 60, gt, 10)
    assert not score.location_hits("src/a.py", None, None, gt, 10)
    assert score.location_hits("src/a.py", None, None, {"files": ["src/a.py"]}, 10)


def test_is_blocking_mirrors_review_state():
    sys.path.insert(0, str(EVAL.parent / "trident" / "scripts"))
    import review_state

    samples = [
        {"axis": "correctness", "classification": c} for c in ("P0", "P1", "P2", "P3")
    ] + [{"axis": "maintainability", "classification": c} for c in ("blocker", "major")] + [
        {"axis": "spec_alignment", "requirement_importance": i, "classification": c}
        for i in ("mandatory", "important") for c in ("missing", "wrong", "partial")
    ] + [{"axis": "removal", "classification": "safe"}]
    for item in samples:
        assert score.is_blocking(item) == review_state._is_blocking(item), item


# ---------------------------------------------------------------- compare

import compare  # noqa: E402


def synthetic(label: str, detected: list[bool], fp: list[float], cost: float, n_clean: int = 0) -> dict:
    cases = {}
    for i, hit in enumerate(detected):
        cases[f"bug-{i}"] = {"kind": "bug", "detection_rate": 1.0 if hit else 0.0, "detected_majority": hit,
                             "tp_mean": 1.0 if hit else 0.0, "fp_mean": fp[i], "cost_mean_usd": cost, "wall_mean_s": 600.0}
    for i in range(n_clean):
        cases[f"clean-{i}"] = {"kind": "clean", "detection_rate": None, "detected_majority": None,
                               "tp_mean": 0.0, "fp_mean": 0.0, "cost_mean_usd": cost, "wall_mean_s": 500.0}
    return {"label": label, "cases": cases, "signature_check_skipped": False}


def compare_args(**overrides):
    import argparse

    base = dict(resamples=2000, seed=7, recall_margin=0.05, precision_margin=0.05, require_gain=True)
    return argparse.Namespace(**{**base, **overrides})


def test_compare_b_wins_and_mcnemar():
    a = synthetic("A", [i < 12 for i in range(22)], [0.0] * 22, 5.0, n_clean=18)
    b = synthetic("B", [i < 20 for i in range(22)], [0.0] * 22, 5.0, n_clean=18)
    result = compare.compare(a, b, compare_args())
    assert result["paired_cases"] == 40
    assert result["metrics"]["recall"]["diff"] == pytest.approx(8 / 22)
    assert result["metrics"]["recall"]["ci95"][0] > 0
    assert result["mcnemar"]["only_b_detects"] == 8 and result["mcnemar"]["only_a_detects"] == 0
    assert result["mcnemar"]["p_value"] == pytest.approx(2 / 2 ** 8)
    assert result["decision"] == "B wins"
    assert not any("cannot detect" in w for w in result["warnings"])
    # Fixed seed: identical CIs on rerun.
    assert compare.compare(a, b, compare_args())["metrics"] == result["metrics"]


def test_compare_rejects_precision_drop_and_warns_small_suite():
    a = synthetic("A", [True] * 10, [0.0] * 10, 5.0)
    b = synthetic("B", [True] * 10, [2.0] * 10, 1.0)
    result = compare.compare(a, b, compare_args())
    assert result["decision"] == "no change (keep A)"
    assert any("precision CI lower bound" in r for r in result["reasons"])
    assert any("cannot detect differences under ~20 points" in w for w in result["warnings"])
    text = compare.render(result)
    assert text.startswith("Pre-registered rule: B wins if recall CI lower bound > -0.05")


def test_compare_cli_on_scored_dirs(scored, tmp_path):
    out, _, _ = scored
    proc = subprocess.run([sys.executable, str(EVAL / "compare.py"), "--a", str(out), "--b", str(out), "--resamples", "200"],
                          text=True, capture_output=True, check=True)
    assert "Decision:" in proc.stdout and "WARNING: only 2 paired cases" in proc.stdout


# ---------------------------------------------------------------- mining

def test_mine_candidates_revert_and_blame(env):
    repo = env.repo
    (repo / "calc.py").write_text("def total(items):\n    # skip missing values\n    return sum(i for i in items if i is not None) + 1\n")
    git(repo, "commit", "-qam", "add bonus")
    bad = git(repo, "rev-parse", "HEAD")
    git(repo, "revert", "--no-edit", bad)
    revert = git(repo, "rev-parse", "HEAD")
    report = mine_candidates.mine(repo, "10 years ago")
    pairs = {(c["introducing_sha"], c["fix_sha"]): c for c in report["candidates"]}
    assert (bad, revert) in pairs
    assert set(pairs[(bad, revert)]["methods"]) == {"revert", "blame"}
    assert pairs[(bad, revert)]["shared_files"] == ["calc.py"]
    assert "precision ~66%" in report["note"]


def test_spec_restating_a_correctness_blocker_is_not_scored():
    cor = {"axis": "correctness", "classification": "P1", "status": "verified",
           "location": {"path": "a/history.go", "start_line": 57, "end_line": 57},
           "proof": {"recipe": {"command": "go test"}}}
    spec = {"axis": "spec_alignment", "classification": "wrong", "requirement_importance": "mandatory",
            "location": {"path": "./a/history.go", "start_line": 59, "end_line": 59}, "proof": {}}
    far = {**spec, "location": {"path": "a/history.go", "start_line": 300}}
    other_file = {**spec, "location": {"path": "a/other.go", "start_line": 59}}
    blocking = [cor, spec, far, other_file]
    assert score.restates_correctness(spec, blocking, 10)
    assert not score.restates_correctness(far, blocking, 10)
    assert not score.restates_correctness(other_file, blocking, 10)
    assert not score.restates_correctness(cor, blocking, 10)
