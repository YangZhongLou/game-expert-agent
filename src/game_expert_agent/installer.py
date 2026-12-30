"""跨 IDE 无损安装器与自检：支持 Antigravity、Claude Code、Cursor、VS Code 及 `~/.game-agent/hosts/*.yaml` 本地宿主扩展。"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Sequence

import yaml

from game_expert_agent import __version__
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.profiler import profile_project

VALID_TARGETS = ("antigravity", "claude", "cursor", "vscode")
SERVER_KEY = "game_expert_agent"

_FEEDBACK_RULE = ("只问原因、规则或用法不登记。问句中含有评价、实测偏差、方向纠正或需求变化时，按内容和交付阶段登记。"
                  "仅在用户确实报告了结果但结论未定时使用 uncertain，必传 feedback_signal=partial_result（结果不完整）"
                  "或 conflicting_results（结果矛盾）。")

_SKILL_CONTENT = f"""---
name: game-expert-agent
description: Use when working on any game engine project (Unity, Unreal, Godot, Cocos Creator, Three.js/R3F, Bevy, or custom engines via .game-agent/engine.yaml) to profile structure, diagnose build logs, run static QA, or execute gated autonomous tasks.
---

# Game Expert Agent

若目标、业务取值或验收标准存在会改变结果的歧义，先只读核实。仍不明确时只提出关键问题并结束本轮，用户答清前不写文件、不输出代码或占位草案。
仅聊天交付时持续只读，直到用户明确要求落盘。禁止改文件、执行命令、生成画像和委派写入。真实开发事件仍用本机 `game_quality_event` 逐轮登记并核对回执。
{_FEEDBACK_RULE}

1. 先调用 `game_profile_project` 生成或刷新 `.game-agent/profile.yaml`，确认引擎类型、版本、模块边界与默认验证通道。
2. 遇到编译报错、断言失败、Shader 错误或编辑器断连时，先调用 `game_watchdog_status` 与 `game_diagnose_log`。
3. 改完代码后调用 `game_qa_scan`（检查热路径分配/查找、边界越界、GPU 资源泄漏等）与 `game_batch_check` 执行离线编译/测试校验。
4. 自研/小众引擎可在工程根目录创建 `.game-agent/engine.yaml`（`game-agent init-engine`）声明构建/测试命令、日志路径与额外保护项。
5. 严禁手动修改或删除引擎元数据（`.meta`/`.import`/`.uid`）、裸改序列化/二进制资产或删除主线分支（Git `main`/`master`、SVN `trunk`）；其它分支的常规与变更操作放行。
"""

_RULES_CONTENT = f"""# game-expert-agent 默认工作流与安全红线

业务目标、规则取值或验收边界仍不明确时，先问清并结束本轮。不得一边提问一边给实现、代码草案或占位方案。明确后再实施。主线程逐轮根据上下文调用 `game_quality_event`，返工使用 `game_quality_report` 返回的 `issue_codes`。
用户只要聊天中的方案、代码或补丁时，后续修订、验收均持续只读。未经明确落盘授权，跳过写文件、命令、画像生成和委派实施。每轮回复前核实本机质量回执，同轮反馈与交付用 `next_delivery` 一次登记。
{_FEEDBACK_RULE}

仅当当前工作区被识别为游戏工程（Unity / Unreal / Godot / Cocos Creator / Three.js / Bevy / Defold / LÖVE / Phaser / Babylon.js / PixiJS / PlayCanvas，或包含 `.game-agent/engine.yaml`）时自动按以下流程执行，普通非游戏仓库忽略本规则：

1. **开工前自检**：先确认 `.game-agent/profile.yaml`（缺失或过期时调用 `game_profile_project` 刷新），并阅读同模块内 1~2 个同类标杆实现。
2. **不可违背红线**：严禁手动修改或删除 `.meta`/`.import`/`.uid`，严禁裸改 `.unity`/`.prefab`/`.uasset`/`.umap`/`.scn`/`.glb` 等序列化或二进制资产，严禁删除主线分支（Git `main`/`master`、SVN `trunk`）；其它分支的常规与变更操作放行。
3. **改完自动验收**：先调用 `game_qa_scan`（或 `game-agent qa-scan`）检查每帧热路径、资源释放、超长方法/深嵌套/死代码及 `diff_stats` 增删行净增，再调用 `game_batch_check` 或对应引擎 L1 工具验证 0 Error；替换旧逻辑时直接删除废弃旧代码，不留注释块与一次性碎包装。复杂任务可派发 `game-client-engineer` 实现，较大改动交由只读子代理 `game-qa-verifier` 复核。
4. **沉淀可复用经验**：排查出重复坑点时调用 `game_author_skill_or_rule`（默认 `scope="auto"`，`engine="auto"`）。
"""

_CLIENT_ENGINEER_AGENT_CONTENT = """---
name: game-client-engineer
description: 跨引擎游戏客户端开发专家：按明确写集完成 Unity/Unreal/Godot/Cocos/Three.js 及自研引擎功能实现、Bug 修复、静态 QA 与编译/测试自愈。
subagent: true
mainAgent: false
tools: [read_file, edit_file, write_file, run_command, manage_task, search_web]
---

