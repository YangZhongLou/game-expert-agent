from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from game_expert_agent.mcp_server import SERVER_NAME, create_mcp_server


def _extract(call_result: Any) -> dict[str, Any]:
    if getattr(call_result, "structured_content", None) is not None:
        return dict(call_result.structured_content)
    return json.loads(call_result.content[0].text)


def test_mcp_server_registers_ten_tools() -> None:
    server = create_mcp_server()
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: t for t in tools}
    assert server.name == SERVER_NAME == "game_expert_agent"
    assert set(by_name.keys()) == {
        "game_profile_project",
        "game_diagnose_log",
        "game_batch_check",
        "game_watchdog_status",
        "game_qa_scan",
        "game_run_autonomous_task",
        "game_author_skill_or_rule",
        "game_release_check",
        "game_orchestrator_status",
        "game_run_wave",
    }
    for ro in ("game_diagnose_log", "game_watchdog_status", "game_qa_scan", "game_release_check", "game_orchestrator_status"):
        assert by_name[ro].annotations is not None
        assert by_name[ro].annotations.read_only_hint is True


def test_mcp_server_real_stdio_multi_engine(tmp_path: Path) -> None:
    three = tmp_path / "ThreeStdio"
    (three / "src").mkdir(parents=True)
    (three / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")
    (three / "src" / "bad.ts").write_text(
        "function animate() { const v = new THREE.Vector3(); }\n", encoding="utf-8"
    )
    log_file = tmp_path / "build.log"
    log_file.write_text("src/bad.ts:1:1 - error TS2304: Cannot find name 'THREE'.\n", encoding="utf-8")

    shared = tmp_path / "shared"
    usage_log = tmp_path / "mcp_usage.jsonl"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "game_expert_agent", "mcp-serve"],
        env={
            "GAME_AGENT_SHARED_DIR": str(shared),
            "GAME_AGENT_USAGE_LOG": str(usage_log),
            "GAME_AGENT_ENGINES_DIR": str(tmp_path / "engines"),
            "GAME_AGENT_EXECUTORS_DIR": str(tmp_path / "executors"),
        },
    )

    async def exercise() -> None:
        async with Client(params) as client:
            tools_res = await client.list_tools()
            assert len(tools_res.tools) == 10

            prof = _extract(await client.call_tool("game_profile_project", {"project_path": str(three)}))
            assert prof["engine"] == "threejs"

            diag = _extract(
                await client.call_tool("game_diagnose_log", {"project_path": str(three), "log_path": str(log_file)})
            )
            assert diag["status"] == "compile_error"
            assert diag["compile_errors"][0]["code"] == "TS2304"

            qa = _extract(
                await client.call_tool("game_qa_scan", {"project_path": str(three), "files": ["src/bad.ts"]})
            )
            assert qa["ok"] is False
            assert qa["engine"] == "threejs"
            await client.call_tool("game_qa_scan", {"project_path": str(three), "files": ["src/bad.ts"]})
            status = _extract(await client.call_tool("game_watchdog_status", {"project_path": str(three)}))
            assert status["auto_improve"]["running"] is True

            dry = _extract(
                await client.call_tool(
                    "game_run_autonomous_task",
                    {"project_path": str(three), "task": "Fix anim", "dry_run": True},
                )
            )
            assert dry["status"] == "preflight_ready"
            assert "threejs/core" in dry["selected_packs"]

    asyncio.run(exercise())

    # 会话短于默认轮询间隔，关闭时也应消费第二条信号。
    assert (shared / "rules" / "threejs-qa-three-hotpath-alloc.md").is_file()
    rows = [json.loads(line) for line in usage_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    diag_row = next(r for r in rows if r["action"] == "game_diagnose_log")
    qa_row = next(r for r in rows if r["action"] == "game_qa_scan")
    assert diag_row["meta"]["error_codes"] == ["TS2304"]
    assert "three-hotpath-alloc" in qa_row["meta"]["qa_rules"]
