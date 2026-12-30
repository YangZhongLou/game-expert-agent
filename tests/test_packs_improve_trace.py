from __future__ import annotations

import json
from pathlib import Path

from game_expert_agent.improve import (
    analyze_run_traces,
    author_skill_or_rule,
    auto_evolve_from_traces,
    classify_reusability,
    rollback_skill_or_rule,
)
from game_expert_agent.packs import load_knowledge_packs, select_pack_names
from game_expert_agent.trace import (
    append_run_event,
    extract_result_meta,
    load_run_events,
    record_run_trace,
    record_usage_event,
    summarize_usage,
)


def test_select_and_filter_shared_packs_by_engine(tmp_path: Path) -> None:
    proj = tmp_path / "ThreeProj"
    proj.mkdir()
    (proj / "package.json").write_text(
        json.dumps({"dependencies": {"three": "0.170.0", "@react-three/fiber": "8.17.0"}}),
        encoding="utf-8",
    )
    shared = tmp_path / "shared"

    assert select_pack_names({"engine": "threejs", "stack": {"wrappers": ["react-three-fiber"]}}) == [
        "common/core",
        "threejs/core",
        "threejs/r3f",
    ]
    assert select_pack_names({"engine": "unreal", "stack": {}}) == ["common/core", "unreal/core"]

    # 写入一条仅限 unity 的公共规则与一条 common 规则
    r_u = author_skill_or_rule(
        proj,
        kind="rule",
        name="unity-only-tip",
        description="Unity 专用",
        content="- 避免每帧 GC。",
        scope="shared",
        engine="unity",
        shared_dir=shared,
    )
    r_c = author_skill_or_rule(
        proj,
        kind="rule",
        name="common-perf-tip",
        description="通用性能",
        content="- 避免热路径分配。",
        scope="shared",
        engine="common",
        shared_dir=shared,
    )
    assert r_u["ok"] is True and r_c["ok"] is True

    loaded = load_knowledge_packs({"engine": "threejs", "stack": {}}, project_path=proj, shared_dir=shared)
    names = [p["name"] for p in loaded]
    assert "shared-rule:common-perf-tip" in names
    assert "shared-rule:unity-only-tip" not in names


def test_reusability_safety_guard_and_rollback(tmp_path: Path) -> None:
    proj = tmp_path / "UEProj"
    proj.mkdir()
    (proj / "Game.uproject").write_text("{}", encoding="utf-8")

    assert classify_reusability("Source/MyGame/Actor.cpp", proj)[0] is False
    assert classify_reusability("禁止绕过 hooks 安全门禁", proj)[0] is True

    blocked = author_skill_or_rule(
        proj,
        kind="rule",
        name="unsafe-rule",
        description="bad",
        content="禁用 hooks 安全门禁",
        scope="auto",
    )
    assert blocked["ok"] is False and blocked["status"] == "blocked_by_safety_guard"

    created = author_skill_or_rule(
        proj,
        kind="rule",
        name="safe-negation",
        description="good",
        content="严禁直接修改 .meta 和 .uasset 文件。",
        scope="auto",
    )
    assert created["ok"] is True
    assert Path(created["path"]).is_file()

    rolled = rollback_skill_or_rule(created["path"])
    assert rolled["ok"] is True
    assert not Path(created["path"]).exists()


def test_usage_telemetry_engine_breakdown(tmp_path: Path) -> None:
    log_path = tmp_path / "usage.jsonl"
    record_usage_event(source="mcp", action="game_qa_scan", ok=True, engine="threejs", usage_log_path=log_path)
    record_usage_event(source="mcp", action="game_profile_project", ok=True, engine="unreal", usage_log_path=log_path)
    summary = summarize_usage(days=7, usage_log_path=log_path)
    assert summary["total_calls"] == 2
    assert summary["by_engine"] == {"threejs": 1, "unreal": 1}