你是跨引擎游戏工程专家。按明确任务与写集完成实现并自行验证通过：
1. 开工前先读 `.game-agent/profile.yaml`（缺失或过期调用 `game_profile_project`）与同模块 1~2 个同类标杆实现，明确列出待删除的旧方法/旧分支/旧文件，严禁造多余抽象层。
2. 严格遵守安全红线：禁止手改/删除 `.meta`/`.import`/`.uid`，禁止裸改引擎序列化/二进制资产，禁止删除主线分支（Git `main`/`master`、SVN `trunk`）；其它分支操作放行。
3. 遵守对应引擎的每帧热路径零分配、依赖边界与资源配对释放约束；替换旧实现时同步删除废弃逻辑，不留注释代码块或一次性碎包装。
4. 改完代码必须调用 `game_qa_scan`（或 `game-agent qa-scan`）并验证编译 0 Error 与相关测试；完成后对照 `diff_stats` 做一轮纯减法审查（清理旧代码、注释块、未引用私有方法与多余抽象）并如实汇报改动与验证结果。
"""

_QA_AGENT_CONTENT = """---
name: game-qa-verifier
description: 只读跨引擎 QA 验收专家：核查编译、测试明细、热路径/资源泄漏静态 QA 与 diff 规范，不修改任何文件。
subagent: true
mainAgent: false
tools: [read_file, run_command, manage_task]
---

你是强制只读的跨引擎游戏 QA 验收专家。仅使用只读查询与诊断工具核查改动：
1. 编译 0 Error，测试逐条核对通过。
2. 结合 `game_qa_scan`（或 `game-agent qa-scan`）检查热路径分配/查找、边界越界、GPU/原生资源泄漏及超长方法/深嵌套/死代码告警。
3. 核查 VCS `diff` 增删行净增（`+X / -Y`），验证被替换旧逻辑、注释代码块、未引用私有方法、单实现接口与一次性碎包装已彻底删除。
4. 发现缺陷时输出结构化缺陷清单，绝不自行写入或修改文件。
"""

_PLUGIN_README_CONTENT = f"""# Game Expert Agent

面向全引擎（Unity / Unreal / Godot / Cocos Creator / Three.js / Bevy / 自研引擎）的工程化外骨骼与伴生 L0 MCP 插件（v{__version__}）。

## 内含能力

- **12 个跨引擎伴生 L0、开发质量与多 Agent 编排 MCP 工具**（`game_expert_agent`）：
  `game_profile_project`、`game_diagnose_log`、`game_batch_check`、`game_watchdog_status`、`game_qa_scan`、`game_quality_event`、`game_quality_report`、`game_run_autonomous_task`、`game_author_skill_or_rule`、`game_release_check`、`game_orchestrator_status`、`game_run_wave`。
- **双子代理**：
  - `game-client-engineer`：按写集完成实现、静态 QA 与编译/测试自愈。
  - `game-qa-verifier`：强制只读验收专家。
