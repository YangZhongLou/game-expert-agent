"""Cocos Creator（2.x / 3.x）引擎适配器。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import (
    EngineDetection,
    GuardrailSpec,
    detect_js_package_manager,
    detect_vcs,
    diagnose_log_file,
    list_process_pids,
    load_engine_manifest,
    merge_guardrail_specs,
    read_package_json,
    resolve_manifest_log_path,
    run_manifest_command,
)

_IGNORED_DIRS = frozenset(
    {"library", "temp", "local", "profiles", "build", "node_modules", ".git", ".svn", ".game-agent"}
)
_SOURCE_EXTS = frozenset({".ts", ".js"})

_BASE_GUARDRAIL = GuardrailSpec(
    protected_dirs=frozenset({"library", "temp", "local", "profiles", "build", "node_modules", ".git", ".svn"}),
    sidecar_extensions=frozenset({".meta"}),
    serialized_asset_extensions=frozenset({".scene", ".fire", ".prefab", ".anim", ".mtl", ".pmtl"}),
    protected_wipe_roots=frozenset({"assets", "settings"}),
    private_path_prefixes=("assets/",),
)


class CocosAdapter:
    """Cocos Creator 2.x / 3.x 工程适配器。"""

    engine_id = "cocos"
    display_name = "Cocos Creator"
    priority = 85

    def detect(self, project_root: Path) -> EngineDetection:
        # Windows 文件系统大小写不敏感，必须先排除 Unity 的 Assets/ + ProjectSettings/。
        if (project_root / "ProjectSettings").is_dir():
            return EngineDetection(matched=False, engine_id=self.engine_id)
        if not (project_root / "assets").is_dir():
            return EngineDetection(matched=False, engine_id=self.engine_id)

        pkg = read_package_json(project_root)
        has_creator = isinstance(pkg.get("creator"), dict)
        has_project_json = (project_root / "project.json").is_file()
        has_settings = (project_root / "settings").is_dir()
        if has_creator or has_project_json or has_settings:
            return EngineDetection(
                matched=True,
                engine_id=self.engine_id,
                confidence=0.95,
                auto_hook=True,
                reason="Cocos Creator marker (package.json creator / project.json / settings)",
            )
        return EngineDetection(matched=False, engine_id=self.engine_id)

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(self, project_root: Path, **_kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        pkg = read_package_json(root)
        legacy = _read_json(root / "project.json")
        creator_info = pkg.get("creator") if isinstance(pkg.get("creator"), dict) else {}
        version = str(creator_info.get("version") or legacy.get("version") or "").strip() or None
        pm = detect_js_package_manager(root)
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        source_count, scene_count, effect_count = _scan_assets(root)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

        return {
            "schema_version": 2,
            "engine": self.engine_id,
            "engine_display_name": self.display_name,
            "engine_version": version,
            "project_root": root.as_posix(),
            "project_name": str(pkg.get("name") or legacy.get("name") or root.name),
            "executable": None,
            "stack": {
                "language": "typescript" if (root / "tsconfig.json").is_file() else "javascript",
                "package_manager": pm,
                "scripts": sorted(scripts.keys()),
            },
            "vcs": detect_vcs(root),
            "l1_mcp": [],
            "default_verify_channel": "L0_BATCHMODE",
            "modules": [],
            "cocos": {
                "version": version,
                "major": "3.x" if creator_info else ("2.x" if legacy else "unknown"),
                "scene_count": scene_count,
                "effect_count": effect_count,
            },
            "stats": {
                "total_source_files": source_count,
                "module_count": 0,
                "scan_duration_ms": elapsed_ms,
            },
        }

    def inspect_lock(self, project_root: Path) -> dict[str, Any]:
        names = ["CocosCreator.exe"] if sys.platform == "win32" else ["CocosCreator"]
        pids = list_process_pids(names)
        status = "editor_running" if pids else "free"
        return {
            "engine": self.engine_id,
            "lockfile_exists": False,
            "lockfile_path": None,
            "lockfile_held": False,
            "running_pids": pids,
            "status": status,
            "recommendation": "检测到 Cocos Creator 正在运行。" if pids else "未检测到运行中的 Cocos Creator 进程。",
        }

    def diagnose_log(
        self,
        project_root: Path,
        log_path: str | Path | None = None,
        max_errors: int = 50,
    ) -> dict[str, Any]:
        root = project_root.resolve()
        manifest = load_engine_manifest(root)
        return diagnose_log_file(resolve_manifest_log_path(root, log_path, manifest), manifest, max_errors=max_errors)

    def batch_check(
        self,
        project_root: Path,
        mode: str = "compile",
        *,
        executable: str | Path | None = None,
        test_filter: str | None = None,
        timeout_sec: int = 600,
    ) -> dict[str, Any]:
        root = project_root.resolve()
        manifest = load_engine_manifest(root)
        normalized = mode.strip().lower()
        lock = self.inspect_lock(root)

        cmd = manifest.get("compile_command") if normalized == "compile" else manifest.get("test_command")
        inferred = False
        if not (isinstance(cmd, str) and cmd.strip()):
            inferred = True
            pkg = read_package_json(root)
            scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
            pm = detect_js_package_manager(root)
            local_tsc = root / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
            if normalized == "compile":
                if "build" in scripts:
                    cmd = f"{pm} run build"
                elif (root / "tsconfig.json").is_file():
                    cmd = f"{local_tsc.as_posix()} --noEmit" if local_tsc.is_file() else "npx tsc --noEmit"
            elif "test" in scripts:
                cmd = f"{pm} test"

        if not cmd:
            return {"ok": False, "status": "no_command_configured", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}

        if inferred:
            first_token = cmd.split()[0]
            if not (Path(first_token).is_file() or shutil.which(first_token)):
                return {
                    "ok": False,
                    "status": "engine_not_found",
                    "engine": self.engine_id,
                    "lock": lock,
                    "command": [cmd],
                    "log_path": None,
                    "diagnosis": None,
                    "message": f"未在 PATH 或本地 node_modules/.bin 找到 `{first_token}`，请先安装 Node/包管理器或在 engine.yaml 显式配置命令。",
                }

        res = run_manifest_command(
            root,
            cmd,
            f"cocos_{normalized}.log",
            timeout_sec=timeout_sec,
            extra_error_patterns=manifest.get("error_patterns") or (),
        )
        res["engine"] = self.engine_id
        res["lock"] = lock
        return res

    def qa_scan(
        self,
        project_root: Path,
        files: Sequence[str],
        *,
        profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from game_expert_agent.qa_static import scan_touched_files

        return scan_touched_files(project_root, files, engine=self.engine_id, profile=profile)

    def select_packs(self, profile: dict[str, Any]) -> list[str]:
        return ["common/core", "cocos/core"]


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _scan_assets(root: Path) -> tuple[int, int, int]:
    assets_dir = root / "assets"
    if not assets_dir.is_dir():
        return 0, 0, 0
    src = scenes = effects = 0
    for dirpath, dirnames, filenames in os.walk(assets_dir):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS]
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in _SOURCE_EXTS:
                src += 1
            elif ext in (".scene", ".fire"):
                scenes += 1
            elif ext == ".effect":
                effects += 1
    return src, scenes, effects