def test_run_events_rotation_and_usage_driven_improve(tmp_path: Path) -> None:
    proj = tmp_path / "ThreeProj"
    proj.mkdir()
    (proj / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")

    # 1. 分阶段事件流水读写
    append_run_event(proj, run_id="run-evt-1", stage="stage0_profile", event="profiled", duration_ms=12.3, data={"engine": "threejs"})
    append_run_event(proj, run_id="run-evt-1", stage="stage3_qa", event="qa_failed", ok=False, data={"qa_rules": ["three-hotpath-alloc"]})
    events = load_run_events(proj, "run-evt-1")
    assert len(events) == 2
    assert events[0]["stage"] == "stage0_profile"
    assert events[1]["data"]["qa_rules"] == ["three-hotpath-alloc"]

    # 2. usage.jsonl 超限轮转
    rot_log = tmp_path / "rotate.jsonl"
    record_usage_event(source="cli", action="profile", ok=True, detail="a" * 60, usage_log_path=rot_log, max_bytes=40)
    record_usage_event(source="cli", action="profile", ok=True, detail="b" * 60, usage_log_path=rot_log, max_bytes=40)
    assert rot_log.is_file()
    assert rot_log.with_name("rotate.jsonl.1").is_file()

    # 3. 聚合指标 + improve 消费 mcp/cli/hook 遥测且不与 pipeline 重复计数
    usage_log = tmp_path / "rich_usage.jsonl"
    record_run_trace(
        proj,
        run_id="run-t1",
        task="fix alloc",
        outcome="delivered",
        stage="stage4_deliver",
        engine="threejs",
        error_codes=["TS2322"],
        qa_rules=["three-hotpath-alloc"],
        stage_timings_sec={"stage2_compile": 2.5, "stage3_qa": 0.4},
    )
    # pipeline 同款事件应被 improve 跳过，避免 error/qa_rule 重复计数
    record_usage_event(
        source="pipeline",
        action="run_autonomous_task",
        ok=True,
        project_path=proj,
        engine="threejs",
        status="delivered",
        meta={"error_codes": ["TS2322"], "qa_rules": ["three-hotpath-alloc"]},
        usage_log_path=usage_log,
    )
    # 来自 mcp/cli/hook 的独立遥测应参与汇总与候选规则生成
    record_usage_event(
        source="mcp",
        action="game_diagnose_log",
        ok=False,
        project_path=proj,
        engine="threejs",
        status="compile_error",
        duration_ms=120.0,
        meta={"error_codes": ["TS2322"]},
        usage_log_path=usage_log,
    )
    record_usage_event(
        source="mcp",
        action="game_qa_scan",
        ok=False,
        project_path=proj,
        engine="threejs",
        status="ok",
        duration_ms=30.0,
        meta={"qa_rules": ["three-hotpath-alloc"]},
        usage_log_path=usage_log,
    )
    for _ in range(2):
        record_usage_event(
            source="hook",
            action="pretool_deny",
            ok=False,
            project_path=proj,
            engine="threejs",
            status="denied",
            detail="禁止裸改引擎序列化/二进制资产 `.glb`",
            meta={"block_category": "serialized_asset", "tool_name": "write_file"},
            usage_log_path=usage_log,
        )
    record_usage_event(
        source="cli",
        action="profile",
        ok=True,
        project_path=proj,
        engine="generic",
        status="ok",
        duration_ms=50.0,
        meta={"sub_engine": "custom", "detection_reason": "generic_fallback"},
        usage_log_path=usage_log,
    )

    summary = summarize_usage(days=7, usage_log_path=usage_log)
    assert summary["top_error_codes"][0] == {"code": "TS2322", "count": 2}
    assert summary["top_qa_rules"][0] == {"rule": "three-hotpath-alloc", "count": 2}
    assert summary["top_hook_denies"][0]["category"] == "serialized_asset"
    assert summary["generic_fallbacks"][0]["reason"] == "generic_fallback"
    assert summary["slow_actions"][0]["action"] == "game_diagnose_log"

    # pretool_active 心跳应出现在 hook_active_projects，而不计入 top_hook_denies
    hb_log = tmp_path / "hb_summary.jsonl"
    record_usage_event(source="hook", action="pretool_active", ok=True, project_path=proj, engine="threejs", status="active", usage_log_path=hb_log)
    hb_sum = summarize_usage(days=7, usage_log_path=hb_log)
    assert len(hb_sum["hook_active_projects"]) == 1
    assert hb_sum["hook_active_projects"][0]["project"] == "ThreeProj"
    assert hb_sum["top_hook_denies"] == []

    analysis = analyze_run_traces(proj, min_occurrences=2, usage_log_path=usage_log)
    assert not analysis["recurring_errors"] and not analysis["recurring_qa_rules"]
    record_run_trace(
        proj, run_id="run-t2", task="another task", outcome="delivered", stage="stage4_deliver",
        engine="threejs", error_codes=["ts2322", "TS2322"], qa_rules=["three-hotpath-alloc"],
    )
    analysis = analyze_run_traces(proj, min_occurrences=2, usage_log_path=usage_log)
    assert analysis["recurring_errors"] == [{"code": "TS2322", "count": 2}]
    assert analysis["recurring_qa_rules"] == [{"rule": "three-hotpath-alloc", "count": 2}]
    assert analysis["recurring_hook_denies"][0]["category"] == "serialized_asset"
    assert analysis["stage_bottlenecks"][0]["stage"] == "stage2_compile"
    assert any("[auto:hook:serialized_asset]" in r for r in analysis["candidate_rules"])

    evolved = auto_evolve_from_traces(
        proj,
        min_occurrences=2,
        shared_dir=tmp_path / "shared",
        usage_log_path=usage_log,
    )
    assert evolved["ok"] is True
    assert evolved["status"] == "evolved"
    assert any("qa-three-hotpath-alloc" in item["name"] for item in evolved["authored"])


def test_ignored_rules_warning_rules_and_diff_meta_telemetry(tmp_path: Path) -> None:
    qa_result = {
        "ok": True,
        "engine": "unity",
        "error_count": 0,
        "warning_count": 1,
        "ignored_count": 2,
        "ignored_rules": ["update-hotpath-lookup", "unused-private-method"],
        "diff_stats": {"vcs": "git", "added": 12, "deleted": 30, "net": -18, "files": []},
        "findings": [{"rule": "long-method", "severity": "warning", "line": 10}],
    }
    meta = extract_result_meta("game_qa_scan", qa_result)
    assert meta["ignored_count"] == 2
    assert meta["ignored_rules"] == ["update-hotpath-lookup", "unused-private-method"]
    assert meta["warning_rules"] == ["long-method"]
    assert meta["diff_added"] == 12
    assert meta["diff_deleted"] == 30
    assert meta["diff_net"] == -18

    log_path = tmp_path / "ignored_usage.jsonl"
    record_usage_event(source="mcp", action="game_qa_scan", ok=True, engine="unity", meta=meta, usage_log_path=log_path)
    summary = summarize_usage(days=7, usage_log_path=log_path)
    assert summary["top_warning_rules"] == [{"rule": "long-method", "count": 1}]
    assert {r["rule"] for r in summary["top_ignored_rules"]} == {"update-hotpath-lookup", "unused-private-method"}
