"""Three.js / WebGL / R3F（React Three Fiber）引擎适配器。"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import (
    EngineDetection,
    GuardrailSpec,
    detect_js_package_manager,
    detect_vcs,
    diagnose_log_file,
    inspect_manifest_lock,
    load_engine_manifest,
    merge_guardrail_specs,
    read_package_json,
    resolve_manifest_log_path,
    run_manifest_command,
)

_IGNORED_DIRS = frozenset(
    {"node_modules", "dist", "build", ".vite", ".next", ".nuxt", "coverage", ".git", ".svn", ".game-agent"}
)
_THREE_TRIGGER_DEPS = ("three", "@react-three/fiber", "@tresjs/core", "@threlte/core")
_SOURCE_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".glsl", ".wgsl", ".vert", ".frag"})
_ASSET_EXTS = frozenset({".glb", ".gltf", ".fbx", ".obj", ".hdr", ".exr", ".ktx2", ".wasm"})

_BASE_GUARDRAIL = GuardrailSpec(
    protected_dirs=frozenset({"node_modules", "dist", "build", ".vite", ".next", ".nuxt", "coverage", ".git", ".svn"}),
    sidecar_extensions=frozenset(),
    serialized_asset_extensions=frozenset({".glb", ".fbx", ".bin", ".ktx2", ".basis", ".draco", ".hdr", ".exr", ".wasm"}),
    protected_wipe_roots=frozenset({"src", "public", "assets"}),
    private_path_prefixes=("src/", "public/", "assets/"),
)


class ThreeJsAdapter:
    """Three.js / WebGL / React Three Fiber 适配器。"""

    engine_id = "threejs"
    display_name = "Three.js"
    priority = 80

    def detect(self, project_root: Path) -> EngineDetection:
        pkg = read_package_json(project_root)
        deps = _merged_deps(pkg)
        matched_dep = next((d for d in _THREE_TRIGGER_DEPS if d in deps), None)
        if matched_dep:
            return EngineDetection(
                matched=True,
                engine_id=self.engine_id,
                confidence=0.95,
                auto_hook=True,
                sub_engine="react-three-fiber" if "@react-three/fiber" in deps else "threejs",
                reason=f"package.json dep `{matched_dep}`",
            )
        return EngineDetection(matched=False, engine_id=self.engine_id)

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(self, project_root: Path, **_kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        pkg = read_package_json(root)
        deps = _merged_deps(pkg)
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        pm = detect_js_package_manager(root)

        wrappers: list[str] = []
        if "@react-three/fiber" in deps:
            wrappers.append("react-three-fiber")
        if "@react-three/drei" in deps:
            wrappers.append("drei")
        if "@tresjs/core" in deps:
            wrappers.append("tresjs")
        if "@threlte/core" in deps:
            wrappers.append("threlte")
        if not wrappers:
            wrappers.append("vanilla-three")

        physics: list[str] = []
        if "@dimforge/rapier3d" in deps or "@react-three/rapier" in deps:
            physics.append("rapier")
        if "cannon-es" in deps:
            physics.append("cannon-es")
        if "ammo.js" in deps:
            physics.append("ammo")

        bundler = next(
            (name for name in ("vite", "webpack", "next", "parcel", "rollup") if name in deps),
            "unknown",
        )
        test_runners = [name for name in ("vitest", "jest", "playwright", "@playwright/test") if name in deps]
        source_count, shader_count, asset_count = _scan_sources(root)
        has_ts = (root / "tsconfig.json").is_file() or "typescript" in deps
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

        return {
            "schema_version": 2,
            "engine": self.engine_id,
            "engine_display_name": self.display_name,
            "engine_version": deps.get("three") or None,
            "sub_engine": "react-three-fiber" if "react-three-fiber" in wrappers else "threejs",
            "project_root": root.as_posix(),
            "project_name": str(pkg.get("name") or root.name),
            "executable": pm,
            "stack": {
                "wrappers": wrappers,
                "physics": physics,
                "bundler": bundler,
                "language": "typescript" if has_ts else "javascript",
                "test_runners": test_runners,
                "package_manager": pm,
                "scripts": sorted(scripts.keys()),
            },
            "vcs": detect_vcs(root),
            "l1_mcp": [],
            "default_verify_channel": "L0_BATCHMODE",
            "modules": [],
            "threejs": {
                "three_version": deps.get("three"),
                "shader_count": shader_count,
                "asset_3d_count": asset_count,
                "has_typescript": has_ts,
            },
            "stats": {
                "total_source_files": source_count,
                "module_count": 0,
                "scan_duration_ms": elapsed_ms,
            },
        }

    def inspect_lock(self, project_root: Path) -> dict[str, Any]:
        root = project_root.resolve()
        manifest_lock = inspect_manifest_lock(root, load_engine_manifest(root))
        if manifest_lock is not None:
            manifest_lock["engine"] = self.engine_id
            return manifest_lock
        return {
            "engine": self.engine_id,
            "lockfile_exists": False,
            "lockfile_path": None,
            "lockfile_held": False,
            "running_pids": [],
            "status": "free",
            "recommendation": "Web/Three.js 工程无编辑器锁，可直接执行类型检查、构建或测试。",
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
            cmd = _infer_threejs_command(root, normalized, test_filter)
            inferred = True

        if not cmd:
            return {"ok": False, "status": "no_command_configured", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}

        if inferred:
            first_token = cmd.split()[0]
            local_bin = Path(first_token)
            if not (local_bin.is_file() or shutil.which(first_token)):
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
            f"threejs_{normalized}.log",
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
        names = ["common/core", "threejs/core"]
        wrappers = (profile.get("stack") or {}).get("wrappers") or []
        if "react-three-fiber" in wrappers:
            names.append("threejs/r3f")
        return names


def _merged_deps(pkg: dict[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        raw = pkg.get(section)
        if isinstance(raw, dict):
            for k, v in raw.items():
                merged.setdefault(str(k), str(v))
    return merged


def _scan_sources(root: Path) -> tuple[int, int, int]:
    source_count = shader_count = asset_count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".")]
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in _SOURCE_EXTS:
                source_count += 1
            if ext in (".glsl", ".wgsl", ".vert", ".frag"):
                shader_count += 1
            elif ext in _ASSET_EXTS:
                asset_count += 1
    return source_count, shader_count, asset_count


def _infer_threejs_command(root: Path, normalized: str, test_filter: str | None) -> str | None:
    pkg = read_package_json(root)
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    deps = _merged_deps(pkg)
    pm = detect_js_package_manager(root)
    local_tsc = root / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")

    if normalized == "compile":
        if "typecheck" in scripts:
            return f"{pm} run typecheck"
        if (root / "tsconfig.json").is_file() or "typescript" in deps:
            return f"{local_tsc.as_posix()} --noEmit" if local_tsc.is_file() else "npx tsc --noEmit"
        if "build" in scripts:
            return f"{pm} run build"
        return None

    if "test" in scripts:
        return f"{pm} test"
    if "vitest" in deps:
        return f"npx vitest run {test_filter}".strip() if test_filter else "npx vitest run"
    if "jest" in deps:
        return f"npx jest {test_filter}".strip() if test_filter else "npx jest"
    return None
