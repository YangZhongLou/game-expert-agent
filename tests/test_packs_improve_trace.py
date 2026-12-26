from __future__ import annotations

import json
from pathlib import Path

from game_expert_agent.improve import (
    author_skill_or_rule,
    classify_reusability,
    rollback_skill_or_rule,
)
from game_expert_agent.packs import load_knowledge_packs, select_pack_names
from game_expert_agent.trace import record_usage_event, summarize_usage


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
