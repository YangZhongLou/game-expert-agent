from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from game_expert_agent import cli
from game_expert_agent.hooks import check_shell_command, check_write_path, evaluate_pretool_payload


def test_check_write_path_multi_engine_assets(tmp_path: Path) -> None:
    unity = tmp_path / "UnityProj"
    (unity / "Assets").mkdir(parents=True)
    (unity / "ProjectSettings").mkdir()
    assert check_write_path(unity, "Assets/A.cs.meta")[0] is False
    assert check_write_path(unity, "Assets/Main.unity")[0] is False
    assert check_write_path(unity, "Assets/A.cs")[0] is True

    unreal = tmp_path / "UEProj"
    unreal.mkdir()
    (unreal / "My.uproject").write_text("{}", encoding="utf-8")
    assert check_write_path(unreal, "Content/Hero.uasset")[0] is False
    assert check_write_path(unreal, "Saved/Logs/My.log")[0] is False
    assert check_write_path(unreal, "Source/My/Hero.cpp")[0] is True

    godot = tmp_path / "GodotProj"
    godot.mkdir()
    (godot / "project.godot").write_text("", encoding="utf-8")
    assert check_write_path(godot, "sprites/hero.png.import")[0] is False
    assert check_write_path(godot, "scenes/main.scn")[0] is False
    assert check_write_path(godot, "scripts/hero.gd")[0] is True

    three = tmp_path / "ThreeProj"
    three.mkdir()
    (three / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")
    assert check_write_path(three, "public/model.glb")[0] is False
    assert check_write_path(three, "dist/index.js")[0] is False
    assert check_write_path(three, "src/scene.ts")[0] is True


def test_engine_yaml_guardrails_are_additive_only(tmp_path: Path) -> None:
    unity = tmp_path / "UnityWithManifest"
    (unity / "Assets").mkdir(parents=True)
    (unity / "ProjectSettings").mkdir()
    (unity / ".game-agent").mkdir()
    # 尝试覆盖 protected_dirs/sidecar_extensions 不得移除 Unity 原有保护。
    (unity / ".game-agent" / "engine.yaml").write_text(
        "engine: unity\n"
        "protected_dirs: [custom_cache]\n"
        "protected_extensions: [.pak]\n",
        encoding="utf-8",
    )
    assert check_write_path(unity, "Assets/A.cs.meta")[0] is False
    assert check_write_path(unity, "Library/foo.dll")[0] is False
    assert check_write_path(unity, "custom_cache/bar.bin")[0] is False
    assert check_write_path(unity, "Assets/data.pak")[0] is False


@pytest.mark.parametrize(
    "command",
    [
        "git branch -d main",
        "git branch -D master",
        "git branch --delete refs/heads/main",
        "git branch -rd origin/main",
        "git -c user.name=bot push origin --delete main",
        "git push -d origin master",
        "git push origin :main",
        "git push origin +:refs/heads/master",
        "git update-ref -d refs/heads/main",
        "svn delete https://svn.example.com/repo/trunk -m 'bad'",
        "svn rm ^/trunk",
        "rm Assets/A.cs.meta",
        "rm sprites/hero.png.import",
        "rm -rf Assets",
    ],
)
def test_shell_guard_blocks_dangerous(command: str) -> None:
    allowed, _ = check_shell_command(command)
    assert allowed is False


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'ok'",
        "git push origin main",
        "git push -f origin feat/a",
        "git push origin --delete feat/a",
        "git push origin :feat/a",
        "git reset --hard HEAD",
        "git clean -fd",
        "git checkout .",
        "git restore Assets/A.cs",
        "git branch -D feat/a",
        "git branch -D feature/main",
        "git branch -rd origin/feat/a",
        "git --version",
        "svn commit -m 'ok'",
        "svn revert -R Assets",
        "svn delete https://svn.example.com/repo/branches/feat-1 -m 'trunk'",
        "svn delete https://svn.example.com/repo/trunk/Assets/old.cs -m 'rm file'",
    ],
)
def test_shell_guard_allows_non_main_and_normal_vcs(command: str) -> None:
    allowed, reason = check_shell_command(command)
    assert allowed is True, reason


