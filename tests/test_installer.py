from __future__ import annotations

import json
from pathlib import Path

import pytest

from game_expert_agent import __version__, cli
from game_expert_agent.installer import SERVER_KEY, VALID_TARGETS, install_targets, run_doctor, uninstall_targets


def test_install_doctor_uninstall_builtin_and_local_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    proj = tmp_path / "GameProj"
    proj.mkdir()
    (proj / "project.godot").write_text('[application]\nconfig/name="Demo"\n', encoding="utf-8")

    # 配置一个临时本机宿主清单，验证仓库外扩展能力。
    hosts_dir = tmp_path / "hosts"
    hosts_dir.mkdir()
    (hosts_dir / "custom-ide.yaml").write_text(
        "name: custom-ide\n"
        "detect_dir: ~/.custom-ide\n"
        "mcp_config: ~/.custom-ide/mcps.json\n"
        "root_key: mcpServers\n"
        "skill_path: ~/.custom-ide/skills/game-expert-agent/SKILL.md\n"
        "rule_path: ~/.custom-ide/rules/game-expert-agent.mdc\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GAME_AGENT_HOSTS_DIR", str(hosts_dir))
    (home / ".custom-ide").mkdir(parents=True)

    global_agy = home / ".gemini" / "config" / "config.json"
    global_agy.parent.mkdir(parents=True)
    global_agy.write_text('{"keep": true}\n', encoding="utf-8")

    shared_files = [
        (home / ".custom-ide" / "mcps.json", "mcpServers"),
        (proj / ".mcp.json", "mcpServers"),
        (proj / ".cursor" / "mcp.json", "mcpServers"),
        (proj / ".vscode" / "mcp.json", "servers"),
    ]
    for path, root_key in shared_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({root_key: {"other_mcp": {"command": "keep"}}}), encoding="utf-8")

    all_targets = (*VALID_TARGETS, "custom-ide")
    assert install_targets(proj, all_targets, home_dir=home, command="python")["ok"] is True
    assert install_targets(proj, all_targets, home_dir=home, command="python")["ok"] is True

    # 不得触碰 Antigravity 全局 config.json 或原有 other_mcp 键
    assert global_agy.read_text(encoding="utf-8") == '{"keep": true}\n'
    agy_dir = home / ".gemini" / "config" / "plugins" / "game-expert-agent"
    assert (agy_dir / "agents" / "game-client-engineer.md").is_file()
    qa_agent = (agy_dir / "agents" / "game-qa-verifier.md").read_text(encoding="utf-8")
    assert "edit_file" not in qa_agent and "write_file" not in qa_agent
    assert "diff" in qa_agent and "旧逻辑" in qa_agent

    plugin_meta = json.loads((agy_dir / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_meta["version"] == __version__
    assert len(plugin_meta["suggestedPrompts"]) == 3

    hooks_cfg = json.loads((agy_dir / "hooks.json").read_text(encoding="utf-8"))
    guard = hooks_cfg["game-guardrails"]
    assert isinstance(guard["SessionStart"], list) and len(guard["SessionStart"]) == 1
    assert "matcher" not in guard["SessionStart"][0]
    assert "session-start" in guard["SessionStart"][0]["command"]
    assert guard["PreToolUse"][0]["matcher"] == "write_file|edit_file|run_command"

    doc = run_doctor(proj, all_targets, home_dir=home)
    assert doc["ok"] is True
    assert doc["checks"]["project"]["engine"] == "godot"

    for path, root_key in shared_files:
        assert path.with_name(path.name + ".bak").is_file()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "other_mcp" in data[root_key]
        assert SERVER_KEY in data[root_key]

    assert uninstall_targets(proj, all_targets, home_dir=home)["ok"] is True
    assert not agy_dir.exists()
    for path, root_key in shared_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "other_mcp" in data[root_key]
        assert SERVER_KEY not in data[root_key]


def test_cli_smoke(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["engines", "--json"]) == 0
    ids = {e["engine_id"] for e in json.loads(capsys.readouterr().out)["engines"]}
    assert {"unity", "unreal", "godot", "cocos", "threejs", "generic"} <= ids

    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out
