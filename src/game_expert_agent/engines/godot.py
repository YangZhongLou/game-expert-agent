"""Godot（3.x / 4.x）引擎适配器：解析 project.godot、addons、C# .csproj 与 headless 检查。"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import (
    EngineDetection,
    GuardrailSpec,
    detect_vcs,
    diagnose_log_file,
    list_process_pids,
    load_engine_manifest,
    merge_guardrail_specs,
    parse_generic_build_log,
    resolve_manifest_log_path,
    run_manifest_command,
    run_subprocess,
)

_IGNORED_DIRS = frozenset({".godot", ".import", ".mono", "build", ".git", ".svn", ".game-agent"})
_SOURCE_EXTS = frozenset({".gd", ".cs", ".gdshader"})
_FEATURES_RE = re.compile(r"PackedStringArray\(([^)]*)\)")

_BASE_GUARDRAIL = GuardrailSpec(
    protected_dirs=frozenset({".godot", ".import", ".mono", "build", ".git", ".svn"}),
    sidecar_extensions=frozenset({".import", ".uid"}),
    serialized_asset_extensions=frozenset({".scn", ".res", ".ctex", ".stex", ".sample"}),
    protected_wipe_roots=frozenset({"scenes", "scripts", "addons", "assets", "src"}),
    private_path_prefixes=("res://", "scripts/", "scenes/", "addons/"),
)


class GodotAdapter:
    """Godot 3.x / 4.x 引擎适配器。"""

    engine_id = "godot"
    display_name = "Godot"
    priority = 90

    def detect(self, project_root: Path) -> EngineDetection:
        if (project_root / "project.godot").is_file():
            return EngineDetection(
                matched=True,
                engine_id=self.engine_id,
                confidence=1.0,
                auto_hook=True,
                reason="project.godot",
            )
        return EngineDetection(matched=False, engine_id=self.engine_id)

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(self, project_root: Path, **_kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        meta = _parse_project_godot(root / "project.godot")
        addons = _scan_addons(root)
        csprojs = [p.relative_to(root).as_posix() for p in sorted(root.glob("*.csproj"))]
        source_count, scene_count = _count_files(root)
        exe = _find_godot_executable()

        test_runners: list[str] = []
        addon_names_lower = [a["name"].lower() for a in addons]
        if any("gut" in n for n in addon_names_lower):
            test_runners.append("gut")
        if any("gdunit" in n for n in addon_names_lower):
            test_runners.append("gdunit4")
        if csprojs:
            test_runners.append("dotnet")

        l1_mcp = ["godot_mcp"] if any("mcp" in n for n in addon_names_lower) else []
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

        return {
            "schema_version": 2,
            "engine": self.engine_id,
            "engine_display_name": self.display_name,
            "engine_version": meta.get("version"),
            "project_root": root.as_posix(),
            "project_name": meta.get("name") or root.name,
            "executable": exe,
            "stack": {
                "render_pipeline": meta.get("renderer") or "forward_plus",
                "languages": ["gdscript", "csharp"] if csprojs else ["gdscript"],
                "test_runners": test_runners,
                "autoloads": meta.get("autoloads") or [],
            },
            "vcs": detect_vcs(root),
            "l1_mcp": l1_mcp,
            "default_verify_channel": "L1_MCP" if l1_mcp else "L0_BATCHMODE",
            "modules": addons,
            "godot": {
                "config_version": meta.get("config_version"),
                "features": meta.get("features") or [],
                "main_scene": meta.get("main_scene"),
                "csprojs": csprojs,
                "scene_count": scene_count,
            },
            "stats": {
                "total_source_files": source_count,
                "module_count": len(addons),
                "scan_duration_ms": elapsed_ms,
            },
        }

    def inspect_lock(self, project_root: Path) -> dict[str, Any]:
        names = (
            ["Godot.exe", "godot.exe", "godot4.exe"]
            if sys.platform == "win32"
            else ["godot", "godot4", "Godot"]
        )
        pids = list_process_pids(names)
        status = "editor_running" if pids else "free"
        rec = (
            "检测到运行中的 Godot 进程，执行 headless 校验前请确认不会冲突。"
            if pids
            else "未检测到运行中的 Godot 进程，可安全执行离线校验。"
        )
        return {
            "engine": self.engine_id,
            "lockfile_exists": False,
            "lockfile_path": None,
            "lockfile_held": False,
            "running_pids": pids,
            "status": status,
            "recommendation": rec,
        }

    def diagnose_log(
        self,
        project_root: Path,
        log_path: str | Path | None = None,
        max_errors: int = 50,
    ) -> dict[str, Any]:
        root = project_root.resolve()
        manifest = load_engine_manifest(root)
        resolved = _locate_godot_log(root, log_path, manifest)
        return diagnose_log_file(resolved, manifest, max_errors=max_errors)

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

        custom_cmd = manifest.get("compile_command") if normalized == "compile" else manifest.get("test_command")
        if isinstance(custom_cmd, str) and custom_cmd.strip():
            res = run_manifest_command(
                root,
                custom_cmd.strip(),
                f"godot_{normalized}.log",
                timeout_sec=timeout_sec,
                extra_error_patterns=manifest.get("error_patterns") or (),
            )
            res["engine"] = self.engine_id
            res["lock"] = lock
            return res

        exe = str(executable) if executable else _find_godot_executable()
        if not exe:
            return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}

        log_file = root / ".game-agent" / "logs" / f"godot_{normalized}.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.unlink(missing_ok=True)

        if normalized == "compile":
            cmd = [exe, "--headless", "--path", str(root), "--quit"]
        elif (root / "addons" / "gut").is_dir():
            cmd = [exe, "--headless", "--path", str(root), "-s", "addons/gut/gut_cmdln.gd", "-gexit"]
        elif any(root.glob("*.csproj")):
            cmd = ["dotnet", "test"]
        else:
            cmd = [exe, "--headless", "--path", str(root), "--quit"]

        exit_code, timed_out, duration_sec, stdout, stderr = run_subprocess(cmd, root, timeout_sec)
        combined = "\n".join(p for p in (stdout.strip(), stderr.strip()) if p)
        log_file.write_text(combined + ("\n" if combined else ""), encoding="utf-8")
        diagnosis = parse_generic_build_log(combined, extra_error_patterns=manifest.get("error_patterns") or ())
        diagnosis["log_path"] = log_file.as_posix()
        diagnosis["truncated"] = False
        ok = not timed_out and exit_code == 0 and bool(diagnosis["ok"])
        status = "timeout" if timed_out else ("ok" if ok else (diagnosis["status"] if not diagnosis["ok"] else "failed"))
        return {
            "ok": ok,
            "status": status,
            "engine": self.engine_id,
            "lock": lock,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_sec": duration_sec,
            "command": cmd,
            "log_path": log_file.as_posix(),
            "diagnosis": diagnosis,
        }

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
        return ["common/core", "godot/core"]


def _parse_project_godot(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    section = ""
    meta: dict[str, Any] = {"autoloads": [], "features": []}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if section == "" and key == "config_version":
            meta["config_version"] = value
            if value == "4":
                meta.setdefault("version", "3.x")
        elif section == "application" and key == "config/name":
            meta["name"] = value.strip('"')
        elif section == "application" and key == "run/main_scene":
            meta["main_scene"] = value.strip('"')
        elif section == "application" and key == "config/features":
            m = _FEATURES_RE.search(value)
            features = [item.strip().strip('"') for item in m.group(1).split(",") if item.strip()] if m else []
            meta["features"] = features
            for feat in features:
                if re.match(r"^\d+\.\d+", feat):
                    meta["version"] = feat
                    break
        elif section == "rendering" and key == "renderer/rendering_method":
            meta["renderer"] = value.strip('"')
        elif section == "autoload":
            meta["autoloads"].append(key)
    return meta


def _scan_addons(root: Path) -> list[dict[str, Any]]:
    addons_dir = root / "addons"
    if not addons_dir.is_dir():
        return []
    modules: list[dict[str, Any]] = []
    for entry in sorted(addons_dir.iterdir()):
        if not entry.is_dir():
            continue
        cfg = entry / "plugin.cfg"
        modules.append(
            {
                "name": entry.name,
                "path": cfg.relative_to(root).as_posix() if cfg.is_file() else entry.relative_to(root).as_posix(),
                "directory": entry.relative_to(root).as_posix(),
                "is_editor": cfg.is_file(),
                "references": [],
                "file_count": 0,
            }
        )
    return modules


def _count_files(root: Path) -> tuple[int, int]:
    source_count = 0
    scene_count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS]
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in _SOURCE_EXTS:
                source_count += 1
            elif ext == ".tscn":
                scene_count += 1
    return source_count, scene_count


def _find_godot_executable() -> str | None:
    env_exe = os.environ.get("GODOT_EXECUTABLE", "").strip()
    if env_exe and Path(env_exe).is_file():
        return Path(env_exe).as_posix()
    for name in ("godot4", "godot"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _locate_godot_log(root: Path, explicit_path: str | Path | None, manifest: dict[str, Any]) -> Path | None:
    if resolved := resolve_manifest_log_path(root, explicit_path, manifest):
        return resolved
    meta = _parse_project_godot(root / "project.godot")
    app_name = meta.get("name") or root.name
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) / "Godot" / "app_userdata" / app_name / "logs" / "godot.log" if appdata else None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Godot" / "app_userdata" / app_name / "logs" / "godot.log"
    return Path.home() / ".local" / "share" / "godot" / "app_userdata" / app_name / "logs" / "godot.log"