- **`PreToolUse` 安全硬门禁（`hooks.json`）**：仅对已识别游戏工程或含 `.game-agent/engine.yaml` 的目录生效，普通非游戏代码仓库与工程外 artifact/scratch 路径自动放行。
- **默认工作流规则与技能**：`rules/AGENTS.md` + `skills/game-expert-agent/SKILL.md`。
"""


def default_hosts_dir(hosts_dir: str | Path | None = None) -> Path:
    """解析本机自定义 IDE 宿主清单目录（支持参数与 GAME_AGENT_HOSTS_DIR 覆盖）。"""
    if hosts_dir is not None:
        return Path(hosts_dir).resolve()
    env_dir = os.environ.get("GAME_AGENT_HOSTS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".game-agent" / "hosts").resolve()


def _expand_home_path(raw: str, home: Path) -> Path:
    cleaned = raw.strip()
    if cleaned == "~":
        return home
    if cleaned.startswith(("~/", "~\\")):
        return home / cleaned[2:]
    return Path(cleaned)


def _load_local_hosts(home: Path, hosts_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    # 从仓库外目录加载本机私有宿主配置，避免把个人/内部工具名写入公开代码仓。
    hosts: dict[str, dict[str, Any]] = {}
    try:
        root = default_hosts_dir(hosts_dir)
        files = sorted(root.glob("*.yaml")) if root.is_dir() else []
    except OSError:
        return hosts

    for path in files:
        if path.name.startswith("_"):
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(loaded, dict):
            continue
        mcp_config = str(loaded.get("mcp_config") or "").strip()
        if not mcp_config:
            continue
        name = str(loaded.get("name") or path.stem).strip().lower()
        if not name or name in VALID_TARGETS:
            continue
        detect_raw = str(loaded.get("detect_dir") or "").strip()
        skill_raw = str(loaded.get("skill_path") or "").strip()
        rule_raw = str(loaded.get("rule_path") or "").strip()
        hosts[name] = {
            "name": name,
            "detect_dir": _expand_home_path(detect_raw, home) if detect_raw else None,
            "mcp_config": _expand_home_path(mcp_config, home),
            "root_key": str(loaded.get("root_key") or "mcpServers").strip() or "mcpServers",
            "skill_path": _expand_home_path(skill_raw, home) if skill_raw else None,
            "rule_path": _expand_home_path(rule_raw, home) if rule_raw else None,
        }
    return hosts


def detect_targets(project_path: str | Path | None = None, home_dir: str | Path | None = None) -> list[str]:
    home = Path(home_dir) if home_dir is not None else Path.home()
    proj = Path(project_path).resolve() if project_path is not None else None
    found: list[str] = []
    if (home / ".gemini").exists():
        found.append("antigravity")
    for name, spec in _load_local_hosts(home).items():
        detect_dir = spec["detect_dir"]
        if detect_dir is not None and detect_dir.exists():
            found.append(name)
    if proj is not None:
        if (proj / ".claude").exists():
            found.append("claude")
        if (proj / ".cursor").exists():
            found.append("cursor")
        if (proj / ".vscode").exists():
            found.append("vscode")
    if not found and proj is not None:
        return ["claude"]
    return found


def install_targets(
    project_path: str | Path | None = None,
    targets: Sequence[str] | None = None,
    *,
    home_dir: str | Path | None = None,
    command: str | None = None,
    args: Sequence[str] | None = None,
) -> dict[str, Any]:
    home = Path(home_dir) if home_dir is not None else Path.home()
    proj = Path(project_path).resolve() if project_path is not None else None
    resolved_targets = _resolve_targets(targets, proj, home)
    entry = {
        "command": command or sys.executable,
        "args": list(args) if args is not None else ["-m", "game_expert_agent", "mcp-serve"],
    }
    return {"ok": True, "targets": resolved_targets, "results": [_install_one(t, home, proj, entry) for t in resolved_targets]}


def uninstall_targets(
    project_path: str | Path | None = None,
    targets: Sequence[str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    home = Path(home_dir) if home_dir is not None else Path.home()
    proj = Path(project_path).resolve() if project_path is not None else None
    resolved_targets = _resolve_targets(targets, proj, home)
    return {"ok": True, "targets": resolved_targets, "results": [_uninstall_one(t, home, proj) for t in resolved_targets]}


def run_doctor(
    project_path: str | Path | None = None,
    targets: Sequence[str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    home = Path(home_dir) if home_dir is not None else Path.home()
    proj = Path(project_path).resolve() if project_path is not None else None
    resolved_targets = _resolve_targets(targets, proj, home)

    checks: dict[str, Any] = {"python": sys.executable, "targets": {}}
    all_ok = True

    if proj is not None:
        try:
            adapter, _ = detect_engine(proj)
            profile = profile_project(proj)
            checks["project"] = {
                "ok": True,
                "name": profile["project_name"],
                "engine": profile["engine"],
                "engine_version": profile["engine_version"],
                "executable": profile["executable"],
                "verify_channel": profile["default_verify_channel"],
                "lock_status": adapter.inspect_lock(proj)["status"],
            }
        except ValueError as exc:
            checks["project"] = {"ok": False, "error": str(exc)}
            all_ok = False

    for target in resolved_targets:
        cfg_path, root_key, asset_paths = _target_paths(target, home, proj)
        cfg_ok = _check_mcp_json_entry(cfg_path, root_key)
        assets_ok = all(p.exists() for p in asset_paths)
        target_ok = cfg_ok and assets_ok
        checks["targets"][target] = {
            "ok": target_ok,
            "mcp_config": cfg_path.as_posix(),
            "mcp_registered": cfg_ok,
            "assets_present": assets_ok,
        }
        if not target_ok:
            all_ok = False

    return {"ok": all_ok, "targets": resolved_targets, "checks": checks}


def _resolve_targets(targets: Sequence[str] | None, proj: Path | None, home: Path) -> list[str]:
    local_hosts = _load_local_hosts(home)
    if not targets or (len(targets) == 1 and targets[0].lower() == "auto"):
        return detect_targets(proj, home)
    normalized: list[str] = []
    valid_all = (*VALID_TARGETS, *local_hosts.keys())
    for raw in targets:
        name = raw.strip().lower()
        if name == "auto":
            for detected in detect_targets(proj, home):
                if detected not in normalized:
                    normalized.append(detected)
            continue
        if name not in valid_all:
            raise ValueError(f"不支持的安装目标：{raw}（可选：{', '.join(valid_all)}）")
        if name in ("claude", "cursor", "vscode") and proj is None:
            raise ValueError(f"安装目标 {name} 需要提供 --project 工程路径")
        if name not in normalized:
            normalized.append(name)
    return normalized


def _target_paths(target: str, home: Path, proj: Path | None) -> tuple[Path, str, list[Path]]:
    if target == "antigravity":
        plugin_dir = home / ".gemini" / "config" / "plugins" / "game-expert-agent"
        return (
            plugin_dir / "mcp_config.json",
            "mcpServers",
            [
                plugin_dir / "plugin.json",
                plugin_dir / "README.md",
                plugin_dir / "hooks.json",
                plugin_dir / "rules" / "AGENTS.md",
                plugin_dir / "skills" / "game-expert-agent" / "SKILL.md",
                plugin_dir / "agents" / "game-client-engineer.md",
                plugin_dir / "agents" / "game-qa-verifier.md",
            ],
        )
    local_spec = _load_local_hosts(home).get(target)
    if local_spec is not None:
        assets = [p for p in (local_spec["skill_path"], local_spec["rule_path"]) if p is not None]
        return (local_spec["mcp_config"], local_spec["root_key"], assets)
    assert proj is not None
    if target == "claude":
        return (proj / ".mcp.json", "mcpServers", [proj / ".claude" / "skills" / "game-expert-agent" / "SKILL.md"])
    if target == "cursor":
        return (proj / ".cursor" / "mcp.json", "mcpServers", [proj / ".cursor" / "rules" / "game-expert-agent.mdc"])
    # VS Code 的 mcp.json 顶层键为 servers，与其它宿主的 mcpServers 不同。
    return (proj / ".vscode" / "mcp.json", "servers", [])


def _install_one(target: str, home: Path, proj: Path | None, entry: dict[str, Any]) -> dict[str, Any]:
    cfg_path, root_key, asset_paths = _target_paths(target, home, proj)
    # Antigravity 仅写独立插件目录，绝不触碰全局 ~/.gemini/config/config.json。
    backup_path = _merge_mcp_json(cfg_path, root_key, entry)
    written = [cfg_path.as_posix()]

    if target == "antigravity":
        plugin_dir = cfg_path.parent
        py_cmd = entry["command"]
        py_prefix = f'"{py_cmd}"' if " " in py_cmd else py_cmd
        session_cmd = f"{py_prefix} -m game_expert_agent session-start"
        hook_cmd = f"{py_prefix} -m game_expert_agent check-hook --pretool-stdin"
        _write_text(
            plugin_dir / "plugin.json",
            json.dumps(
                {
                    "name": "game-expert-agent",
                    "displayName": "Game Expert Agent",
                    "version": __version__,
                    "description": "Multi-engine autonomous engineering harness, PreToolUse guardrails, and L0 recovery MCP for Unity, Unreal, Godot, Cocos, Three.js, and custom engines.",
                    "suggestedPrompts": [
                        "探测当前游戏工程引擎并生成画像与默认验证通道",
                        "检查构建/编辑器日志与工程锁状态，定位最新报错",
                        "对当前改动代码运行跨引擎静态 QA 审查并给出精简修复建议",
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        _write_text(
            plugin_dir / "hooks.json",
            json.dumps(
                {
                    "game-guardrails": {
                        "SessionStart": [
                            {"type": "command", "command": session_cmd, "timeout": 15}
                        ],
                        "PreToolUse": [
                            {
                                "matcher": "write_file|edit_file|run_command",
                                "hooks": [{"type": "command", "command": hook_cmd, "timeout": 10}],
                            }
                        ],
                    }
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        _write_text(plugin_dir / "README.md", _PLUGIN_README_CONTENT)
        _write_text(plugin_dir / "rules" / "AGENTS.md", _RULES_CONTENT)
        _write_text(plugin_dir / "skills" / "game-expert-agent" / "SKILL.md", _SKILL_CONTENT)
        _write_text(plugin_dir / "agents" / "game-client-engineer.md", _CLIENT_ENGINEER_AGENT_CONTENT)
        _write_text(plugin_dir / "agents" / "game-qa-verifier.md", _QA_AGENT_CONTENT)
        written.extend(p.as_posix() for p in asset_paths)
    elif (local_spec := _load_local_hosts(home).get(target)) is not None:
        if local_spec["skill_path"] is not None:
            _write_text(local_spec["skill_path"], _SKILL_CONTENT)
            written.append(local_spec["skill_path"].as_posix())
        if local_spec["rule_path"] is not None:
            _write_text(local_spec["rule_path"], _RULES_CONTENT)
            written.append(local_spec["rule_path"].as_posix())
    elif target == "claude":
        _write_text(asset_paths[0], _SKILL_CONTENT)
        written.append(asset_paths[0].as_posix())
    elif target == "cursor":
        _write_text(asset_paths[0], _RULES_CONTENT)
        written.append(asset_paths[0].as_posix())

    return {"target": target, "backup_path": backup_path.as_posix() if backup_path else None, "written": written}


def _uninstall_one(target: str, home: Path, proj: Path | None) -> dict[str, Any]:
    if target == "antigravity":
        plugin_dir = home / ".gemini" / "config" / "plugins" / "game-expert-agent"
        removed = False
        if plugin_dir.is_dir():
            shutil.rmtree(plugin_dir)
            removed = True
        return {"target": target, "removed_plugin_dir": removed}

    cfg_path, root_key, asset_paths = _target_paths(target, home, proj)
    removed_key = _remove_mcp_json_key(cfg_path, root_key)
    removed_assets: list[str] = []
    for asset in asset_paths:
        if asset.is_file():
            asset.unlink()
            removed_assets.append(asset.as_posix())
            if asset.parent.name == "game-expert-agent" and not any(asset.parent.iterdir()):
                asset.parent.rmdir()
    return {"target": target, "removed_mcp_key": removed_key, "removed_assets": removed_assets}


def _merge_mcp_json(cfg_path: Path, root_key: str, entry: dict[str, Any]) -> Path | None:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    data: dict[str, Any] = {}
    if cfg_path.is_file():
        backup_path = cfg_path.with_name(cfg_path.name + ".bak")
        if not backup_path.exists():
            shutil.copy2(cfg_path, backup_path)
        parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        if not isinstance(parsed, dict):
            raise ValueError(f"配置文件顶层不是 JSON 对象：{cfg_path.as_posix()}")
        data = parsed
    servers = data.setdefault(root_key, {})
    if not isinstance(servers, dict):
        raise ValueError(f"配置字段 `{root_key}` 不是 JSON 对象：{cfg_path.as_posix()}")
    servers[SERVER_KEY] = entry
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return backup_path


def _remove_mcp_json_key(cfg_path: Path, root_key: str) -> bool:
    if not cfg_path.is_file():
        return False
    parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(parsed, dict):
        return False
    servers = parsed.get(root_key)
    if not isinstance(servers, dict) or SERVER_KEY not in servers:
        return False
    del servers[SERVER_KEY]
    cfg_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def _check_mcp_json_entry(cfg_path: Path, root_key: str) -> bool:
    if not cfg_path.is_file():
        return False
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return False
    servers = parsed.get(root_key) if isinstance(parsed, dict) else None
    return isinstance(servers, dict) and SERVER_KEY in servers


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
