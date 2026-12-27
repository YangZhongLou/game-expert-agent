"""项目冷启动剖析门面：按引擎注册表分派适配器并写出 `.game-agent/profile.yaml`。"""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
from typing import Any

import yaml

from game_expert_agent.engines.registry import detect_engine

_PROFILE_WRITE_LOCK = threading.Lock()


def profile_project(
    project_path: str | Path,
    *,
    engine: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """探测引擎并运行对应剖析器，返回统一 schema 的项目画像字典。"""
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise ValueError(f"工程目录不存在：{root}")
    adapter, detection = detect_engine(root, explicit_engine=engine)
    profile = adapter.profile(root, **kwargs)
    profile.setdefault("engine", adapter.engine_id)
    profile.setdefault("engine_display_name", adapter.display_name)
    profile["detection"] = {
        "auto_hook": detection.auto_hook,
        "confidence": detection.confidence,
        "reason": detection.reason,
        "sub_engine": detection.sub_engine,
    }
    return profile


def write_profile_yaml(
    profile: dict[str, Any],
    project_path: str | Path,
    output_path: str | Path | None = None,
) -> Path:
    """将剖析结果写入 `.game-agent/profile.yaml`（或指定路径）。"""
    target = (
        Path(output_path)
        if output_path is not None
        else Path(project_path).resolve() / ".game-agent" / "profile.yaml"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = yaml.safe_dump(profile, allow_unicode=True, sort_keys=False)
    # 锁内原子替换，避免并行波次同时覆写 profile.yaml 时在 Windows 触发 PermissionError。
    with _PROFILE_WRITE_LOCK:
        fd, tmp_name = tempfile.mkstemp(prefix="profile-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw)
            os.replace(tmp_name, target)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    return target
