"""Unreal Engine（UE4/UE5）适配器：解析 .uproject / .Build.cs / DefaultEngine.ini 与 Saved/Logs。"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import (
    EngineDetection,
    GuardrailSpec,
    detect_vcs,
    diagnose_log_file,
    is_lockfile_held,
    list_process_pids,
    load_engine_manifest,
    merge_guardrail_specs,
    resolve_manifest_log_path,
    run_manifest_command,
    run_subprocess,
)

_IGNORED_DIRS = frozenset(
    {"Binaries", "Intermediate", "Saved", "DerivedDataCache", ".git", ".svn", ".vs", ".idea", ".game-agent"}
)
_DEP_BLOCK_RE = re.compile(
    r"(?:Public|Private)DependencyModuleNames\.(?:AddRange|Add)\s*\([^;]+;", re.DOTALL
)
_QUOTED_STR_RE = re.compile(r'"([A-Za-z0-9_]+)"')
_SOURCE_EXTS = frozenset({".h", ".hpp", ".cpp", ".cc", ".cs"})

_BASE_GUARDRAIL = GuardrailSpec(
    protected_dirs=frozenset(
        {"binaries", "intermediate", "saved", "deriveddatacache", ".vs", ".idea", ".git", ".svn"}
    ),
    sidecar_extensions=frozenset(),
    serialized_asset_extensions=frozenset({".uasset", ".umap", ".ubulk", ".uexp", ".uptnl"}),
    protected_wipe_roots=frozenset({"content", "source", "config", "plugins"}),
    private_path_prefixes=("source/", "content/", "plugins/"),
)


class UnrealAdapter:
    """Unreal Engine 4 / 5 工程适配器。"""

    engine_id = "unreal"
    display_name = "Unreal Engine"
    priority = 90

    def detect(self, project_root: Path) -> EngineDetection:
        uprojects = sorted(project_root.glob("*.uproject"))
        if uprojects:
            return EngineDetection(
                matched=True,
                engine_id=self.engine_id,
                confidence=1.0,
                auto_hook=True,
                reason=uprojects[0].name,
            )
        return EngineDetection(matched=False, engine_id=self.engine_id)

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(self, project_root: Path, **_kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        uprojects = sorted(root.glob("*.uproject"))
        uproject_path = uprojects[0] if uprojects else None
        uproject_data = _read_json(uproject_path) if uproject_path else {}

        version = str(uproject_data.get("EngineAssociation") or "").strip() or None
        enabled_plugins = [
            str(p.get("Name"))
            for p in (uproject_data.get("Plugins") or [])
            if isinstance(p, dict) and p.get("Name") and p.get("Enabled", True)
        ]
        modules, source_count = _scan_source_and_plugins(root, uproject_data)
        render_info = _parse_default_engine_ini(root)
        ue_root = _find_unreal_root(version)
        l1_mcp = _detect_l1_mcp(enabled_plugins, modules)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

        return {
            "schema_version": 2,
            "engine": self.engine_id,
            "engine_display_name": self.display_name,
            "engine_version": version,
            "project_root": root.as_posix(),
            "project_name": uproject_path.stem if uproject_path else root.name,
            "executable": _resolve_editor_cmd(ue_root).as_posix() if ue_root else None,
            "stack": {
                "render_pipeline": "lumen" if render_info.get("dynamic_gi") else "default",
                "nanite": bool(render_info.get("nanite")),
                "default_rhi": render_info.get("default_rhi"),
                "enabled_plugins": enabled_plugins,
            },
            "vcs": detect_vcs(root),
            "l1_mcp": l1_mcp,
            "default_verify_channel": "L1_MCP" if l1_mcp else "L0_BATCHMODE",
            "modules": modules,
            "unreal": {
                "uproject": uproject_path.relative_to(root).as_posix() if uproject_path else None,
                "engine_association": version,
                "engine_root": ue_root.as_posix() if ue_root else None,
                "default_map": render_info.get("default_map"),
                "enabled_plugins": enabled_plugins,
            },
            "stats": {
                "total_source_files": source_count,
                "module_count": len(modules),
                "scan_duration_ms": elapsed_ms,
            },
        }

    def inspect_lock(self, project_root: Path) -> dict[str, Any]:
        root = project_root.resolve()
        proc_names = (
            ["UnrealEditor.exe", "UE4Editor.exe", "UnrealBuildTool.exe"]
            if sys.platform == "win32"
            else ["UnrealEditor", "UE4Editor", "UnrealBuildTool"]
        )
        pids = list_process_pids(proc_names)
        lockfile = root / "Intermediate" / "Build" / ".ubtlock"
        exists = lockfile.is_file()
        held = is_lockfile_held(lockfile) if exists else False
        if held or pids:
            status = "editor_running"
            rec = "检测到 Unreal Editor 或 UBT 正在运行，请确认无冲突后再执行离线构建。"
        elif exists:
            status = "stale_lockfile"
            rec = "检测到未占用的残留 .ubtlock，可确认无构建进程后继续。"
        else:
            status = "free"
            rec = "未检测到运行中的 Unreal 进程或构建锁。"
        return {
            "engine": self.engine_id,
            "lockfile_exists": exists,
            "lockfile_path": lockfile.as_posix(),
            "lockfile_held": held,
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
        resolved = _locate_unreal_log(root, log_path, manifest)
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
                f"unreal_{normalized}.log",
                timeout_sec=timeout_sec,
                extra_error_patterns=manifest.get("error_patterns") or (),
            )
            res["engine"] = self.engine_id
            res["lock"] = lock
            return res

        uprojects = sorted(root.glob("*.uproject"))
        if not uprojects:
            return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}

        uproject = uprojects[0]
        ue_root = Path(executable).resolve() if executable else _find_unreal_root(
            str(_read_json(uproject).get("EngineAssociation") or "").strip() or None
        )
        if ue_root is None or not ue_root.exists():
            return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}

        log_file = root / ".game-agent" / "logs" / f"unreal_{normalized}.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.unlink(missing_ok=True)

        if normalized == "compile":
            ubt = _resolve_ubt_script(ue_root)
            if not ubt.is_file():
                return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}
            platform = "Win64" if sys.platform == "win32" else ("Mac" if sys.platform == "darwin" else "Linux")
            cmd = [str(ubt), f"{uproject.stem}Editor", platform, "Development", f"-Project={uproject}", "-WaitMutex", "-FromMsBuild"]
        else:
            editor_cmd = _resolve_editor_cmd(ue_root)
            if not editor_cmd.is_file():
                return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}
            exec_cmds = f"Automation RunTests {test_filter or ''}; Quit".strip()
            cmd = [str(editor_cmd), str(uproject), "-unattended", "-nop4", "-nosplash", "-nullrhi", f"-ExecCmds={exec_cmds}", f"-abslog={log_file}"]

        exit_code, timed_out, duration_sec, stdout, stderr = run_subprocess(cmd, root, timeout_sec)
        if not log_file.is_file():
            log_file.write_text(f"{stdout}\n{stderr}".strip() + "\n", encoding="utf-8")
        diagnosis = self.diagnose_log(root, log_path=log_file)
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
        return ["common/core", "unreal/core"]


def _read_json(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _scan_source_and_plugins(root: Path, uproject_data: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    modules: list[dict[str, Any]] = []
    source_count = 0
    seen_names: set[str] = set()

    for base in (root / "Source", root / "Plugins"):
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS]
            current = Path(dirpath)
            for fname in filenames:
                fpath = current / fname
                if fpath.suffix.lower() in _SOURCE_EXTS:
                    source_count += 1
                if fname.endswith(".Build.cs"):
                    mod_name = fname[: -len(".Build.cs")]
                    refs = _parse_build_cs_refs(fpath)
                    is_editor = "editor" in mod_name.lower() or "unrealed" in {r.lower() for r in refs}
                    modules.append(
                        {
                            "name": mod_name,
                            "path": fpath.relative_to(root).as_posix(),
                            "directory": current.relative_to(root).as_posix(),
                            "is_editor": is_editor,
                            "references": refs,
                            "file_count": 0,
                        }
                    )
                    seen_names.add(mod_name)

    for entry in uproject_data.get("Modules") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("Name") or "").strip()
        if not name or name in seen_names:
            continue
        mod_type = str(entry.get("Type") or "").lower()
        modules.append(
            {
                "name": name,
                "path": "",
                "directory": f"Source/{name}",
                "is_editor": "editor" in mod_type,
                "references": [str(r) for r in (entry.get("AdditionalDependencies") or [])],
                "file_count": 0,
            }
        )
    modules.sort(key=lambda m: m["name"])
    return modules, source_count


def _parse_build_cs_refs(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    refs: list[str] = []
    seen: set[str] = set()
    for block in _DEP_BLOCK_RE.findall(text):
        for name in _QUOTED_STR_RE.findall(block):
            if name not in seen:
                seen.add(name)
                refs.append(name)
    return refs


def _parse_default_engine_ini(root: Path) -> dict[str, Any]:
    ini_file = root / "Config" / "DefaultEngine.ini"
    if not ini_file.is_file():
        return {}
    text = ini_file.read_text(encoding="utf-8-sig", errors="replace")
    info: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("GameDefaultMap="):
            info["default_map"] = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("DefaultGraphicsRHI="):
            info["default_rhi"] = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("r.DynamicGlobalIlluminationMethod="):
            info["dynamic_gi"] = stripped.split("=", 1)[1].strip() != "0"
        elif stripped.startswith("r.Nanite.ProjectEnabled="):
            info["nanite"] = stripped.split("=", 1)[1].strip().lower() in ("true", "1")
    return info


def _detect_l1_mcp(enabled_plugins: Sequence[str], modules: Sequence[dict[str, Any]]) -> list[str]:
    detected: list[str] = []
    all_names = [p.lower() for p in enabled_plugins] + [m["name"].lower() for m in modules]
    if any("unrealmcp" in n or "unreal_mcp" in n or "mcp" == n for n in all_names):
        detected.append("unreal_mcp")
    if any("pythonscriptplugin" in n for n in all_names):
        detected.append("ue_python_script")
    return detected


def _locate_unreal_log(root: Path, explicit_path: str | Path | None, manifest: dict[str, Any]) -> Path | None:
    if resolved := resolve_manifest_log_path(root, explicit_path, manifest):
        return resolved
    logs_dir = root / "Saved" / "Logs"
    if not logs_dir.is_dir():
        return None
    uprojects = sorted(root.glob("*.uproject"))
    if uprojects:
        preferred = logs_dir / f"{uprojects[0].stem}.log"
        if preferred.is_file():
            return preferred
    logs = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0] if logs else None


def _find_unreal_root(association: str | None) -> Path | None:
    env_dir = os.environ.get("UNREAL_ENGINE_DIR", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir)
    if not association:
        return None
    candidates: list[Path] = []
    if sys.platform == "win32":
        candidates.append(Path(f"C:/Program Files/Epic Games/UE_{association}"))
    elif sys.platform == "darwin":
        candidates.append(Path(f"/Users/Shared/Epic Games/UE_{association}"))
    else:
        candidates.append(Path.home() / f"UnrealEngine_{association}")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def _resolve_ubt_script(ue_root: Path) -> Path:
    if sys.platform == "win32":
        return ue_root / "Engine" / "Build" / "BatchFiles" / "Build.bat"
    return ue_root / "Engine" / "Build" / "BatchFiles" / "Mac" / "Build.sh" if sys.platform == "darwin" else ue_root / "Engine" / "Build" / "BatchFiles" / "Linux" / "Build.sh"


def _resolve_editor_cmd(ue_root: Path) -> Path:
    if sys.platform == "win32":
        return ue_root / "Engine" / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe"
    if sys.platform == "darwin":
        return ue_root / "Engine" / "Binaries" / "Mac" / "UnrealEditor-Cmd"
    return ue_root / "Engine" / "Binaries" / "Linux" / "UnrealEditor-Cmd"
