from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from game_expert_agent import cli
from game_expert_agent.improve import analyze_run_traces
from game_expert_agent.improve_watch import McpWatchers
from game_expert_agent.quality import quality_report, record_quality_event
from game_expert_agent.trace import extract_result_meta, record_run_trace, record_usage_event


def test_weekly_quality_follows_decisions_not_scans_or_repeated_feedback(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    project = str(tmp_path)
    with patch("game_expert_agent.quality.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 27, 23, 50)
        record_quality_event(project, "old", "start", "request")
        record_quality_event(project, "old", "delivered", "rev1", 1)
        record_quality_event(project, "old", "rework", "reject", 1, ["null-check"])
        for root in (project, str(other)):
            record_quality_event(root, "new", "start", "request")
            record_quality_event(root, "new", "delivered", "rev1", 1)
        clock.now.return_value = datetime(2026, 12, 28, 0, 0)
        record_quality_event(project, "old", "delivered", "rev2", 2)
        record_quality_event(project, "old", "accepted", "passed", 2)
        clock.now.return_value = datetime(2026, 12, 28, 0, 1)
        for root in (project, str(other)):
            record_quality_event(root, "new", "rework", "negative", 1, ["null-check"])
        duplicate = record_quality_event(project, "new", "rework", "negative", 1, ["null-check"])
        assert duplicate["duplicate"]
        record_quality_event(project, "new", "rework", "supplement", 1, ["null-check", "leak"])
        record_quality_event(project, "new", "delivered", "rev2", 2)
        record_quality_event(project, "new", "rework", "negative2", 2, ["leak"])
        record_quality_event(project, "clean", "start", "request")
        record_quality_event(project, "clean", "delivered", "rev1", 1)
        record_quality_event(project, "clean", "accepted", "accepted", 1)

    report = quality_report("2027-01-03")
    assert report["previous"]["first_decided"] == 1
    assert report["previous"]["first_pass_rate"] == 0
    assert report["previous"]["rework_rounds"] == 1
    week = report["week"]
    assert week["from"] == "2026-12-28"
    assert week["first_pass_rate"] == 1 / 3
    assert week["rework_rounds"] == 3 and week["reworked_tasks"] == 2
    assert week["pending_fix"] == 2 and week["pending"] == 0
    assert week["recurring_issues"] == {"null-check": 1}
    assert week["recurrence_rate"] == 1 / 3
    assert quality_report("2026-12-28", project)["week"]["first_pass_rate"] == 0.5


def test_issue_aliases_are_canonical_across_hosts_and_historical_reports(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "old", "start", "request")
    record_quality_event(project, "old", "delivered", "v1", 1)
    record_quality_event(project, "old", "rework", "return", 1, ["boundary_error"])
    record_quality_event(project, "old", "delivered", "v2", 2)
    record_quality_event(project, "old", "accepted", "ok", 2)
    ledger = next((tmp_path / "quality").glob("*-old.json"))
    legacy = ledger.read_text(encoding="utf-8").replace("boundary_error", "boundary_bug")
    ledger.write_text(legacy, encoding="utf-8")
    retry = record_quality_event(project, "old", "rework", "return", 1, ["off-by-one"])
    assert retry["duplicate"]

    record_quality_event(project, "new", "start", "next")
    record_quality_event(project, "new", "delivered", "v1", 1)
    for host, code in zip(("alpha", "beta", "gamma", "delta"),
                          ("boundary_error", "boundary_bug", "off-by-one", "BOUNDARY-ERROR")):
        result = record_quality_event(project, "new", "rework", host, 1, [code, "boundary_bug"], host=host)
        assert result["issues"] == ["boundary_error"]
    report = quality_report("current")
    assert "boundary_error" in report["issue_codes"] and "boundary_bug" not in report["issue_codes"]
    assert report["week"]["issue_counts"] == {"boundary_error": 2}
    assert report["week"]["recurring_issues"] == {"boundary_error": 1}
    assert report["week"]["rework_rounds"] == 2
    assert ledger.read_text(encoding="utf-8") == legacy


def test_unknown_issue_is_not_merged_into_an_unrelated_category(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "work", "start", "request")
    record_quality_event(project, "work", "delivered", "v1", 1)
    result = record_quality_event(project, "work", "rework", "bug", 1, ["inventory-boundary", "layout_bug"])
    assert result["issues"] == ["inventory-boundary", "layout"]


def test_quality_sandbox_never_falls_back_to_personal_statistics(tmp_path: Path) -> None:
    project = tmp_path / "sample"
    sandbox = project / ".game-agent" / "quality-sandbox"
    sandbox.mkdir(parents=True)
    (project / "project.godot").touch()
    watchers = McpWatchers()
    watchers.observe(str(project))
    assert not watchers.threads
    record_quality_event(str(project), "work", "start", "request")
    assert len(list(sandbox.glob("*.json"))) == 1
    assert quality_report("current", str(project))["week"]["started"] == 1
    assert quality_report("current")["week"]["started"] == 0
    assert record_usage_event(source="mcp", action="game_qa_scan", project_path=project, ok=True) is None
    assert not Path(os.environ["GAME_AGENT_USAGE_LOG"]).exists()
    (project / ".game-agent/auto-improve.disabled").touch()
    with pytest.raises(ValueError):
        record_quality_event(str(project), "work", "delivered", "revision", 1)


def test_bound_test_project_keeps_workspace_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "code"
    (root / ".game-agent/quality-sandbox").mkdir(parents=True)
    outside = tmp_path / "private"
    (outside / "quality").mkdir(parents=True)
    monkeypatch.setenv("GAME_AGENT_QUALITY_TEST_PROJECT", str(root))
    monkeypatch.setenv("GAME_AGENT_USAGE_LOG", str(outside / "usage.jsonl"))
    with pytest.raises(ValueError):
        record_quality_event(str(tmp_path), "wrong", "start", "case")
    record_quality_event(str(root), "work", "start", "case", next_delivery=1)
    assert quality_report("current", str(root))["week"]["started"] == 1
    assert not any(file.is_file() for file in root.rglob("*"))
    assert len(list((outside / "quality").glob("*.json"))) == 1
    monkeypatch.delenv("GAME_AGENT_USAGE_LOG")
    with pytest.raises(ValueError):
        record_quality_event(str(root), "work", "accepted", "done", 1)


def test_nonstandard_short_id_has_a_stable_private_receipt(tmp_path: Path) -> None:
    project = str(tmp_path)
    raw = "Task.QA-67"
    task = record_quality_event(project, raw, "start", "one", host="a")["task_id"]
    assert task.startswith("auto-")
    assert record_quality_event(project, raw, "start", "one", host="a")["duplicate"]
    assert record_quality_event(project, raw, "delivered", "two", 1, host="a")["task_id"] == task
    record_quality_event(project, task, "accepted", "three", 1, host="b")
    assert record_quality_event(project, "task-qa-67", "start", "another")["task_id"] == "task-qa-67"
    for bad in ("", ".", "../task", "abc/123", "abc\\def", "two words", "一句原话", "x" * 65):
        with pytest.raises(ValueError, match="task_id"):
            record_quality_event(project, bad, "start", "one")
    files = list((tmp_path / "quality").glob("*.json"))
    assert len(files) == 2 and all(raw not in f.name + f.read_text(encoding="utf-8") for f in files)
    assert quality_report("current", project)["week"]["first_passed"] == 1


def test_same_turn_delivery_is_atomic_and_idempotent(tmp_path: Path) -> None:
    project = str(tmp_path)
    start = record_quality_event(project, "work", "start", "first", next_delivery=1)
    assert start["events"] == ["start", "delivered"] and start["current_delivery"] == 1
    ledger = next((tmp_path / "quality").glob("*.json"))
    original = ledger.read_bytes()
    for event, delivery, next_delivery in (("rework", 1, 3), ("change", 0, 1), ("accepted", 1, 2)):
        with pytest.raises(ValueError):
            record_quality_event(project, "work", event, "bad", delivery, next_delivery=next_delivery)
    with pytest.raises(ValueError):
        record_quality_event(project, "work", "rework", "guess", 1, basis="inferred", next_delivery=2)
    with patch("game_expert_agent.quality.atomic_write_text", side_effect=OSError("busy")):
        with pytest.raises(OSError):
            record_quality_event(project, "work", "rework", "fix", 1, next_delivery=2)
    assert ledger.read_bytes() == original
    result = record_quality_event(project, "work", "rework", "fix", 1, ["off-by-one"], next_delivery=2)
    assert result["events"] == ["rework", "delivered"] and result["state"] == "delivered"
    assert result["current_delivery"] == 2
    record_quality_event(project, "work", "accepted", "verified", 2)
    again = record_quality_event(project, "work", "rework", "fix", 1, ["boundary_error"], next_delivery=2)
    assert again["duplicate"] and again["state"] == "accepted"
    assert len(json.loads(ledger.read_bytes())) == 5
    assert quality_report("current", project)["week"]["rework_rounds"] == 1


def test_pair_cannot_deliver_a_stale_event_or_invent_a_receipt(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "work", "start", "first")
    record_quality_event(project, "work", "change", "second")
    with pytest.raises(ValueError):
        record_quality_event(project, "work", "start", "first", next_delivery=1)
    with patch("game_expert_agent.quality.atomic_write_text"):
        with pytest.raises(OSError, match="回读"):
            record_quality_event(project, "work", "change", "second", next_delivery=1)
    assert quality_report("current", project)["open_tasks"][0]["delivery"] == 0
    assert record_quality_event(project, "work", "change", "second", next_delivery=1)["recorded"]


def test_direction_rounds_are_separate_from_acceptance_and_changes(tmp_path: Path) -> None:
    project = str(tmp_path)
    for name in ("first", "second", "third"):
        record_quality_event(project, name, "start", name)
    record_quality_event(project, "first", "redirect", "misunderstood", direction_round=1)
    extra = record_quality_event(project, "first", "redirect", "same-direction", direction_round=1)
    assert extra["duplicate"]
    record_quality_event(project, "first", "redirect", "wrong-again", direction_round=2)
    record_quality_event(project, "first", "delivered", "version", 1)
    with pytest.raises(ValueError):
        record_quality_event(project, "first", "redirect", "after", 1, direction_round=3)
    record_quality_event(project, "first", "accepted", "pass", 1)
    record_quality_event(project, "second", "change", "scope")
    week = quality_report("current")["week"]
    assert week["direction_rounds"] == 2 and week["redirected_tasks"] == 1
    assert week["active_tasks"] == 3 and week["direction_rate"] == 1 / 3
    assert week["rework_rounds"] == 0 and week["first_pass_rate"] == 1


def test_misunderstanding_intervention_and_autonomous_first_pass(tmp_path: Path) -> None:
    project = str(tmp_path)
    for name in ("clear", "wrong", "rescue", "fix", "changed", "manual"):
        record_quality_event(project, name, "start", name)
    record_quality_event(project, "wrong", "redirect", "redirect1", direction_round=1, cause="misunderstanding")
    record_quality_event(project, "wrong", "redirect", "redirect2", direction_round=2, cause="misunderstanding")
    record_quality_event(project, "rescue", "intervene", "stop", cause="execution")
    record_quality_event(project, "rescue", "intervene", "guide", cause="execution")
    record_quality_event(project, "changed", "change", "scope")
    record_quality_event(project, "manual", "takeover", "take-over")
    for task in ("clear", "wrong", "rescue", "changed", "fix"):
        record_quality_event(project, task, "delivered", "v1", 1)
        if task == "fix":
            record_quality_event(project, task, "rework", "negative", 1, cause="misunderstanding")
            continue
        record_quality_event(project, task, "accepted", "yes", 1)

    week = quality_report("current")["week"]
    assert week["misunderstood_tasks"] == 2 and week["misunderstanding_rate"] == 2 / 6
    assert week["intervened_tasks"] == 3 and week["intervention_rate"] == 3 / 6
    assert week["autonomous_first_passed"] == 1 and week["autonomous_first_pass_rate"] == 1 / 4
    assert week["first_pass_rate"] == 3 / 4 and week["excluded_changes"] == 1
    assert week["acceptance_coverage"] == 1
    assert week["direction_rounds"] == 2 and week["rework_rounds"] == 1


def test_context_inference_never_closes_a_task_or_overrides_explicit_evidence(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "work", "start", "request", host="first")
    record_quality_event(project, "work", "delivered", "commit", 1, host="first")
    record_quality_event(project, "work", "accepted", "implicit", 1, host="second", basis="inferred")
    report = quality_report("current", project)
    assert report["week"]["autonomous_first_pass_rate"] is None
    assert report["week"]["acceptance_coverage"] == 0
    assert report["week"]["pending_inferred"] == 1
    assert report["including_inferred"]["week"]["autonomous_first_pass_rate"] == 1
    assert report["open_tasks"][0]["state"] == "delivered"
    record_quality_event(project, "work", "rework", "maybe", 1, basis="inferred")
    conflict = quality_report("current", project)
    assert conflict["including_inferred"]["week"]["first_decided"] == 0
    assert conflict["week"]["pending_uncertain"] == 1
    assert conflict["open_tasks"][0]["pending_feedback"] == "uncertain"
    record_quality_event(project, "work", "rework", "confirmed", 1, host="third", cause="execution")
    record_quality_event(project, "work", "delivered", "v2", 2, host="third")
    record_quality_event(project, "work", "accepted", "accepted", 2, host="fourth")
    report = quality_report("current", project)
    assert not report["open_tasks"]
    assert report["week"]["pending_inferred"] == report["week"]["pending_uncertain"] == 0
    assert report["including_inferred"]["week"]["first_pass_rate"] == 0
    assert report["including_inferred"]["week"]["rework_rounds"] == 1
    assert report["week"]["first_pass_rate"] == 0 and report["week"]["rework_rounds"] == 1
    assert report["week"]["cross_host_tasks"] == 1


def test_uncertain_requires_result_evidence_and_never_masks_a_later_decision(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "work", "start", "draft", next_delivery=1)
    path = next((tmp_path / "quality").glob("*-work.json"))
    original = path.read_bytes()
    for signal in ("", "question", "free text"):
        with pytest.raises(ValueError, match="feedback_signal"):
            record_quality_event(project, "work", "uncertain", "prompt", 1, feedback_signal=signal)
    assert path.read_bytes() == original
    assert quality_report("current", project)["week"]["pending_uncertain"] == 0
    for signal in ("partial_result", "conflicting_results"):
        receipt = record_quality_event(project, "work", "uncertain", signal, 1, feedback_signal=signal)
        assert receipt["recorded"] and receipt["feedback_signal"] == signal
        assert record_quality_event(project, "work", "uncertain", signal, 1, feedback_signal=signal)["duplicate"]
    with pytest.raises(ValueError, match="冲突"):
        record_quality_event(project, "work", "uncertain", "partial_result", 1, feedback_signal="conflicting_results")
    with pytest.raises(ValueError, match="feedback_signal"):
        record_quality_event(project, "work", "accepted", "done", 1, feedback_signal="partial_result")
    week = quality_report("current", project)["week"]
    assert week["pending_uncertain"] == 1 and week["first_decided"] == 0
    record_quality_event(project, "work", "rework", "wrong", 1, ["boundary_error"], next_delivery=2)
    record_quality_event(project, "work", "accepted", "ok", 2)
    week = quality_report("current", project)["week"]
    assert week["pending_uncertain"] == 0 and week["first_decided"] == 1 and week["rework_rounds"] == 1


def test_pending_and_inferred_rework_keep_first_delivery_boundary(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "work", "start", "request")
    record_quality_event(project, "work", "delivered", "v1", 1)
    record_quality_event(project, "work", "rework", "context", 1, basis="inferred")
    record_quality_event(project, "work", "delivered", "v2", 2)
    record_quality_event(project, "work", "accepted", "confirmed", 2)
    record_quality_event(project, "no-answer", "start", "new")
    record_quality_event(project, "no-answer", "delivered", "draft", 1)
    record_quality_event(project, "no-answer", "uncertain", "mixed", 1, feedback_signal="partial_result")
    legacy = next((tmp_path / "quality").glob("*-no-answer.json"))
    events = json.loads(legacy.read_bytes())
    del events[-1]["feedback_signal"]
    legacy.write_text(json.dumps(events), encoding="utf-8")
    report = quality_report("current", project)
    assert report["unreadable_tasks"] == 0 and json.loads(legacy.read_bytes()) == events
    assert report["week"]["first_decided"] == report["week"]["rework_rounds"] == 0
    assert report["including_inferred"]["week"]["first_pass_rate"] == 0
    assert report["including_inferred"]["week"]["rework_rounds"] == 1
    assert report["open_tasks"][0]["pending_feedback"] == "uncertain"
    with pytest.raises(ValueError):
        record_quality_event(project, "no-answer", "change", "bad", 1, cause="misunderstanding")
    with pytest.raises(ValueError):
        record_quality_event(project, "no-answer", "takeover", "bad", 1, basis="inferred")


def test_week_boundary_preserves_prior_intervention_and_ungraded_history(tmp_path: Path) -> None:
    project = str(tmp_path)
    with patch("game_expert_agent.quality.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 27, 23, 0)
        record_quality_event(project, "old", "start", "request")
        record_quality_event(project, "old", "intervene", "rescue", cause="execution")
        record_quality_event(project, "old", "delivered", "v1", 1)
        record_quality_event(project, "old", "rework", "maybe", 1, basis="inferred")
        clock.now.return_value = datetime(2026, 12, 28, 0, 1)
        record_quality_event(project, "old", "accepted", "verified", 1)
    report = quality_report("2026-12-29")
    assert report["previous"]["first_decided"] == 0
    assert report["including_inferred"]["previous"]["first_pass_rate"] == 0
    assert report["week"]["first_pass_rate"] == 1
    assert report["week"]["autonomous_first_pass_rate"] == 0
    assert report["week"]["intervention_rate"] is None and report["week"]["misunderstanding_rate"] is None
    assert report["week"]["acceptance_coverage"] is None


def test_missing_evidence_changes_and_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = str(tmp_path)
    assert quality_report()["week"]["first_pass_rate"] is None
    for task in ("pending", "changed", "takeover", "abandoned"):
        record_quality_event(project, task, "start", "request")
        record_quality_event(project, task, "delivered", "rev1", 1)
    record_quality_event(project, "takeover", "takeover", "human", 1)
    record_quality_event(project, "abandoned", "abandoned", "cancel", 1)
    record_quality_event(project, "changed", "change", "new-scope", 1)
    record_quality_event(project, "changed", "delivered", "rev2", 2)
    record_quality_event(project, "changed", "accepted", "pass", 2)
    week = quality_report("current")["week"]
    assert week["first_pass_rate"] is None and week["recurrence_rate"] is None
    assert week["excluded_changes"] == week["takeover"] == week["abandoned"] == week["pending"] == 1
    for invalid in ("new", "../bad"):
        with pytest.raises(ValueError):
            record_quality_event(project, invalid, "accepted", "pass", 1)
    with pytest.raises(ValueError):
        record_quality_event(project, "pending", "accepted", "stale", 2)
    monkeypatch.setenv("GAME_AGENT_AUTO_IMPROVE", "0")
    with pytest.raises(ValueError):
        record_quality_event(project, "disabled", "start", "request")


def test_repeated_scans_and_legacy_signals_do_not_create_a_recurrence(tmp_path: Path) -> None:
    record_run_trace(tmp_path, run_id="one", task="fix", outcome="failed", stage="qa",
                     error_codes=["CS0103", "cs0103"], qa_rules=["runtime-using-unityeditor"])
    for line in range(10):
        finding = {"rule": "runtime-using-unityeditor", "file": "src/Private.cs", "line": line, "severity": "error"}
        for action in ("qa-scan", "game_qa_scan"):
            if action == "game_qa_scan":
                finding["file"] = str(tmp_path / "src/Private.cs")
            meta = extract_result_meta(action, {"findings": [finding]}, tmp_path)
            record_usage_event(source="cli", action=action, project_path=tmp_path, ok=False, meta=meta)
        record_usage_event(source="mcp", action="game_diagnose_log", project_path=tmp_path,
                           ok=False, meta={"error_codes": ["CS0103"]})
    analysis = analyze_run_traces(tmp_path)
    assert not analysis["recurring_qa_rules"] and not analysis["recurring_errors"]
    assert "Private.cs" not in Path(os.environ["GAME_AGENT_USAGE_LOG"]).read_text(encoding="utf-8")
    assert quality_report("current")["week"]["rework_rounds"] == 0


def test_unreadable_task_and_missing_classification_are_visible(tmp_path: Path) -> None:
    project = str(tmp_path)
    record_quality_event(project, "first", "start", "request")
    record_quality_event(project, "first", "delivered", "version", 1)
    record_quality_event(project, "first", "rework", "user", 1)
    record_quality_event(project, "second", "start", "other-request")
    path = next((tmp_path / "quality").glob("*-second.json"))
    events = json.loads(path.read_text(encoding="utf-8"))
    events[0]["issues"] = [{}]
    path.write_text(json.dumps(events), encoding="utf-8")
    report = quality_report("current", project)
    assert report["open_tasks"] == [{"task_id": "first", "state": "rework", "delivery": 1, "direction_round": 0}]
    assert report["unreadable_tasks"] == 1
    assert report["week"]["uncategorized_rounds"] == 1
    assert report["week"]["recurrence_rate"] is None
    (tmp_path / ".game-agent").mkdir()
    (tmp_path / ".game-agent/auto-improve.disabled").touch()
    with pytest.raises(ValueError):
        record_quality_event(project, "third", "start", "request")


def test_cli_and_mcp_share_structured_history(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["quality-record", str(tmp_path), "demo", "start", "--evidence", "private-ref", "--host", "first"]) == 0
    assert cli.main(["quality-record", str(tmp_path), "demo", "redirect", "--evidence", "correction",
                     "--direction-round", "1", "--cause", "misunderstanding", "--host", "second"]) == 0
    assert "private-ref" not in capsys.readouterr().out
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "game_expert_agent", "mcp-serve"], cwd=tmp_path,
        env={key: os.environ[key] for key in ("GAME_AGENT_USAGE_LOG", "GAME_AGENT_SHARED_DIR", "GAME_AGENT_ENGINES_DIR")},
    )

    async def exercise() -> None:
        async with Client(params) as client:
            for event in ("delivered", "accepted"):
                args = {"project_path": str(tmp_path), "task_id": "demo", "event": event,
                        "evidence_id": event, "delivery": 1, "host": "third"}
                if event == "accepted":
                    args.update(basis="inferred", host="fourth")
                assert (await client.call_tool("game_quality_event", args)).structured_content["recorded"]
            result = await client.call_tool("game_quality_report", {"week": "current"})
            assert result.structured_content["week"]["first_pass_rate"] is None
            assert result.structured_content["week"]["misunderstanding_rate"] == 1
            assert result.structured_content["including_inferred"]["week"]["first_pass_rate"] == 1
            assert result.structured_content["including_inferred"]["week"]["autonomous_first_pass_rate"] == 0
            assert result.structured_content["week"]["cross_host_tasks"] == 1
            args = {"project_path": str(tmp_path), "task_id": "mcp-pair", "event": "start",
                    "delivery": 1, "next_delivery": 1, "evidence_id": "v1"}
            receipt = (await client.call_tool("game_quality_event", args)).structured_content
            assert receipt["events"] == ["start", "delivered"] and receipt["delivery"] == 0
            feedback = dict(args, event="uncertain", evidence_id="feedback", next_delivery=0)
            denied = await client.call_tool("game_quality_event", feedback)
            assert denied.is_error and "feedback_signal" in denied.content[0].text
            feedback["feedback_signal"] = "conflicting_results"
            assert (await client.call_tool("game_quality_event", feedback)).structured_content["recorded"]
            args.update(event="rework", next_delivery=2, evidence_id="v2")
            missing = await client.call_tool("game_quality_event", args)
            assert missing.is_error and "issues" in missing.content[0].text
            args.update(issues=["boundary_bug"], delivery=2)
            wrong = await client.call_tool("game_quality_event", args)
            assert wrong.is_error and "next_delivery" in wrong.content[0].text
            args.update(delivery=1)
            fixed = (await client.call_tool("game_quality_event", args)).structured_content
            assert fixed["issues"] == ["boundary_error"] and fixed["current_delivery"] == 2
            args.update(issues=[], delivery=2, next_delivery=3, evidence_id="v3")
            assert (await client.call_tool("game_quality_event", args)).structured_content["recorded"]

    asyncio.run(exercise())
    assert cli.main(["quality-record", str(tmp_path), "demo", "accepted", "--delivery", "1",
                     "--evidence", "verified", "--host", "fourth"]) == 0
    capsys.readouterr()
    assert cli.main(["quality-report", "--week", "current"]) == 0
    week = json.loads(capsys.readouterr().out)["week"]
    assert week["first_decided"] == 2 and week["first_passed"] == 1
    assert week["rework_rounds"] == 2 and week["issue_counts"] == {"boundary_error": 1}
    assert all("private-ref" not in file.read_text(encoding="utf-8") for file in (tmp_path / "quality").glob("*.json"))
    assert cli.main(["quality-record", str(tmp_path), "paired", "start", "--evidence", "cli",
                     "--next-delivery", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["current_delivery"] == 1
    pending = ["quality-record", str(tmp_path), "paired", "uncertain", "--delivery", "1", "--evidence", "partial"]
    assert cli.main(pending) == 2
    assert cli.main([*pending, "--feedback-signal", "partial_result"]) == 0
    assert json.loads(capsys.readouterr().out)["feedback_signal"] == "partial_result"