def test_pretool_stdin_multi_engine_and_non_game_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    non_game = tmp_path / "RegularWebApp"
    non_game.mkdir()
    (non_game / "package.json").write_text(json.dumps({"dependencies": {"react": "18.0.0"}}), encoding="utf-8")
    assert evaluate_pretool_payload(
        {
            "cwd": str(non_game),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git branch -D main"}},
        }
    ) == {"decision": "allow"}

    three = tmp_path / "ThreeApp"
    three.mkdir()
    (three / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")
    deny = evaluate_pretool_payload(
        {
            "cwd": str(three),
            "toolCall": {"name": "write_file", "args": {"Path": str(three / "public" / "hero.glb")}},
        }
    )
    assert deny["decision"] == "deny"

    # 工程外 artifact 写入放行
    assert evaluate_pretool_payload(
        {
            "cwd": str(three),
            "toolCall": {"name": "write_file", "args": {"Path": str(tmp_path / "artifact.md")}},
        }
    ) == {"decision": "allow"}

    payload_str = json.dumps(
        {
            "cwd": str(three),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin --delete main"}},
        }
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload_str))
    assert cli.main(["check-hook", "--pretool-stdin"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "deny"

    env = dict(os.environ)
    usage_file = tmp_path / "u.jsonl"
    env["GAME_AGENT_USAGE_LOG"] = str(usage_file)
    proc = subprocess.run(
        [sys.executable, "-m", "game_expert_agent", "check-hook", "--pretool-stdin"],
        input=payload_str,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    out_obj = json.loads(proc.stdout)
    assert set(out_obj.keys()) == {"decision", "reason"}
    assert out_obj["decision"] == "deny"

    logged = json.loads(usage_file.read_text(encoding="utf-8").splitlines()[-1])
    assert logged["source"] == "hook"
    assert logged["engine"] == "threejs"
    assert logged["meta"]["block_category"] == "vcs_command"
    assert logged["meta"]["tool_name"] == "run_command"


def test_pretool_heartbeat_once_per_day_and_skips_non_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usage_file = tmp_path / "hb_usage.jsonl"
    monkeypatch.setenv("GAME_AGENT_USAGE_LOG", str(usage_file))

    three = tmp_path / "ThreeHb"
    (three / "src").mkdir(parents=True)
    (three / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")
    non_game = tmp_path / "PlainHb"
    non_game.mkdir()

    allow_payload = json.dumps(
        {"cwd": str(three), "toolCall": {"name": "edit_file", "args": {"Path": "src/main.ts"}}}
    )
    for _ in range(2):
        monkeypatch.setattr(sys, "stdin", io.StringIO(allow_payload))
        assert cli.main(["check-hook", "--pretool-stdin"]) == 0
        assert json.loads(capsys.readouterr().out) == {"decision": "allow"}

    # 非游戏仓库放行时不写心跳
    non_game_payload = json.dumps(
        {"cwd": str(non_game), "toolCall": {"name": "edit_file", "args": {"Path": "a.py"}}}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(non_game_payload))
    assert cli.main(["check-hook", "--pretool-stdin"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}

    rows = [json.loads(line) for line in usage_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    hb_rows = [r for r in rows if r["action"] == "pretool_active"]
    assert len(hb_rows) == 1
    assert hb_rows[0]["engine"] == "threejs"
    assert hb_rows[0]["project"] == "ThreeHb"


def test_session_start_auto_triggers_on_game_and_skips_non_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from game_expert_agent.session_hook import evaluate_session_start_payload
    from game_expert_agent.trace import summarize_usage

    usage_file = tmp_path / "ss_usage.jsonl"
    monkeypatch.setenv("GAME_AGENT_USAGE_LOG", str(usage_file))

    non_game = tmp_path / "PlainApp"
    non_game.mkdir()
    assert evaluate_session_start_payload({"cwd": str(non_game), "workspacePaths": [str(non_game)]}) == {}
    assert not usage_file.exists()

    ue_proj = tmp_path / "MyUEGame"
    sub_dir = ue_proj / "Source" / "MyGame"
    sub_dir.mkdir(parents=True)
    (ue_proj / "MyUEGame.uproject").write_text(json.dumps({"EngineAssociation": "5.4"}), encoding="utf-8")

    # 在工程根目录与 Source/ 子目录启动会话均应自动命中并生成 profile.yaml
    res_root = evaluate_session_start_payload({"cwd": str(ue_proj)})
    assert (ue_proj / ".game-agent" / "profile.yaml").is_file()
    step = res_root["injectSteps"][0]["systemMessage"]
    assert "unreal" in step["systemMessage"]
    assert "unreal/core" in step["systemMessage"]
    assert "MyUEGame" in step["metadata"]["user_markdown"]

    res_sub = evaluate_session_start_payload({"cwd": str(sub_dir)})
    assert "MyUEGame" in res_sub["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]

    summary = summarize_usage(days=7, usage_log_path=usage_file)
    assert len(summary["hook_active_projects"]) == 1
    assert summary["hook_active_projects"][0]["project"] == "MyUEGame"
    assert summary["hook_active_projects"][0]["engine"] == "unreal"
    assert summary["hook_active_projects"][0]["count"] == 2

    # 子进程实测 stdout 为单行纯 ASCII 合法 JSON
    env = dict(os.environ)
    env["GAME_AGENT_USAGE_LOG"] = str(usage_file)
    proc = subprocess.run(
        [sys.executable, "-m", "game_expert_agent", "session-start"],
        input=json.dumps({"cwd": str(ue_proj)}),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert len(proc.stdout.strip().splitlines()) == 1
    assert proc.stdout.isascii()
    parsed = json.loads(proc.stdout)
    assert "injectSteps" in parsed
