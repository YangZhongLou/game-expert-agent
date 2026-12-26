"""Unity 引擎适配器：保留 2021.3 / 2022.3 / Unity 6 精准版本匹配、Editor.log 尾部诊断与 -batchmode 铁律。"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import (
    EngineDetection,
    GuardrailSpec,
    detect_vcs,
    is_lockfile_held,
    list_process_pids,
    load_engine_manifest,
    merge_guardrail_specs,
    read_tail_text,
    run_subprocess,
)

_IGNORED_DIRS = frozenset(
    {
        "Library",
        "Temp",
        "Obj",
        "Logs",
        "Builds",
        "Build",
        "UserSettings",
        ".git",
        ".svn",
        ".vs",
        ".idea",
        ".game-agent",
        ".unity-agent",
        "node_modules",
        "__pycache__",
    }
)
_SCRIPTING_BACKEND_NAMES = {"0": "mono", "1": "il2cpp"}
_VERSION_RE = re.compile(r"^m_EditorVersion:\s*(\S+)\s*$", re.MULTILINE)
_VERSION_REV_RE = re.compile(r"^m_EditorVersionWithRevision:\s*(.+?)\s*$", re.MULTILINE)
_META_GUID_RE = re.compile(r"^guid:\s*([0-9a-fA-F]{32})\s*$", re.MULTILINE)
_KV_RE = re.compile(r"^(\s*)([^:\s][^:]*):\s*(.*?)\s*$")
_SCENE_ENABLED_RE = re.compile(r"^\s*-\s*enabled:\s*([01])\s*$")
_SCENE_PATH_RE = re.compile(r"^\s*path:\s*(.+?)\s*$")

_SIGNAL_KEYWORDS = (
    "yooasset",
    "hybridclr",
    "xlua",
    "unitask",
    "fairygui",
    "luban",
    "puerts",
    "coplay",
    "unity-mcp",
    "unitymcp",
)

# Editor.log 解析正则与标记
_SESSION_HEADER = "Initialize engine version:"
_RELOAD_COMPLETED = "Completed reload, in "
_BATCHMODE_ABORT_PREFIX = "Aborting batchmode due to failure:"
_COMPILE_ERROR_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s+(?P<code>[A-Z]+\d+):\s*(?P<message>.+)$"
)
_COMPILE_WARNING_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*warning\s+(?P<code>[A-Z]+\d+):"
)
_EXCEPTION_RE = re.compile(
    r"(?:ReflectionTypeLoadException|TypeLoadException|AssemblyResolutionException|\b[A-Za-z0-9_.]*Exception)\s*:"
)
_CRASH_RE = re.compile(
    r"(?:Crash!!!|Caught fatal signal|\bSIGSEGV\b|\bSIGABRT\b|\bSIGBUS\b|Access Violation|0xc0000005)",
    re.IGNORECASE,
)
_LICENSING_ERROR_RE = re.compile(
    r"(?:IPC channel to LicensingClient doesn't exist|No valid Unity Editor license found|return code 199\b)",
    re.IGNORECASE,
)
_VALID_TEST_PLATFORMS = {"editmode": "EditMode", "playmode": "PlayMode", "test": "EditMode"}

_BASE_GUARDRAIL = GuardrailSpec(
    protected_dirs=frozenset({"library", "temp", "obj", "logs", ".git", ".svn"}),
    sidecar_extensions=frozenset({".meta"}),
    serialized_asset_extensions=frozenset(
        {
            ".unity",
            ".prefab",
            ".asset",
            ".controller",
            ".overridecontroller",
            ".mat",
            ".anim",
            ".playable",
            ".lighting",
        }
    ),
    protected_wipe_roots=frozenset({"assets", "projectsettings"}),
    private_path_prefixes=("assets/",),
)


class UnityAdapter:
    """商业 Unity 项目适配器（2021.3 / 2022.3 / Unity 6）。"""

    engine_id = "unity"
    display_name = "Unity"
    priority = 90

    def detect(self, project_root: Path) -> EngineDetection:
        has_assets = (project_root / "Assets").is_dir()
        has_settings = (project_root / "ProjectSettings").is_dir()
        has_ver = (project_root / "ProjectSettings" / "ProjectVersion.txt").is_file()
        if (has_assets and has_settings) or has_ver:
            return EngineDetection(
                matched=True,
                engine_id=self.engine_id,
                confidence=1.0,
                auto_hook=True,
                reason="Assets/ + ProjectSettings/",
            )
        return EngineDetection(matched=False, engine_id=self.engine_id)

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec:
        return merge_guardrail_specs(_BASE_GUARDRAIL, load_engine_manifest(project_root))

    def profile(
        self,
        project_root: Path,
        *,
        unity_search_roots: Sequence[Path] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        root = project_root.resolve()
        editor_version, editor_version_rev = _read_project_version(root)
        installed_editors = list_installed_unity_editors(unity_search_roots)
        env_exe = os.environ.get("UNITY_EXECUTABLE")
        if env_exe and Path(env_exe).is_file():
            unity_executable = Path(env_exe).as_posix()
        else:
            unity_executable = installed_editors.get(editor_version) if editor_version else None

        scripting_backends, define_symbols = _parse_project_settings(root)
        build_scenes = _parse_build_scenes(root)
        packages = _read_packages(root)
        assemblies, total_cs_files, signals = _scan_assets(root)

        l1_mcp = _detect_l1_mcp(packages, signals)
        vcs = detect_vcs(root)
        stack = _detect_stack(packages, signals, root, editor_version)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

        modules = [
            {
                "name": asm["name"],
                "path": asm["path"],
                "directory": asm["directory"],
                "is_editor": asm["is_editor"],
                "references": asm["references"],
                "file_count": asm["cs_file_count"],
            }
            for asm in assemblies
        ]

        return {
            "schema_version": 2,
            "engine": self.engine_id,
            "engine_display_name": self.display_name,
            "engine_version": editor_version,
            "project_root": root.as_posix(),
            "project_name": root.name,
            "executable": unity_executable,
            "stack": stack,
            "vcs": vcs,
            "l1_mcp": l1_mcp,
            "default_verify_channel": "L1_MCP" if l1_mcp else "L0_BATCHMODE",
            "modules": modules,
            "assemblies": assemblies,
            "build_scenes": build_scenes,
            "unity": {
                "version": editor_version,
                "version_with_revision": editor_version_rev,
                "executable": unity_executable,
                "available_unity_versions": sorted(installed_editors.keys()),
                "scripting_backends": scripting_backends,
                "define_symbols": define_symbols,
            },
            "stats": {
                "total_source_files": total_cs_files,
                "total_cs_files": total_cs_files,
                "module_count": len(assemblies),
                "asmdef_count": len(assemblies),
                "scan_duration_ms": elapsed_ms,
            },
        }

    def inspect_lock(self, project_root: Path) -> dict[str, Any]:
        root = project_root.resolve()
        lockfile = root / "Temp" / "UnityLockfile"
        exists = lockfile.is_file()
        held = is_lockfile_held(lockfile) if exists else False
        pids = _list_unity_pids()

        if exists and held:
            status = "editor_running"
            recommendation = "检测到 Unity Editor 正在占用该工程，请优先走 L1 MCP 或关闭编辑器后再执行 batchmode。"
        elif exists:
            status = "stale_lockfile"
            recommendation = "检测到未被占用的残留 UnityLockfile，确认无编辑器打开该工程后可清理并继续。"
        else:
            status = "free"
            recommendation = "工程未被锁定，可安全执行 -batchmode。"

        return {
            "engine": self.engine_id,
            "lockfile_exists": exists,
            "lockfile_path": lockfile.as_posix(),
            "lockfile_held": held,
            "running_pids": pids,
            "running_unity_pids": pids,
            "status": status,
            "recommendation": recommendation,
        }

    def diagnose_log(
        self,
        project_root: Path,
        log_path: str | Path | None = None,
        max_errors: int = 50,
    ) -> dict[str, Any]:
        return diagnose_unity_editor_log(log_path=log_path, max_errors=max_errors)

    def batch_check(
        self,
        project_root: Path,
        mode: str = "compile",
        *,
        executable: str | Path | None = None,
        test_filter: str | None = None,
        timeout_sec: int = 600,
    ) -> dict[str, Any]:
        normalized = mode.strip().lower()
        if normalized == "compile":
            return run_unity_batch_compile(
                project_root,
                unity_executable=executable,
                timeout_sec=timeout_sec,
            )
        platform = _VALID_TEST_PLATFORMS.get(normalized)
        if platform is None:
            raise ValueError(f"Unity 不支持的 mode：{mode}（仅支持 compile / editmode / playmode / test）")
        return run_unity_batch_tests(
            project_root,
            test_platform=platform,
            unity_executable=executable,
            test_filter=test_filter,
            timeout_sec=timeout_sec,
        )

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
        names = ["common/core", "unity/core"]
        stack = profile.get("stack") or {}
        vcs = str(profile.get("vcs") or "none").lower()

        if (
            stack.get("hotfix_systems")
            or "yooasset" in (stack.get("asset_systems") or [])
            or "luban" in (stack.get("config_tools") or [])
            or vcs in ("svn", "both")
        ):
            names.append("unity/commercial-cn")
        if "ugui" in (stack.get("ui_frameworks") or []) or stack.get("render_pipeline") == "urp":
            names.append("unity/ugui-urp")
        if "unitask" in (stack.get("async_frameworks") or []):
            names.append("unity/unitask")
        return names


def locate_unity_editor_log(explicit_path: str | Path | None = None) -> Path | None:
    """定位 Unity Editor.log 默认路径。"""
    if explicit_path is not None:
        return Path(explicit_path)
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        return Path(local_app_data) / "Unity" / "Editor" / "Editor.log" if local_app_data else None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "Unity" / "Editor.log"
    return Path.home() / ".config" / "unity3d" / "Editor.log"


def diagnose_unity_editor_log(
    log_path: str | Path | None = None,
    max_errors: int = 50,
    max_bytes: int = 2_097_152,
) -> dict[str, Any]:
    """从尾部读取并诊断最新一次 Unity 会话。"""
    resolved = locate_unity_editor_log(log_path)
    if resolved is None or not resolved.is_file():
        return {
            "ok": False,
            "status": "not_found",
            "log_path": resolved.as_posix() if resolved is not None else None,
            "truncated": False,
            "compile_errors": [],
            "warning_count": 0,
            "resolved_earlier_errors": False,
            "domain_reload_errors": [],
            "native_crash_lines": [],
            "batchmode_failures": [],
        }
    text, truncated = read_tail_text(resolved, max_bytes)
    result = parse_editor_log_text(text, max_errors=max_errors)
    result["log_path"] = resolved.as_posix()
    result["truncated"] = truncated
    return result


def parse_editor_log_text(text: str, max_errors: int = 50) -> dict[str, Any]:
    """解析 Editor.log 文本，仅关注最新一次会话。"""
    pos = text.rfind(_SESSION_HEADER)
    session_text = text[pos:] if pos != -1 else text
    lines = session_text.splitlines()

    compile_errors: list[dict[str, Any]] = []
    seen_errors: set[tuple[str, int, int, str, str]] = set()
    resolved_earlier_errors = False
    warning_count = 0
    domain_reload_errors: list[str] = []
    native_crash_lines: list[str] = []
    batchmode_failures: list[str] = []
    has_licensing_error = False

    index = 0
    total_lines = len(lines)
    while index < total_lines:
        line = lines[index]
        # 仅在整轮编译与 Domain Reload 均无错时 Unity 才会打印该标记，此前报错已失效。
        if _RELOAD_COMPLETED in line:
            if compile_errors:
                compile_errors.clear()
                seen_errors.clear()
                resolved_earlier_errors = True
            index += 1
            continue
        if _BATCHMODE_ABORT_PREFIX in line:
            batchmode_failures.append(line.strip())
            index += 1
            continue
        if _LICENSING_ERROR_RE.search(line):
            has_licensing_error = True
            batchmode_failures.append(line.strip())
            index += 1
            continue
        if _CRASH_RE.search(line) and not native_crash_lines:
            native_crash_lines = lines[index : min(index + 40, total_lines)]
            index += len(native_crash_lines)
            continue

        error_match = _COMPILE_ERROR_RE.match(line)
        if error_match:
            key = (
                error_match.group("file").strip(),
                int(error_match.group("line")),
                int(error_match.group("col")),
                error_match.group("code"),
                error_match.group("message").strip(),
            )
            if key not in seen_errors and len(compile_errors) < max_errors:
                seen_errors.add(key)
                compile_errors.append(
                    {"file": key[0], "line": key[1], "column": key[2], "code": key[3], "message": key[4]}
                )
            index += 1
            continue
        if _COMPILE_WARNING_RE.match(line):
            warning_count += 1
            index += 1
            continue
        if _EXCEPTION_RE.search(line):
            block, index = _capture_exception_block(lines, index, max_lines=12)
            domain_reload_errors.append("\n".join(block))
            continue
        index += 1

    if native_crash_lines:
        status = "native_crash"
    elif has_licensing_error:
        status = "licensing_error"
    elif compile_errors:
        status = "compile_error"
    elif domain_reload_errors:
        status = "domain_reload_error"
    elif batchmode_failures:
        status = "batchmode_failure"
    else:
        status = "ok"

    return {
        "ok": status == "ok",
        "status": status,
        "compile_errors": compile_errors,
        "warning_count": warning_count,
        "resolved_earlier_errors": resolved_earlier_errors,
        "domain_reload_errors": domain_reload_errors,
        "native_crash_lines": native_crash_lines,
        "batchmode_failures": batchmode_failures,
    }


def run_unity_batch_compile(
    project_path: str | Path,
    unity_executable: str | Path | None = None,
    timeout_sec: int = 600,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """执行 Unity -batchmode -nographics -quit 离线编译校验。"""
    root = Path(project_path).resolve()
    adapter = UnityAdapter()
    lock = adapter.inspect_lock(root)
    if lock["status"] == "editor_running":
        return _blocked_batch_result("blocked_by_running_editor", lock)

    unity_exe = _resolve_unity_executable(root, unity_executable)
    if unity_exe is None:
        return _blocked_batch_result("engine_not_found", lock)

    resolved_log = (
        Path(log_path) if log_path is not None else root / ".game-agent" / "logs" / "unity_batch_compile.log"
    )
    resolved_log.parent.mkdir(parents=True, exist_ok=True)
    # 清理旧日志，避免本轮启动即失败时误读上轮成功结果。
    resolved_log.unlink(missing_ok=True)

    command = [
        unity_exe,
        "-batchmode",
        "-nographics",
        "-quit",
        "-projectPath",
        str(root),
        "-logFile",
        str(resolved_log),
    ]
    exit_code, timed_out, duration_sec, _, _ = run_subprocess(command, root, timeout_sec)
    diagnosis = diagnose_unity_editor_log(resolved_log)
    ok = not timed_out and exit_code == 0 and bool(diagnosis["ok"])
    if timed_out:
        status = "timeout"
    elif ok:
        status = "ok"
    elif not diagnosis["ok"] and diagnosis["status"] != "not_found":
        status = diagnosis["status"]
    else:
        status = "failed"

    return {
        "ok": ok,
        "status": status,
        "engine": "unity",
        "lock": lock,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "command": command,
        "log_path": resolved_log.as_posix(),
        "diagnosis": diagnosis,
    }


def run_unity_batch_tests(
    project_path: str | Path,
    test_platform: str = "EditMode",
    unity_executable: str | Path | None = None,
    test_filter: str | None = None,
    timeout_sec: int = 900,
    results_path: str | Path | None = None,
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """执行 Unity -batchmode -runTests（禁止传 -quit）并解析 NUnit v3 XML 明细。"""
    platform_name = _VALID_TEST_PLATFORMS.get(test_platform.strip().lower())
    if platform_name is None:
        raise ValueError(f"不支持的测试平台：{test_platform}（仅支持 EditMode / PlayMode）")

    root = Path(project_path).resolve()
    adapter = UnityAdapter()
    lock = adapter.inspect_lock(root)
    if lock["status"] == "editor_running":
        res = _blocked_batch_result("blocked_by_running_editor", lock)
        res.update({"test_platform": platform_name, "results_path": None, "test_results": None})
        return res

    unity_exe = _resolve_unity_executable(root, unity_executable)
    if unity_exe is None:
        res = _blocked_batch_result("engine_not_found", lock)
        res.update({"test_platform": platform_name, "results_path": None, "test_results": None})
        return res

    logs_dir = root / ".game-agent" / "logs"
    resolved_log = (
        Path(log_path) if log_path is not None else logs_dir / f"unity_tests_{platform_name.lower()}.log"
    )
    resolved_results = (
        Path(results_path) if results_path is not None else logs_dir / f"nunit_{platform_name.lower()}.xml"
    )
    resolved_log.parent.mkdir(parents=True, exist_ok=True)
    resolved_results.parent.mkdir(parents=True, exist_ok=True)
    # 清理旧日志与旧 XML，防止编译失败或崩溃未覆写时误判旧结果通过。
    resolved_log.unlink(missing_ok=True)
    resolved_results.unlink(missing_ok=True)

    command = [unity_exe, "-batchmode"]
    # PlayMode 测试可能依赖渲染/相机上下文，仅 EditMode 启用 -nographics。
    if platform_name == "EditMode":
        command.append("-nographics")
    command.extend(
        [
            "-projectPath",
            str(root),
            "-runTests",
            "-testPlatform",
            platform_name,
            "-testResults",
            str(resolved_results),
            "-logFile",
            str(resolved_log),
        ]
    )
    if test_filter:
        command.extend(["-testFilter", test_filter])

    exit_code, timed_out, duration_sec, _, _ = run_subprocess(command, root, timeout_sec)
    diagnosis = diagnose_unity_editor_log(resolved_log)
    test_results = parse_nunit_results(resolved_results)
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
        "engine": "unity",
        "test_platform": platform_name,
        "lock": lock,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "command": command,
        "log_path": resolved_log.as_posix(),
        "results_path": resolved_results.as_posix(),
        "diagnosis": diagnosis,
        "test_results": test_results,
    }


def parse_nunit_results(xml_path: str | Path) -> dict[str, Any]:
    """解析 Unity NUnit v3 XML，返回汇总与逐条用例明细。"""
    target = Path(xml_path)
    empty_summary = {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_sec": 0.0}
    if not target.is_file():
        return {"ok": False, "status": "results_missing", "xml_path": target.as_posix(), "summary": empty_summary, "cases": []}
    try:
        root = ET.parse(target).getroot()
    except (ET.ParseError, OSError):
        return {"ok": False, "status": "results_invalid", "xml_path": target.as_posix(), "summary": empty_summary, "cases": []}

    cases: list[dict[str, Any]] = []
    for node in root.iter("test-case"):
        failure = node.find("failure")
        msg_node = failure.find("message") if failure is not None else node.find("reason/message")
        stack_node = failure.find("stack-trace") if failure is not None else None
        cases.append(
            {
                "fullname": node.attrib.get("fullname", ""),
                "name": node.attrib.get("name", ""),
                "result": node.attrib.get("result", ""),
                "duration_sec": _safe_float(node.attrib.get("duration")),
                "message": (msg_node.text or "").strip() if msg_node is not None else "",
                "stack_trace": (stack_node.text or "").strip() if stack_node is not None else "",
            }
        )

    summary = {
        "total": _safe_int(root.attrib.get("total"), len(cases)),
        "passed": _safe_int(root.attrib.get("passed"), sum(1 for c in cases if c["result"] == "Passed")),
        "failed": _safe_int(root.attrib.get("failed"), sum(1 for c in cases if c["result"] == "Failed")),
        "skipped": _safe_int(root.attrib.get("skipped"), sum(1 for c in cases if c["result"] == "Skipped")),
        "duration_sec": _safe_float(root.attrib.get("duration")),
    }
    return {
        "ok": True,
        "status": "ok" if summary["failed"] == 0 else "test_failed",
        "xml_path": target.as_posix(),
        "summary": summary,
        "cases": cases,
    }


def find_unity_executable(
    editor_version: str | None,
    search_roots: Sequence[Path] | None = None,
) -> str | None:
    """仅返回精确匹配工程版本的 Unity 可执行文件，避免静默跨版本损坏资产。"""
    env_exe = os.environ.get("UNITY_EXECUTABLE")
    if env_exe and Path(env_exe).is_file():
        return Path(env_exe).as_posix()
    if not editor_version:
        return None
    return list_installed_unity_editors(search_roots).get(editor_version)


def list_installed_unity_editors(search_roots: Sequence[Path] | None = None) -> dict[str, str]:
    roots = list(search_roots) if search_roots is not None else _default_unity_search_roots()
    editors: dict[str, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name in editors:
                continue
            for candidate in _unity_binary_candidates(entry):
                if candidate.is_file():
                    editors[entry.name] = candidate.as_posix()
                    break
    return editors


def _blocked_batch_result(status: str, lock: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": False,
        "status": status,
        "engine": "unity",
        "lock": lock,
        "exit_code": None,
        "timed_out": False,
        "duration_sec": 0.0,
        "command": [],
        "log_path": None,
        "diagnosis": None,
    }


def _list_unity_pids() -> list[int]:
    return list_process_pids(["Unity.exe"] if sys.platform == "win32" else ["Unity"])


def _resolve_unity_executable(project_root: Path, explicit: str | Path | None) -> str | None:
    if explicit is not None:
        candidate = Path(explicit)
        return candidate.as_posix() if candidate.is_file() else None
    version, _ = _read_project_version(project_root)
    return find_unity_executable(version)


def _read_project_version(project_root: Path) -> tuple[str | None, str | None]:
    version_file = project_root / "ProjectSettings" / "ProjectVersion.txt"
    if not version_file.is_file():
        return None, None
    text = version_file.read_text(encoding="utf-8-sig", errors="replace")
    ver_match = _VERSION_RE.search(text)
    rev_match = _VERSION_REV_RE.search(text)
    return (ver_match.group(1) if ver_match else None, rev_match.group(1) if rev_match else None)


def _parse_project_settings(project_root: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    # Unity 的 .asset 含 !u! 标签与重复键，不能交给 PyYAML 解析，改用缩进扫描。
    settings_file = project_root / "ProjectSettings" / "ProjectSettings.asset"
    if not settings_file.is_file():
        return {}, {}
    text = settings_file.read_text(encoding="utf-8-sig", errors="replace")
    backends_raw = _extract_indented_map(text, "scriptingBackend")
    defines_raw = _extract_indented_map(text, "scriptingDefineSymbols")
    backends = {p: _SCRIPTING_BACKEND_NAMES.get(v, v) for p, v in backends_raw.items()}
    defines = {p: [x.strip() for x in v.split(";") if x.strip()] for p, v in defines_raw.items() if v}
    return backends, defines


def _extract_indented_map(text: str, section_key: str) -> dict[str, str]:
    result: dict[str, str] = {}
    section_indent: int | None = None
    for line in text.splitlines():
        match = _KV_RE.match(line)
        if not match:
            if section_indent is None or not line.strip() or line.lstrip().startswith("#"):
                continue
            if len(line) - len(line.lstrip()) <= section_indent:
                break
            continue
        indent = len(match.group(1))
        key, value = match.group(2).strip(), match.group(3).strip()
        if section_indent is None:
            if key == section_key and value == "":
                section_indent = indent
            continue
        if indent <= section_indent:
            break
        result[key] = value
    return result


def _parse_build_scenes(project_root: Path) -> list[dict[str, Any]]:
    build_file = project_root / "ProjectSettings" / "EditorBuildSettings.asset"
    if not build_file.is_file():
        return []
    scenes: list[dict[str, Any]] = []
    in_scenes = False
    scenes_indent = 0
    current_enabled: bool | None = None
    for line in build_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if not in_scenes:
            if stripped == "m_Scenes:":
                in_scenes = True
                scenes_indent = indent
            continue
        if indent <= scenes_indent and not stripped.startswith("-"):
            break
        if m := _SCENE_ENABLED_RE.match(line):
            current_enabled = m.group(1) == "1"
            continue
        if (m := _SCENE_PATH_RE.match(line)) and current_enabled is not None:
            scenes.append({"path": m.group(1), "enabled": current_enabled})
            current_enabled = None
    return scenes


def _read_packages(project_root: Path) -> dict[str, str]:
    packages: dict[str, str] = {}
    for filename in ("manifest.json", "packages-lock.json"):
        pkg_file = project_root / "Packages" / filename
        if not pkg_file.is_file():
            continue
        try:
            data = json.loads(pkg_file.read_text(encoding="utf-8-sig", errors="replace"))
        except json.JSONDecodeError:
            continue
        deps = data.get("dependencies")
        if not isinstance(deps, dict):
            continue
        for name, info in deps.items():
            packages.setdefault(name, info.get("version", "") if isinstance(info, dict) else str(info))
    return packages


def _scan_assets(project_root: Path) -> tuple[list[dict[str, Any]], int, set[str]]:
    assets_dir = project_root / "Assets"
    if not assets_dir.is_dir():
        return [], 0, set()

    raw_assemblies: list[dict[str, Any]] = []
    guid_to_name: dict[str, str] = {}
    dir_to_asmdef: dict[Path, dict[str, Any]] = {}
    cs_dirs: list[Path] = []
    signals: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(assets_dir):
        dirnames[:] = [
            d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".") and not d.endswith("~")
        ]
        current_dir = Path(dirpath)
        dir_lower = current_dir.name.lower()
        signals.update(kw for kw in _SIGNAL_KEYWORDS if kw in dir_lower)

        for filename in filenames:
            if filename.endswith(".cs"):
                cs_dirs.append(current_dir)
                continue
            if not filename.endswith(".asmdef"):
                continue
            asmdef_path = current_dir / filename
            info = _parse_asmdef(asmdef_path, project_root)
            if info is None:
                continue
            raw_assemblies.append(info)
            dir_to_asmdef[current_dir] = info
            name_lower = info["name"].lower()
            signals.update(kw for kw in _SIGNAL_KEYWORDS if kw in name_lower)
            meta_guid = _read_meta_guid(asmdef_path.with_suffix(".asmdef.meta"))
            if meta_guid:
                guid_to_name[meta_guid] = info["name"]

    for cs_dir in cs_dirs:
        owner = _find_owner_asmdef(cs_dir, assets_dir, dir_to_asmdef)
        if owner is not None:
            owner["cs_file_count"] += 1

    for asm in raw_assemblies:
        asm["references"] = [
            guid_to_name.get(ref.split(":", 1)[1].strip().lower(), ref)
            if ref.upper().startswith("GUID:")
            else ref
            for ref in asm["references"]
        ]
    raw_assemblies.sort(key=lambda item: item["name"])
    return raw_assemblies, len(cs_dirs), signals


def _parse_asmdef(asmdef_path: Path, project_root: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(asmdef_path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    platforms = data.get("includePlatforms") or []
    return {
        "name": str(data.get("name") or asmdef_path.stem),
        "path": asmdef_path.relative_to(project_root).as_posix(),
        "directory": asmdef_path.parent.relative_to(project_root).as_posix(),
        "is_editor": "Editor" in platforms,
        "references": [str(r) for r in (data.get("references") or [])],
        "cs_file_count": 0,
    }


def _read_meta_guid(meta_path: Path) -> str | None:
    if not meta_path.is_file():
        return None
    match = _META_GUID_RE.search(meta_path.read_text(encoding="utf-8-sig", errors="replace"))
    return match.group(1).lower() if match else None


def _find_owner_asmdef(cs_dir: Path, assets_dir: Path, dir_to_asmdef: dict[Path, dict[str, Any]]) -> dict[str, Any] | None:
    current = cs_dir
    while True:
        owner = dir_to_asmdef.get(current)
        if owner is not None:
            return owner
        if current == assets_dir or current.parent == current:
            return None
        current = current.parent


def _detect_stack(packages: dict[str, str], signals: set[str], project_root: Path, editor_version: str | None) -> dict[str, Any]:
    pkg_names = set(packages.keys())
    if "com.unity.render-pipelines.high-definition" in pkg_names:
        render_pipeline = "hdrp"
    elif "com.unity.render-pipelines.universal" in pkg_names:
        render_pipeline = "urp"
    else:
        render_pipeline = "built_in"

    ui_frameworks: list[str] = []
    if "com.unity.ugui" in pkg_names or "com.unity.textmeshpro" in pkg_names:
        ui_frameworks.append("ugui")
    if "com.unity.ui" in pkg_names or "com.unity.modules.uielements" in pkg_names:
        ui_frameworks.append("uitoolkit")
    if "fairygui" in signals or any("fairygui" in n.lower() for n in pkg_names):
        ui_frameworks.append("fairygui")

    async_frameworks: list[str] = []
    if "unitask" in signals or any("unitask" in n.lower() for n in pkg_names):
        async_frameworks.append("unitask")
    major_part = (editor_version or "").split(".", 1)[0]
    if major_part.isdigit() and int(major_part) >= 2023:
        async_frameworks.append("awaitable")
    if not async_frameworks:
        async_frameworks.append("coroutine")

    asset_systems: list[str] = []
    if "yooasset" in signals or any("yooasset" in n.lower() for n in pkg_names):
        asset_systems.append("yooasset")
    if "com.unity.addressables" in pkg_names:
        asset_systems.append("addressables")

    hotfix_systems: list[str] = []
    for kw in ("hybridclr", "xlua", "puerts"):
        if kw in signals or any(kw in n.lower() for n in pkg_names):
            hotfix_systems.append(kw)

    config_tools: list[str] = []
    if (
        "luban" in signals
        or any("luban" in n.lower() for n in pkg_names)
        or (project_root / "luban.conf").is_file()
        or (project_root.parent / "luban.conf").is_file()
    ):
        config_tools.append("luban")

    return {
        "render_pipeline": render_pipeline,
        "ui_frameworks": ui_frameworks,
        "async_frameworks": async_frameworks,
        "asset_systems": asset_systems,
        "hotfix_systems": hotfix_systems,
        "config_tools": config_tools,
    }


def _detect_l1_mcp(packages: dict[str, str], signals: set[str]) -> list[str]:
    detected: list[str] = []
    pkg_names = set(packages.keys())
    if any("unity-mcp" in n or "coplay" in n for n in pkg_names) or bool(signals & {"coplay", "unity-mcp", "unitymcp"}):
        detected.append("coplay_unity_mcp")
    if "com.unity.ai.assistant" in pkg_names:
        detected.append("unity_ai_assistant")
    return detected


def _capture_exception_block(lines: list[str], start: int, max_lines: int) -> tuple[list[str], int]:
    block = [lines[start]]
    index = start + 1
    limit = min(start + 1 + max_lines, len(lines))
    while index < limit:
        candidate = lines[index]
        stripped = candidate.strip()
        if not stripped:
            break
        if not (candidate.startswith((" ", "\t")) or stripped.startswith(("at ", "---")) or " (at " in stripped):
            break
        block.append(candidate)
        index += 1
    return block, index


def _default_unity_search_roots() -> list[Path]:
    roots: list[Path] = []
    env_dir = os.environ.get("UNITY_HUB_EDITOR_DIR")
    if env_dir:
        roots.append(Path(env_dir))
    if sys.platform == "win32":
        roots.append(Path("C:/Program Files/Unity/Hub/Editor"))
    elif sys.platform == "darwin":
        roots.append(Path("/Applications/Unity/Hub/Editor"))
    else:
        roots.extend([Path.home() / "Unity" / "Hub" / "Editor", Path("/opt/unity/editor")])
    return roots


def _unity_binary_candidates(version_dir: Path) -> list[Path]:
    if sys.platform == "win32":
        return [version_dir / "Editor" / "Unity.exe"]
    if sys.platform == "darwin":
        return [version_dir / "Unity.app" / "Contents" / "MacOS" / "Unity"]
    return [version_dir / "Editor" / "Unity"]


def _safe_int(value: str | None, fallback: int) -> int:
    try:
        return int(value) if value is not None else fallback
    except ValueError:
        return fallback


def _safe_float(value: str | None) -> float:
    try:
        return float(value) if value is not None else 0.0
    except ValueError:
        return 0.0
