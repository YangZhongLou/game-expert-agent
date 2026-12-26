from __future__ import annotations

import json
from pathlib import Path

import pytest

from game_expert_agent import cli
from game_expert_agent.benchmark import compare_benchmark_reports, list_benchmark_cases, run_benchmark


def test_benchmark_reference_11_of_11_and_noop_0_of_11(tmp_path: Path) -> None:
    assert len(list_benchmark_cases()) == 11
    assert len(list_benchmark_cases(engine="threejs")) == 2

    ref = run_benchmark(executor_name="reference", output_dir=tmp_path / "out")
    assert ref["ok"] is True
    assert ref["summary"]["passed_cases"] == 11
    assert ref["summary"]["total_cases"] == 11
    assert Path(ref["report_json_path"]).is_file()
    assert Path(ref["report_md_path"]).is_file()

    noop = run_benchmark(executor_name="noop")
    assert noop["ok"] is False
    assert noop["summary"]["passed_cases"] == 0
    assert noop["summary"]["total_cases"] == 11

    cmp_res = compare_benchmark_reports(ref, noop)
    assert cmp_res["regressed"] is True
    assert len(cmp_res["regressions"]) == 11


def test_benchmark_cli_engine_filter(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["bench", "--engine", "threejs", "--executor", "reference", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["summary"]["passed_cases"] == 2
    assert data["summary"]["total_cases"] == 2


def test_benchmark_generic_native_mode_real_python() -> None:
    ref = run_benchmark(engine="generic", verify_mode="native", executor_name="reference")
    assert ref["ok"] is True
    assert ref["summary"]["passed_cases"] == 1
    assert ref["summary"]["total_cases"] == 1

    noop = run_benchmark(engine="generic", verify_mode="native", executor_name="noop")
    assert noop["ok"] is False
    assert noop["summary"]["passed_cases"] == 0
    assert noop["summary"]["total_cases"] == 1
