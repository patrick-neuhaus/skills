from __future__ import annotations

import pytest

import cases as C
import validate_case as V
from make_demo import make_demo


def test_demo_cases_are_valid_and_the_folder_is_never_overwritten(tmp_path):
    out = tmp_path / "demo"
    cases_dir = make_demo(out)
    cases = C.load_cases(cases_dir)
    assert sorted(cases) == sorted(C.read_suite("demo.txt", cases_dir))
    for case in cases.values():
        record = V.check_case(case, tmp_path / "work")
        assert record["valid"], record
    with pytest.raises(SystemExit):
        make_demo(out)
