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
_EDITOR_MODULE_TYPES = ("editor", "uncookedonly", "developer")
_NETWORK_KEYWORDS = ("onlinesubsystem", "replicationgraph", "iriscore", "netcore")
_UE_TEST_COMPLETED_RE = re.compile(
    r"Test Completed\.\s+Result=\{(?P<result>[^}]+)\}\s+Name=\{(?P<name>[^}]+)\}\s+Path=\{(?P<path>[^}]+)\}"
)
_AUTOMATION_STATE_MAP = {
    "success": "Passed",
    "successwithwarnings": "Passed",
    "passed": "Passed",
    "fail": "Failed",
    "failed": "Failed",
    "inprocess": "Failed",
    "skipped": "Skipped",
    "notrun": "Skipped",
}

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
        root = project_root.resolve()
        uproject = _find_uproject(root, load_engine_manifest(root))
        if uproject is not None:
            return EngineDetection(
                matched=True,
                engine_id=self.engine_id,
                confidence=1.0,
                auto_hook=True,
                reason=uproject.relative_to(root).as_posix(),
            )
        return EngineDetection(matched=False, engine_id=self.engine_id)

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(self, project_root: Path, **_kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        manifest = load_engine_manifest(root)
        uproject_path = _find_uproject(root, manifest)
        ue_dir = uproject_path.parent if uproject_path else root
        uproject_data = _read_json(uproject_path) if uproject_path else {}

        version = str(uproject_data.get("EngineAssociation") or "").strip() or None
        enabled_plugins = [
            str(p.get("Name"))
            for p in (uproject_data.get("Plugins") or [])
            if isinstance(p, dict) and p.get("Name") and p.get("Enabled", True)
        ]
        modules, source_count = _scan_source_and_plugins(ue_dir, uproject_data, display_root=root)
        render_info = _parse_default_engine_ini(ue_dir)
        targets = _detect_targets(ue_dir)
        editor_target = _detect_editor_target_name(ue_dir, uproject_path) if uproject_path else None
        ue_root = _find_unreal_root(version, project_root=ue_dir)
        l1_mcp = _detect_l1_mcp(enabled_plugins, modules)
        stack_flags = _detect_ue_stack(ue_dir, enabled_plugins, modules, targets)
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
                **stack_flags,
                "extra_packs": list(manifest.get("extra_packs") or []),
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
                "targets": targets,
                "editor_target": editor_target,
                "live_coding_enabled": bool(render_info.get("live_coding_enabled")),
            },
            "stats": {
                "total_source_files": source_count,
                "module_count": len(modules),
                "scan_duration_ms": elapsed_ms,
            },
        }

    def inspect_lock(self, project_root: Path) -> dict[str, Any]:
        root = project_root.resolve()
        manifest = load_engine_manifest(root)
        uproject_path = _find_uproject(root, manifest)
        ue_dir = uproject_path.parent if uproject_path else root
        editor_names = ["UnrealEditor.exe", "UE4Editor.exe"] if sys.platform == "win32" else ["UnrealEditor", "UE4Editor"]
        ubt_names = ["UnrealBuildTool.exe"] if sys.platform == "win32" else ["UnrealBuildTool"]
        extra_procs = [str(n).strip() for n in (manifest.get("process_names") or []) if str(n).strip()]
        editor_pids = list_process_pids(list(dict.fromkeys([*editor_names, *[n for n in extra_procs if "buildtool" not in n.lower()]])))
        ubt_pids = list_process_pids(ubt_names)
        pids = list(dict.fromkeys([*editor_pids, *ubt_pids]))
        live_coding_enabled = bool(_parse_default_engine_ini(ue_dir).get("live_coding_enabled"))

        lock_candidates: list[Path] = [ue_dir / "Intermediate" / "Build" / ".ubtlock"]
        for raw_lock in manifest.get("lock_files") or []:
            rel = str(raw_lock).strip()
            if rel:
                cand = (root / rel).resolve()
                if cand not in lock_candidates:
                    lock_candidates.append(cand)
        lockfile = lock_candidates[0]
        exists = False
        held = False
        for cand in lock_candidates:
            if not cand.is_file():
                continue
            if not exists:
                lockfile = cand
                exists = True
            if is_lockfile_held(cand):
                lockfile = cand
                held = True
                break
        if ubt_pids:
            status = "editor_running"
            rec = "检测到 UnrealBuildTool 正在构建，请等待当前编译完成后再执行离线构建或测试。"
        elif (held or editor_pids) and live_coding_enabled:
            status = "editor_running"
            rec = "检测到 Unreal Editor 正在运行且开启了 Live Coding，离线 UBT 编译可能触发文件占用冲突；建议在编辑器内触发 Live Coding 或关闭编辑器后重试。"
        elif held or editor_pids:
            status = "editor_running"
            rec = "检测到 Unreal Editor 正在运行或构建锁被占用，请优先走 L1 MCP 或关闭编辑器后再执行离线构建/测试。"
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
            "editor_pids": editor_pids,
            "ubt_pids": ubt_pids,
            "live_coding_enabled": live_coding_enabled,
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
            if normalized != "compile":
                parsed_tr = parse_unreal_automation_results(log_path=res.get("log_path"))
                if parsed_tr["ok"]:
                    res["test_results"] = parsed_tr
            return res

        if lock["status"] == "editor_running" and not bool(manifest.get("allow_running_editor")):
            blocked: dict[str, Any] = {
                "ok": False,
                "status": "blocked_by_running_editor",
                "engine": self.engine_id,
                "lock": lock,
                "exit_code": None,
                "timed_out": False,
                "duration_sec": 0.0,
                "command": [],
                "log_path": None,
                "diagnosis": None,
                "recommendation": lock["recommendation"],
            }
            if normalized != "compile":
                blocked.update({"results_path": None, "test_results": None})
            return blocked

        uproject = _find_uproject(root, manifest)
        if uproject is None:
            return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None}

        ue_dir = uproject.parent
        ue_root = _resolve_ue_root_from_executable(executable) if executable else _find_unreal_root(
            str(_read_json(uproject).get("EngineAssociation") or "").strip() or None,
            project_root=ue_dir,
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
            target_name = _detect_editor_target_name(ue_dir, uproject)
            cmd = [str(ubt), target_name, platform, "Development", f"-Project={uproject}", "-WaitMutex", "-FromMsBuild"]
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

        editor_cmd = _resolve_editor_cmd(ue_root)
        if not editor_cmd.is_file():
            return {"ok": False, "status": "engine_not_found", "engine": self.engine_id, "lock": lock, "command": [], "log_path": None, "diagnosis": None, "results_path": None, "test_results": None}

        report_dir = root / ".game-agent" / "logs" / "ue_automation_report"
        report_dir.mkdir(parents=True, exist_ok=True)
        index_json = report_dir / "index.json"
        # 清理旧报告，防止启动失败或崩溃未覆写时误读上轮成功结果。
        index_json.unlink(missing_ok=True)

        filter_expr = test_filter.strip() if test_filter and test_filter.strip() else "Project"
        exec_cmds = f"Automation RunTests {filter_expr}; Quit"
        cmd = [
            str(editor_cmd),
            str(uproject),
            "-unattended",
            "-nop4",
            "-nosplash",
            "-nullrhi",
            f"-ExecCmds={exec_cmds}",
            f"-ReportExportPath={report_dir}",
            f"-abslog={log_file}",
        ]
        exit_code, timed_out, duration_sec, stdout, stderr = run_subprocess(cmd, root, timeout_sec)
        if not log_file.is_file():
            log_file.write_text(f"{stdout}\n{stderr}".strip() + "\n", encoding="utf-8")
        diagnosis = self.diagnose_log(root, log_path=log_file)
        test_results = parse_unreal_automation_results(report_dir, log_file)
        failed_count = test_results["summary"]["failed"]
        ok = (
            not timed_out
            and exit_code == 0
            and bool(test_results["ok"])
            and failed_count == 0
            and bool(diagnosis["ok"])
        )
        if timed_out:
            status = "timeout"
        elif ok:
            status = "ok"
        elif failed_count > 0:
            status = "test_failed"
        elif not diagnosis["ok"] and diagnosis["status"] != "not_found":
            status = diagnosis["status"]
        elif not test_results["ok"]:
            status = test_results["status"]
        else:
            status = "failed"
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
            "results_path": index_json.as_posix(),
            "diagnosis": diagnosis,
            "test_results": test_results,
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
        names = ["common/core", "unreal/core"]
        stack = profile.get("stack") or {}
        if stack.get("gas") or stack.get("networking"):
            names.append("unreal/gas-network")
        if stack.get("scripting_plugins"):
            names.append("unreal/scripting")
        for pack in stack.get("extra_packs") or []:
            cleaned = str(pack).strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
        return names


def parse_unreal_automation_results(
    report_dir: str | Path | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """解析 UE Automation 报告 index.json（优先）或回退解析日志中的 Test Completed 行。"""
    empty_summary = {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_sec": 0.0}
    index_file = Path(report_dir) / "index.json" if report_dir is not None else None
    report_path_str = index_file.as_posix() if index_file is not None else (Path(log_path).as_posix() if log_path is not None else None)
    json_invalid = False

    if index_file is not None and index_file.is_file():
        try:
            data = json.loads(index_file.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, json.JSONDecodeError):
            data = None
            json_invalid = True
        if isinstance(data, dict):
            cases: list[dict[str, Any]] = []
            for test in data.get("tests") or []:
                if not isinstance(test, dict):
                    continue
                state_key = str(test.get("state") or "").strip().lower()
                result = _AUTOMATION_STATE_MAP.get(state_key, str(test.get("state") or ""))
                fullname = str(test.get("fullTestPath") or test.get("testDisplayName") or "")
                name = str(test.get("testDisplayName") or fullname.rsplit(".", 1)[-1])
                err_msgs: list[str] = []
                for entry in test.get("entries") or []:
                    if not isinstance(entry, dict):
                        continue
                    event = entry.get("event") if isinstance(entry.get("event"), dict) else {}
                    if str(event.get("type") or "").strip().lower() != "error":
                        continue
                    msg = str(event.get("message") or "").strip()
                    fname = str(entry.get("filename") or "").strip()
                    lno = entry.get("lineNumber")
                    if fname:
                        err_msgs.append(f"{msg} ({fname}:{lno})" if lno else f"{msg} ({fname})")
                    elif msg:
                        err_msgs.append(msg)
                cases.append(
                    {
                        "fullname": fullname,
                        "name": name,
                        "result": result,
                        "duration_sec": _safe_float(test.get("duration")),
                        "message": "\n".join(err_msgs),
                        "stack_trace": "",
                    }
                )
            if cases:
                failed = sum(1 for c in cases if c["result"] == "Failed")
                summary = {
                    "total": len(cases),
                    "passed": sum(1 for c in cases if c["result"] == "Passed"),
                    "failed": failed,
                    "skipped": sum(1 for c in cases if c["result"] == "Skipped"),
                    "duration_sec": _safe_float(data.get("totalDuration"), sum(c["duration_sec"] for c in cases)),
                }
                return {
                    "ok": True,
                    "status": "ok" if failed == 0 else "test_failed",
                    "report_path": index_file.as_posix(),
                    "summary": summary,
                    "cases": cases,
                }
        elif data is not None:
            json_invalid = True

    if log_path is not None and Path(log_path).is_file():
        log_file = Path(log_path)
        text = log_file.read_text(encoding="utf-8-sig", errors="replace")
        log_cases: list[dict[str, Any]] = []
        for match in _UE_TEST_COMPLETED_RE.finditer(text):
            raw_res = match.group("result").strip()
            result = _AUTOMATION_STATE_MAP.get(raw_res.lower(), raw_res)
            log_cases.append(
                {
                    "fullname": match.group("path").strip(),
                    "name": match.group("name").strip(),
                    "result": result,
                    "duration_sec": 0.0,
                    "message": "",
                    "stack_trace": "",
                }
            )
        if log_cases:
            failed = sum(1 for c in log_cases if c["result"] == "Failed")
            summary = {
                "total": len(log_cases),
                "passed": sum(1 for c in log_cases if c["result"] == "Passed"),
                "failed": failed,
                "skipped": sum(1 for c in log_cases if c["result"] == "Skipped"),
                "duration_sec": 0.0,
            }
            return {
                "ok": True,
                "status": "ok" if failed == 0 else "test_failed",
                "report_path": log_file.as_posix(),
                "summary": summary,
                "cases": log_cases,
            }

    return {
        "ok": False,
        "status": "results_invalid" if json_invalid else "results_missing",
        "report_path": report_path_str,
        "summary": empty_summary,
        "cases": [],
    }


def _safe_float(raw: Any, default: float = 0.0) -> float:
    try:
        return round(float(raw), 4)
    except (TypeError, ValueError):
        return round(default, 4)


def _read_json(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _collect_module_types(root: Path, uproject_data: dict[str, Any]) -> dict[str, str]:
    """从 .uproject 与 Plugins/**/*.uplugin 收集模块真实 Type。"""
    module_types: dict[str, str] = {}
    for entry in uproject_data.get("Modules") or []:
        if isinstance(entry, dict) and entry.get("Name") and entry.get("Type"):
            module_types[str(entry["Name"]).strip()] = str(entry["Type"]).strip()

    plugins_dir = root / "Plugins"
    if not plugins_dir.is_dir():
        return module_types
    for dirpath, dirnames, filenames in os.walk(plugins_dir):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS]
        for fname in filenames:
            if not fname.endswith(".uplugin"):
                continue
            plugin_data = _read_json(Path(dirpath) / fname)
            for entry in plugin_data.get("Modules") or []:
                if isinstance(entry, dict) and entry.get("Name") and entry.get("Type"):
                    module_types.setdefault(str(entry["Name"]).strip(), str(entry["Type"]).strip())
    return module_types


def _find_uproject(project_root: Path, manifest: dict[str, Any] | None = None) -> Path | None:
    """按 manifest uproject_path -> 根目录 *.uproject -> 1 级子目录 *.uproject 顺序定位工程文件。"""
    root = project_root.resolve()
    if manifest:
        raw_path = str(manifest.get("uproject_path") or "").strip()
        if raw_path:
            cand = (root / raw_path).resolve()
            if cand.is_relative_to(root) and cand.is_file() and cand.suffix.lower() == ".uproject":
                return cand

    direct = sorted(root.glob("*.uproject"))
    if direct:
        return direct[0]

    sub_matches: list[Path] = []
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return None
    for child in children:
        if not child.is_dir() or child.name.startswith(".") or child.name in _IGNORED_DIRS:
            continue
        for uproj in sorted(child.glob("*.uproject")):
            if uproj.is_file():
                sub_matches.append(uproj)
    return sorted(sub_matches, key=lambda p: p.as_posix().lower())[0] if sub_matches else None


def _scan_source_and_plugins(
    root: Path,
    uproject_data: dict[str, Any],
    *,
    display_root: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    rel_base = display_root.resolve() if display_root is not None else root.resolve()
    modules: list[dict[str, Any]] = []
    source_count = 0
    seen_names: set[str] = set()
    module_types = _collect_module_types(root, uproject_data)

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
                    # 按 .uproject/.uplugin 的真实 Type 判定 Editor 模块，避免 if (Target.bBuildEditor) 引用 UnrealEd 误判。
                    if mod_name in module_types:
                        mod_type = module_types[mod_name].lower()
                        is_editor = any(k in mod_type for k in _EDITOR_MODULE_TYPES)
                    else:
                        is_editor = "editor" in mod_name.lower()
                    modules.append(
                        {
                            "name": mod_name,
                            "path": fpath.relative_to(rel_base).as_posix(),
                            "directory": current.relative_to(rel_base).as_posix(),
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
        fallback_dir = root / "Source" / name
        rel_dir = fallback_dir.relative_to(rel_base).as_posix() if fallback_dir.is_relative_to(rel_base) else f"Source/{name}"
        modules.append(
            {
                "name": name,
                "path": "",
                "directory": rel_dir,
                "is_editor": any(k in mod_type for k in _EDITOR_MODULE_TYPES),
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
        return {"live_coding_enabled": False}
    text = ini_file.read_text(encoding="utf-8-sig", errors="replace")
    info: dict[str, Any] = {"live_coding_enabled": False}
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().lower()
            continue
        if section == "/script/livecoding.livecodingsettings" and stripped.lower().startswith("benabled="):
            info["live_coding_enabled"] = stripped.split("=", 1)[1].strip().lower() in ("true", "1")
        elif stripped.startswith("GameDefaultMap="):
            info["default_map"] = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("DefaultGraphicsRHI="):
            info["default_rhi"] = stripped.split("=", 1)[1].strip()
        elif stripped.startswith("r.DynamicGlobalIlluminationMethod="):
            info["dynamic_gi"] = stripped.split("=", 1)[1].strip() != "0"
        elif stripped.startswith("r.Nanite.ProjectEnabled="):
            info["nanite"] = stripped.split("=", 1)[1].strip().lower() in ("true", "1")
    return info


def _detect_targets(root: Path) -> list[str]:
    source_dir = root / "Source"
    if not source_dir.is_dir():
        return []
    return sorted(p.name[: -len(".Target.cs")] for p in source_dir.glob("*.Target.cs"))


def _detect_editor_target_name(root: Path, uproject: Path) -> str:
    targets = _detect_targets(root)
    preferred = f"{uproject.stem}Editor"
    for target in targets:
        if target.lower() == preferred.lower():
            return target
    for target in targets:
        if target.lower().endswith("editor"):
            return target
    return preferred


def _detect_ue_stack(
    root: Path,
    enabled_plugins: Sequence[str],
    modules: Sequence[dict[str, Any]],
    targets: Sequence[str],
) -> dict[str, Any]:
    tokens = {p.lower() for p in enabled_plugins}
    for mod in modules:
        tokens.add(str(mod.get("name") or "").lower())
        for ref in mod.get("references") or []:
            tokens.add(str(ref).lower())
    plugins_dir = root / "Plugins"
    if plugins_dir.is_dir():
        tokens.update(entry.name.lower() for entry in plugins_dir.iterdir() if entry.is_dir())

    scripting: set[str] = set()
    if any("unlua" in t for t in tokens):
        scripting.add("unlua")
    if any("puerts" in t or "jsenv" in t for t in tokens):
        scripting.add("puerts")
    if any("angelscript" in t for t in tokens):
        scripting.add("angelscript")
    if any("slua" in t or "sluaunreal" in t for t in tokens):
        scripting.add("slua")

    return {
        "gas": any("gameplayabilities" in t for t in tokens),
        "enhanced_input": any("enhancedinput" in t for t in tokens),
        "niagara": any("niagara" in t for t in tokens),
        "networking": (
            any(kw in t for t in tokens for kw in _NETWORK_KEYWORDS)
            or any(t.lower().endswith("server") for t in targets)
        ),
        "scripting_plugins": sorted(scripting),
    }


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
    uproject = _find_uproject(root, manifest)
    ue_dir = uproject.parent if uproject else root
    logs_dir = ue_dir / "Saved" / "Logs"
    if not logs_dir.is_dir():
        return None
    if uproject is not None:
        preferred = logs_dir / f"{uproject.stem}.log"
        if preferred.is_file():
            return preferred
    logs = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0] if logs else None


def _read_windows_ue_registry_builds() -> dict[str, str]:
    if sys.platform != "win32":
        return {}
    try:
        import winreg

        builds: dict[str, str] = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Epic Games\Unreal Engine\Builds") as key:
            index = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                if isinstance(name, str) and isinstance(value, str) and value.strip():
                    builds[name.strip()] = value.strip()
        return builds
    except OSError:
        return {}


def _read_launcher_installed_engines(dat_path: Path | None = None) -> dict[str, str]:
    if dat_path is not None:
        target = Path(dat_path)
    elif sys.platform == "win32":
        target = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "Epic" / "UnrealEngineLauncher" / "LauncherInstalled.dat"
    elif sys.platform == "darwin":
        target = Path("/Users/Shared/Epic Games/Launcher/LauncherInstalled.dat")
    else:
        return {}
    if not target.is_file():
        return {}
    data = _read_json(target)
    installed: dict[str, str] = {}
    for entry in data.get("InstallationList") or []:
        if not isinstance(entry, dict):
            continue
        app_name = str(entry.get("AppName") or "").strip()
        location = str(entry.get("InstallLocation") or "").strip()
        if not app_name or not location or not app_name.upper().startswith("UE_"):
            continue
        installed[app_name] = location
        installed[app_name[3:]] = location
    return installed


def _resolve_ue_root_from_executable(executable: str | Path) -> Path | None:
    """将 UE 根目录、Engine/ 目录或编辑器/UBT 可执行文件路径归一化为 UE 根目录。"""
    candidate = Path(executable).resolve()
    if not candidate.exists():
        return None
    if candidate.is_dir():
        if (candidate / "Engine").is_dir():
            return candidate
        if candidate.name.lower() == "engine" and ((candidate / "Build").is_dir() or (candidate / "Binaries").is_dir()):
            return candidate.parent
    start = candidate.parent if candidate.is_file() else candidate
    for ancestor in (start, *start.parents):
        if (ancestor / "Engine" / "Build" / "BatchFiles").is_dir() or (ancestor / "Engine" / "Binaries").is_dir():
            return ancestor
    return None


def _find_unreal_root(
    association: str | None,
    *,
    project_root: Path | None = None,
    launcher_dat: Path | None = None,
) -> Path | None:
    # 优先级：环境变量 > 源码版祖先目录 > 注册表 Builds > LauncherInstalled.dat > 默认盘符。
    env_dir = os.environ.get("UNREAL_ENGINE_DIR", "").strip()
    if env_dir:
        resolved_env = _resolve_ue_root_from_executable(env_dir)
        if resolved_env is not None:
            return resolved_env

    if project_root is not None:
        current = project_root.resolve()
        for _ in range(3):
            parent = current.parent
            if parent == current:
                break
            if (parent / "Engine" / "Build" / "BatchFiles").is_dir():
                return parent
            current = parent

    if not association:
        return None

    assoc_clean = association.strip()
    assoc_norm = assoc_clean.strip("{}").lower()
    reg_builds = _read_windows_ue_registry_builds()
    if assoc_clean in reg_builds and Path(reg_builds[assoc_clean]).is_dir():
        return Path(reg_builds[assoc_clean])
    for key, val in reg_builds.items():
        if key.strip("{}").lower() == assoc_norm and Path(val).is_dir():
            return Path(val)

    launcher_engines = _read_launcher_installed_engines(launcher_dat)
    for key in (assoc_clean, f"UE_{assoc_clean}"):
        loc = launcher_engines.get(key)
        if loc and Path(loc).is_dir():
            return Path(loc)

    if "{" in assoc_clean:
        return None

    candidates: list[Path] = []
    if sys.platform == "win32":
        candidates.extend(
            [
                Path(f"C:/Program Files/Epic Games/UE_{assoc_clean}"),
                Path(f"D:/Program Files/Epic Games/UE_{assoc_clean}"),
                Path(f"D:/Epic Games/UE_{assoc_clean}"),
                Path(f"E:/Epic Games/UE_{assoc_clean}"),
            ]
        )
    elif sys.platform == "darwin":
        candidates.append(Path(f"/Users/Shared/Epic Games/UE_{assoc_clean}"))
    else:
        candidates.append(Path.home() / f"UnrealEngine_{assoc_clean}")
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
        platform_dir, names = "Win64", ("UnrealEditor-Cmd.exe", "UE4Editor-Cmd.exe")
    elif sys.platform == "darwin":
        platform_dir, names = "Mac", ("UnrealEditor-Cmd", "UE4Editor-Cmd")
    else:
        platform_dir, names = "Linux", ("UnrealEditor-Cmd", "UE4Editor-Cmd")
    candidates = [ue_root / "Engine" / "Binaries" / platform_dir / name for name in names]
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]
