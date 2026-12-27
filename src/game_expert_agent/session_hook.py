"""Antigravity SessionStart 自动触发钩子：为游戏工程注入画像、知识包与工作流规范。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import yaml

from game_expert_agent.engines.base import EngineAdapter
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.packs import load_knowledge_packs, render_packs_prompt
from game_expert_agent.profiler import profile_project, write_profile_yaml
from game_expert_agent.trace import record_usage_event

DEFAULT_PROFILE_MAX_AGE_SEC = 21600


def evaluate_session_start_payload(
    payload: Any,
    *,
    profile_max_age_sec: int = DEFAULT_PROFILE_MAX_AGE_SEC,
    shared_dir: str | Path | None = None,
    usage_log_path: str | Path | None = None,
) -> dict[str, Any]:
    """评估 Antigravity SessionStart 载荷；非游戏仓库静默返回 {}。"""
    if not isinstance(payload, dict):
        return {}

    candidates: list[Any] = [payload.get("cwd")]
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, list):
        candidates.extend(workspace_paths)

    found = _find_game_root(candidates)
    if found is None:
        return {}

    root, adapter = found
    profile = _load_or_refresh_profile(root, adapter, max_age_sec=profile_max_age_sec)
    lock = adapter.inspect_lock(root)
    loaded_packs = load_knowledge_packs(profile, project_path=root, shared_dir=shared_dir)
    packs_prompt = render_packs_prompt(loaded_packs)

    project_name = str(profile.get("project_name") or root.name)
    engine_id = adapter.engine_id
    engine_version = str(profile.get("engine_version") or "unknown")
    verify_channel = str(profile.get("default_verify_channel") or "L0_BATCHMODE")
    lock_status = str(lock.get("status") or "free")
    pack_names = [str(p["name"]) for p in loaded_packs if p.get("name")]

    record_usage_event(
        source="hook",
        action="session_start",
        ok=True,
        project_path=root,
        engine=engine_id,
        status="active",
        meta={
            "verify_channel": verify_channel,
            "lock_status": lock_status,
            "selected_packs": pack_names[:12],
        },
        usage_log_path=usage_log_path,
    )

    header_lines = [
        "[game-expert-agent] 已自动识别游戏工程",
        f"- 工程：{project_name}（{root.as_posix()}）",
        f"- 引擎：{engine_id}（版本：{engine_version}）",
        f"- 默认验证通道：{verify_channel} | 锁状态：{lock_status}",
    ]
    if engine_id == "unreal":
        ue_info = profile.get("unreal") if isinstance(profile.get("unreal"), dict) else {}
        ue_extras: list[str] = []
        if ue_info.get("editor_target"):
            ue_extras.append(f"Editor Target：{ue_info['editor_target']}")
        if "live_coding_enabled" in ue_info:
            ue_extras.append(f"Live Coding：{'开启' if ue_info['live_coding_enabled'] else '关闭'}")
        if ue_extras:
            header_lines.append(f"- UE 配置：{' | '.join(ue_extras)}")
    if lock.get("recommendation"):
        header_lines.append(f"- 锁提示：{lock['recommendation']}")
    header_lines.append("- 工作流指引：修改源码后自动调用 `game_qa_scan` 与 `game_batch_check` 验收；严禁手改元数据或裸改序列化/二进制资产，严禁自动提交。")

    system_text = "\n".join(header_lines)
    if packs_prompt:
        system_text = f"{system_text}\n\n{packs_prompt}"

    pack_list = ", ".join(pack_names) if pack_names else "none"
    user_md = (
        f"**game-expert-agent 已自动激活**：`{project_name}`"
        f"（`{engine_id}` {engine_version} · 通道 `{verify_channel}` · 锁 `{lock_status}` · 知识包 `{pack_list}`）"
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": system_text,
                    "metadata": {"user_markdown": user_md},
                }
            }
        ]
    }


def _find_game_root(candidates: list[Any]) -> tuple[Path, EngineAdapter] | None:
    direct_dirs: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        if not raw or not str(raw).strip():
            continue
        try:
            path = Path(str(raw)).resolve()
        except OSError:
            continue
        if path in seen or not path.is_dir():
            continue
        seen.add(path)
        direct_dirs.append(path)
        adapter, det = detect_engine(path)
        if det.auto_hook:
            return path, adapter

    # 未在当前层命中时向上回溯最多 3 层，兼容在 Source/ 或 Assets/ 子目录启动会话。
    for path in direct_dirs:
        current = path
        for _ in range(3):
            parent = current.parent
            if parent == current or parent in seen:
                break
            seen.add(parent)
            adapter, det = detect_engine(parent)
            if det.auto_hook:
                return parent, adapter
            current = parent
    return None


def _load_or_refresh_profile(root: Path, adapter: EngineAdapter, *, max_age_sec: int) -> dict[str, Any]:
    profile_file = root / ".game-agent" / "profile.yaml"
    try:
        if profile_file.is_file() and (time.time() - profile_file.stat().st_mtime) <= max_age_sec:
            loaded = yaml.safe_load(profile_file.read_text(encoding="utf-8-sig", errors="replace"))
            if isinstance(loaded, dict) and str(loaded.get("engine") or "").strip().lower() == adapter.engine_id:
                return loaded
    except (OSError, yaml.YAMLError):
        pass

    profile = profile_project(root, engine=adapter.engine_id)
    try:
        write_profile_yaml(profile, root)
    except OSError:
        pass
    return profile
