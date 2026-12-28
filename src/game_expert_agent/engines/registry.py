"""引擎适配器注册表：统一管理内置引擎与 `~/.game-agent/engines/*.py` 本地插件。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

from game_expert_agent.engines.base import EngineAdapter, EngineDetection, load_engine_manifest


def default_engines_dir(engines_dir: str | Path | None = None) -> Path:
    """解析本机自定义引擎适配器插件目录。"""
    if engines_dir is not None:
        return Path(engines_dir).resolve()
    env_dir = os.environ.get("GAME_AGENT_ENGINES_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".game-agent" / "engines").resolve()


def _builtin_adapters() -> list[EngineAdapter]:
    from game_expert_agent.engines.cocos import CocosAdapter
    from game_expert_agent.engines.generic import GenericAdapter
    from game_expert_agent.engines.godot import GodotAdapter
    from game_expert_agent.engines.threejs import ThreeJsAdapter
    from game_expert_agent.engines.unity import UnityAdapter
    from game_expert_agent.engines.unreal import UnrealAdapter

    return [
        UnityAdapter(),
        UnrealAdapter(),
        GodotAdapter(),
        CocosAdapter(),
        ThreeJsAdapter(),
        GenericAdapter(),
    ]


def _load_external_adapters(engines_dir: str | Path | None = None) -> list[EngineAdapter]:
    # 从仓库外目录动态加载自定义引擎适配器，避免私有引擎逻辑混入主仓库。
    if engines_dir is None and os.environ.get("GAME_AGENT_BUILTINS_ONLY") == "1":
        return []
    loaded: list[EngineAdapter] = []
    try:
        root = default_engines_dir(engines_dir)
        files = sorted(root.glob("*.py")) if root.is_dir() else []
    except OSError:
        return loaded

    for path in files:
        if path.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"game_agent_engine_{path.stem}", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            continue
        exported = getattr(mod, "ENGINE_ADAPTERS", None)
        if isinstance(exported, dict):
            candidates = list(exported.values())
        elif isinstance(exported, (list, tuple)):
            candidates = list(exported)
        else:
            continue
        for item in candidates:
            adapter = item() if isinstance(item, type) else item
            if getattr(adapter, "engine_id", None) and callable(getattr(adapter, "detect", None)):
                loaded.append(adapter)
    return loaded


def _all_adapters(engines_dir: str | Path | None = None) -> list[EngineAdapter]:
    by_id: dict[str, EngineAdapter] = {}
    for adapter in _builtin_adapters():
        by_id[adapter.engine_id.lower()] = adapter
    # 同名引擎允许用户插件覆盖内置适配器。
    for adapter in _load_external_adapters(engines_dir):
        by_id[adapter.engine_id.lower()] = adapter
    return sorted(by_id.values(), key=lambda a: (-int(getattr(a, "priority", 0)), a.engine_id))


def list_engines(engines_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """列出当前可用的全部引擎适配器元数据。"""
    return [
        {
            "engine_id": adapter.engine_id,
            "display_name": adapter.display_name,
            "priority": int(getattr(adapter, "priority", 0)),
        }
        for adapter in _all_adapters(engines_dir)
    ]


def get_engine_adapter(engine_id: str, engines_dir: str | Path | None = None) -> EngineAdapter:
    """按 ID 获取指定引擎适配器，未知 ID 抛出 ValueError。"""
    needle = engine_id.strip().lower()
    for adapter in _all_adapters(engines_dir):
        if adapter.engine_id.lower() == needle:
            return adapter
    choices = ", ".join(item["engine_id"] for item in list_engines(engines_dir))
    raise ValueError(f"不支持的引擎 ID：{engine_id}（可选：{choices}）")


def detect_engine(
    project_path: str | Path,
    explicit_engine: str | None = None,
    *,
    engines_dir: str | Path | None = None,
) -> tuple[EngineAdapter, EngineDetection]:
    """探测工程所属引擎并返回 `(适配器, 探测结果)`。"""
    root = Path(project_path).resolve()
    adapters = _all_adapters(engines_dir)
    by_id = {a.engine_id.lower(): a for a in adapters}

    if explicit_engine and explicit_engine.strip().lower() not in ("", "auto"):
        adapter = get_engine_adapter(explicit_engine, engines_dir=engines_dir)
        det = adapter.detect(root)
        return adapter, EngineDetection(
            matched=True,
            engine_id=adapter.engine_id,
            confidence=1.0,
            auto_hook=det.auto_hook,
            sub_engine=det.sub_engine,
            reason="explicit_engine",
        )

    manifest = load_engine_manifest(root)
    if manifest:
        requested = str(manifest.get("base_engine") or manifest.get("engine") or "").strip().lower()
        if requested and requested in by_id:
            adapter = by_id[requested]
            det = adapter.detect(root)
            return adapter, EngineDetection(
                matched=True,
                engine_id=adapter.engine_id,
                confidence=1.0,
                auto_hook=True,
                sub_engine=det.sub_engine or str(manifest.get("engine") or "").strip() or None,
                reason="engine_manifest",
            )
        generic = by_id["generic"]
        return generic, EngineDetection(
            matched=True,
            engine_id="generic",
            confidence=0.95,
            auto_hook=True,
            sub_engine=str(manifest.get("engine") or "custom").strip() or "custom",
            reason="engine_manifest",
        )

    best: tuple[EngineAdapter, EngineDetection] | None = None
    for adapter in adapters:
        det = adapter.detect(root)
        if not det.matched:
            continue
        if best is None or (det.confidence, adapter.priority) > (best[1].confidence, best[0].priority):
            best = (adapter, det)

    if best is not None:
        return best

    generic = by_id["generic"]
    return generic, EngineDetection(
        matched=True,
        engine_id="generic",
        confidence=0.1,
        auto_hook=False,
        sub_engine="generic",
        reason="fallback",
    )
