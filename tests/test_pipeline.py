from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from game_expert_agent.pipeline import prepare_isolation, run_autonomous_task


def test_pipeline_multi_engine_self_heal_and_qa(tmp_path: Path) -> None:
    three = tmp_path / "ThreeProj"
    (three / "src").mkdir(parents=True)
    (three / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")

    attempts = 0

    def executor(stage: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal attempts
        if stage == "plan":
            return {"allowed_paths": ["src"]}
        attempts += 1
        target = three / "src" / "loop.ts"
        if attempts == 1:
            target.write_text("function animate() { const v = new THREE.Vector3(); }\n", encoding="utf-8")
        else:
            target.write_text("const tmp = new THREE.Vector3();\nfunction animate() { return tmp; }\n", encoding="utf-8")
        return {"touched_paths": ["src/loop.ts"]}

    res = run_autonomous_task(
        three,
        "Fix frame allocation",
        allowed_paths=["src"],
        isolate_git=False,
        step_executor=executor,
        verifier=lambda _m: {"ok": True},
    )
    assert res["ok"] is True
    assert res["engine"] == "threejs"
    assert res["qa_reworks"] == 1
    assert attempts == 2
    assert Path(res["report_md_path"]).is_file()
    assert res["events_path"] and Path(res["events_path"]).is_file()
    assert "three-hotpath-alloc" in res["qa_rules"]
    assert "stage2_code" in res["stage_timings_sec"]
    assert "stage3_qa" in res["stage_timings_sec"]
    md_text = Path(res["report_md_path"]).read_text(encoding="utf-8")
    assert "触发 QA 规则" in md_text and "three-hotpath-alloc" in md_text
    assert "事件流水日志" in md_text

    from game_expert_agent.trace import load_run_events, load_usage_events

    events = load_run_events(three, res["run_id"])
    stages = {e["stage"] for e in events}
    assert {"stage0_profile", "stage1_plan", "stage2_code", "stage2_compile", "stage3_qa", "stage4_finish"} <= stages
    usage_rows, _ = load_usage_events(days=1)
    assert any(r["source"] == "pipeline" and r["engine"] == "threejs" and "three-hotpath-alloc" in (r.get("meta") or {}).get("qa_rules", []) for r in usage_rows)


def test_pipeline_blocks_non_retryable_and_guardrail(tmp_path: Path) -> None:
    proj = tmp_path / "CustomProj"
    (proj / ".game-agent").mkdir(parents=True)
    (proj / ".game-agent" / "engine.yaml").write_text(
        "engine: custom\nprotected_extensions: [.pak]\n", encoding="utf-8"
    )

    guard = run_autonomous_task(
        proj,
        "Bad write",
        isolate_git=False,
        step_executor=lambda stage, _ctx: {"allowed_paths": ["src"]} if stage == "plan" else {"touched_paths": ["src/data.pak"]},
        verifier=lambda _m: {"ok": True},
    )
    assert guard["status"] == "guardrail_violation"

    env_fail = run_autonomous_task(
        proj,
        "Missing command",
        isolate_git=False,
        step_executor=lambda stage, _ctx: {"allowed_paths": ["src"]} if stage == "plan" else {},
        verifier=lambda _m: {"ok": False, "status": "no_command_configured"},
    )
    assert env_fail["status"] == "no_command_configured"
    assert env_fail["compile_retries"] == 0


def test_prepare_isolation_creates_game_agent_branch(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "GitGame"
    repo.mkdir()
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", repo.as_posix())
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    res = prepare_isolation(repo, "iso-1", create_branch=True)
    assert res["isolated"] is True
    assert res["branch"] == "game-agent/iso-1"
