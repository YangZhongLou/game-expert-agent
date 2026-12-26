"""通用 / 自研引擎兜底适配器：覆盖 Bevy、Defold、LÖVE、Phaser、Babylon.js、PixiJS、PlayCanvas、Pygame 与任意自定义引擎。"""

from __future__ import annotations

import os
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
    {"node_modules", "target", "build", "dist", "out", "obj", "bin", ".vs", ".idea", ".git", ".svn", ".game-agent", "__pycache__"}
)
_SOURCE_EXTS = frozenset({".cpp", ".cc", ".h", ".hpp", ".cs", ".ts", ".tsx", ".js", ".jsx", ".rs", ".lua", ".py", ".gd", ".glsl", ".wgsl", ".hlsl"})
_AUTO_HOOK_SUB_ENGINES = frozenset({"bevy", "defold", "love2d", "phaser", "babylonjs", "pixijs", "playcanvas"})

_BASE_GUARDRAIL = GuardrailSpec(
    protected_dirs=frozenset({".git", ".svn", "node_modules", "target", "build", "dist", "out", "obj", "bin", ".vs", ".idea"}),
    sidecar_extensions=frozenset(),
    serialized_asset_extensions=frozenset(),
    protected_wipe_roots=frozenset(),
    private_path_prefixes=(),
)


class GenericAdapter:
    """任意自研引擎与次主流引擎的通用适配器（结合 `.game-agent/engine.yaml` 零代码扩展）。"""

    engine_id = "generic"
    display_name = "Generic / Custom Engine"
    priority = 10

    def detect(self, project_root: Path) -> EngineDetection:
        has_manifest = bool(load_engine_manifest(project_root)) or (project_root / ".game-agent" / "profile.yaml").is_file()
        sub_engine, reason = _detect_sub_engine(project_root)
        # 普通非游戏代码仓库默认不启用 PreToolUse，避免误伤日常开发。
        auto_hook = has_manifest or (sub_engine in _AUTO_HOOK_SUB_ENGINES)
        confidence = 0.85 if (has_manifest or sub_engine in _AUTO_HOOK_SUB_ENGINES) else (0.5 if sub_engine == "pygame" else 0.3)
        return EngineDetection(
            matched=project_root.is_dir(),
            engine_id=self.engine_id,
            confidence=confidence,
            auto_hook=auto_hook,
            sub_engine=sub_engine,
            reason=reason or ("engine.yaml" if has_manifest else "generic_fallback"),
        )

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(self, project_root: Path, **_kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        manifest = load_engine_manifest(root)
        sub_engine, _ = _detect_sub_engine(root)
        if manifest.get("engine"):
            sub_engine = str(manifest["engine"]).strip()

        build_system, default_compile, default_test = _detect_build_system(root)
        lang_counts, total_sources = _count_sources_by_ext(root)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

        return {
            "schema_version": 2,
            "engine": self.engine_id,
            "engine_display_name": str(manifest.get("display_name") or self.display_name),
            "engine_version": str(manifest.get("version") or "").strip() or None,
            "sub_engine": sub_engine,
            "project_root": root.as_posix(),
            "project_name": root.name,
            "executable": None,
            "stack": {
                "sub_engine": sub_engine,
                "build_system": build_system,
                "languages": sorted(lang_counts.keys()),
                "extra_packs": list(manifest.get("extra_packs") or []),
            },
            "vcs": detect_vcs(root),
            "l1_mcp": [],
            "default_verify_channel": "L0_BATCHMODE",
            "modules": [],
            "generic": {
                "has_engine_manifest": bool(manifest),
                "build_system": build_system,
                "compile_command": manifest.get("compile_command") or default_compile,
                "test_command": manifest.get("test_command") or default_test,
                "language_counts": lang_counts,
            },
            "stats": {
                "total_source_files": total_sources,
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
            "recommendation": "通用/自研引擎未配置工程锁，可直接执行构建或测试。",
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

        _, default_compile, default_test = _detect_build_system(root)
        if normalized == "compile":
            cmd = manifest.get("compile_command") or default_compile
        else:
            cmd = manifest.get("test_command") or default_test

        if not (isinstance(cmd, str) and cmd.strip()):
            return {
                "ok": False,
                "status": "no_command_configured",
                "engine": self.engine_id,
                "lock": lock,
                "command": [],
                "log_path": None,
                "diagnosis": None,
            }

        res = run_manifest_command(
            root,
            cmd.strip(),
            f"generic_{normalized}.log",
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
        names = ["common/core", "generic/core"]
        for pack in (profile.get("stack") or {}).get("extra_packs") or []:
            cleaned = str(pack).strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
        return names


def _detect_sub_engine(root: Path) -> tuple[str, str]:
    cargo = root / "Cargo.toml"
    if cargo.is_file():
        text = cargo.read_text(encoding="utf-8-sig", errors="replace").lower()
        if "bevy" in text:
            return "bevy", "Cargo.toml references bevy"

    if (root / "game.project").is_file():
        return "defold", "game.project"

    main_lua = root / "main.lua"
    if (root / "conf.lua").is_file() or (
        main_lua.is_file() and "love." in main_lua.read_text(encoding="utf-8-sig", errors="replace")
    ):
        return "love2d", "conf.lua / love.* in main.lua"

    pkg = read_package_json(root)
    if pkg:
        deps: set[str] = set()
        for sec in ("dependencies", "devDependencies"):
            raw = pkg.get(sec)
            if isinstance(raw, dict):
                deps.update(str(k).lower() for k in raw.keys())
        for name in ("phaser", "babylonjs", "pixijs", "playcanvas"):
            if name in deps or any(name.replace("js", "") in d and d.startswith("@" + name.replace("js", "")) for d in deps):
                return name, f"package.json dep {name}"
        if "@babylonjs/core" in deps:
            return "babylonjs", "package.json dep @babylonjs/core"
        if "pixi.js" in deps:
            return "pixijs", "package.json dep pixi.js"

    for py_manifest in ("pyproject.toml", "requirements.txt"):
        fpath = root / py_manifest
        if fpath.is_file() and "pygame" in fpath.read_text(encoding="utf-8-sig", errors="replace").lower():
            return "pygame", f"{py_manifest} references pygame"

    return "generic", ""


def _detect_build_system(root: Path) -> tuple[str, str | None, str | None]:
    if (root / "CMakeLists.txt").is_file():
        return "cmake", "cmake --build build", "ctest --test-dir build --output-on-failure"
    if (root / "Cargo.toml").is_file():
        return "cargo", "cargo check --all-targets", "cargo test"
    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        return "dotnet", "dotnet build", "dotnet test"
    if (root / "package.json").is_file():
        pkg = read_package_json(root)
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        pm = detect_js_package_manager(root)
        compile_cmd = f"{pm} run build" if "build" in scripts else None
        test_cmd = f"{pm} test" if "test" in scripts else None
        return "npm", compile_cmd, test_cmd
    if (root / "xmake.lua").is_file():
        return "xmake", "xmake", "xmake run test"
    if (root / "SConstruct").is_file():
        return "scons", "scons", None
    if (root / "Makefile").is_file():
        return "make", "make", "make test"
    if (root / "pyproject.toml").is_file():
        return "python", "python -m compileall -q .", "pytest -q"
    return "unknown", None, None


def _count_sources_by_ext(root: Path) -> tuple[dict[str, int], int]:
    counts: dict[str, int] = {}
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".")]
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in _SOURCE_EXTS:
                counts[ext] = counts.get(ext, 0) + 1
                total += 1
    return counts, total
