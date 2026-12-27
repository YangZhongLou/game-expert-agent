"""引擎适配层公共契约、日志解析、锁探测与声明式 `.game-agent/engine.yaml` 工具。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

import yaml

# 通用构建与引擎日志解析规则（顺序决定优先级）。
_CRASH_RE = re.compile(
    r"(?:Crash!!!|Caught fatal signal|\bSIGSEGV\b|\bSIGABRT\b|\bSIGBUS\b|Access Violation|0xc0000005|Fatal error:)",
    re.IGNORECASE,
)
_ROSLYN_ERR_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s*(?P<code>[A-Z]*\d*)\s*:\s*(?P<message>.+)$"
)
_TS_COLON_ERR_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+)\s*-\s*error\s+(?P<code>TS\d+):\s*(?P<message>.+)$"
)
_MSVC_ERR_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+)(?:,(?P<col>\d+))?\)\s*:\s*(?:fatal )?error\s+(?P<code>[A-Z]+\d+):\s*(?P<message>.+)$"
)
_MSVC_LINKER_ERR_RE = re.compile(
    r"^(?P<file>.+?)\s*:\s*(?:fatal )?error\s+(?P<code>[A-Z]+\d+):\s*(?P<message>.+)$"
)
_UHT_ERR_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+)\)\s*:\s*[Ee]rror:\s*(?P<message>.+)$"
)
_GCC_CLANG_ERR_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s*(?:fatal )?error:\s*(?P<message>.+)$"
)
_RUST_ERR_RE = re.compile(r"^error(?:\[(?P<code>E\d+)\])?:\s*(?P<message>.+)$")
_RUST_LOC_RE = re.compile(r"^\s*-->\s*(?P<file>.+?):(?P<line>\d+):(?P<col>\d+)\s*$")
_GODOT_ERR_RE = re.compile(
    r"^(?:SCRIPT ERROR|Parse Error|ERROR):\s*(?P<message>.+)$"
)
_GODOT_AT_RE = re.compile(r"(?:at:\s*|At:\s*)(?P<file>res://[^:\s]+):(?P<line>\d+)")
_UNREAL_ASSERT_RE = re.compile(
    r"(?:Assertion failed:|Ensure condition failed:|Fatal error:)\s*(?P<message>.+)$",
    re.IGNORECASE,
)
_BUNDLER_ERR_RE = re.compile(
    r"^(?:ERROR|Error|SyntaxError|TypeError|ReferenceError):\s*(?P<message>.+)$"
)
_WARNING_RE = re.compile(
    r"(?::\s*warning\s+[A-Z]*\d*:|\bwarning(?:\[[A-Za-z0-9_]+\])?:|\bWARNING:)",
    re.IGNORECASE,
)

ENGINE_MANIFEST_REL = ".game-agent/engine.yaml"

_MANIFEST_TEMPLATES: dict[str, str] = {
    "custom": """# game-expert-agent 声明式引擎配置（置于 <project>/.game-agent/engine.yaml）
# 注意：下方保护项只能“追加”，无法移除框架或基础引擎内置的安全红线。
engine: custom
display_name: Custom Game Engine
compile_command: ""
test_command: ""
log_paths: []
lock_files: []
process_names: []
protected_dirs:
  - build
  - out
protected_extensions: []
sidecar_extensions: []
protected_wipe_roots:
  - src
  - assets
private_path_prefixes:
  - src/
  - assets/
error_patterns: []
extra_packs: []
""",
    "cpp": """# C++ / CMake / 自研引擎配置示例
engine: cpp-custom
display_name: Custom C++ Game Engine
compile_command: cmake --build build --config Debug
test_command: ctest --test-dir build --output-on-failure
log_paths:
  - build/build.log
process_names: []
protected_dirs:
  - build
  - out
  - bin
  - intermediate
protected_extensions:
  - .pak
  - .level
protected_wipe_roots:
  - src
  - assets
  - content
private_path_prefixes:
  - src/
  - assets/
  - content/
error_patterns: []
extra_packs: []
""",
    "rust": """# Rust / Bevy 引擎配置示例
engine: bevy
display_name: Bevy / Rust Game
compile_command: cargo check --all-targets
test_command: cargo test
log_paths: []
protected_dirs:
  - target
protected_extensions:
  - .scn
  - .ron
protected_wipe_roots:
  - src
  - assets
private_path_prefixes:
  - src/
  - assets/
error_patterns: []
extra_packs: []
""",
    "lua": """# Lua / LÖVE / Defold / 自研脚本引擎配置示例
engine: lua-custom
display_name: Custom Lua Game Engine
compile_command: ""
test_command: ""
log_paths: []
protected_dirs:
  - build
  - dist
protected_extensions: []
protected_wipe_roots:
  - src
  - assets
  - scripts
private_path_prefixes:
  - src/
  - assets/
  - scripts/
error_patterns: []
extra_packs: []
""",
    "web": """# Web / Three.js / Phaser / Babylon.js / PixiJS 配置示例
engine: web-custom
display_name: Web Game Engine
compile_command: npm run build
test_command: npm test
log_paths: []
protected_dirs:
  - node_modules
  - dist
  - build
protected_extensions:
  - .glb
  - .ktx2
  - .wasm
protected_wipe_roots:
  - src
  - public
  - assets
private_path_prefixes:
  - src/
  - public/
  - assets/
error_patterns: []
extra_packs: []
""",
}


@dataclass(frozen=True)
class GuardrailSpec:
    """单个引擎的不可变安全边界描述（供 hooks.py 与 improve.py 共用）。"""

    protected_dirs: frozenset[str] = frozenset({".git", ".svn"})
    sidecar_extensions: frozenset[str] = frozenset()
    serialized_asset_extensions: frozenset[str] = frozenset()
    protected_wipe_roots: frozenset[str] = frozenset()
    private_path_prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class EngineDetection:
    """引擎探测结果；auto_hook=False 表示普通非游戏仓库，PreToolUse 自动放行。"""

    matched: bool
    engine_id: str
    confidence: float = 0.0
    auto_hook: bool = False
    sub_engine: str | None = None
    reason: str = ""


class EngineAdapter(Protocol):
    """引擎适配器协议：所有内置引擎与本地插件均实现该薄接口。"""

    engine_id: str
    display_name: str
    priority: int

    def detect(self, project_root: Path) -> EngineDetection: ...

    def guardrail_spec(self, project_root: Path) -> GuardrailSpec: ...

    def profile(self, project_root: Path, **kwargs: Any) -> dict[str, Any]: ...

    def inspect_lock(self, project_root: Path) -> dict[str, Any]: ...

    def diagnose_log(
        self,
        project_root: Path,
        log_path: str | Path | None = None,
        max_errors: int = 50,
    ) -> dict[str, Any]: ...

    def batch_check(
        self,
        project_root: Path,
        mode: str = "compile",
        *,
        executable: str | Path | None = None,
        test_filter: str | None = None,
        timeout_sec: int = 600,
    ) -> dict[str, Any]: ...

    def qa_scan(
        self,
        project_root: Path,
        files: Sequence[str],
        *,
        profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def select_packs(self, profile: dict[str, Any]) -> list[str]: ...


def detect_vcs(project_root: Path) -> str:
    """向上最多回溯 4 层探测 Git / SVN 工作副本标记。"""
    has_git = False
    has_svn = False
    current = project_root
    for _ in range(4):
        if (current / ".git").exists():
            has_git = True
        if (current / ".svn").exists():
            has_svn = True
        if current.parent == current:
            break
        current = current.parent

    if has_git and has_svn:
        return "both"
    if has_git:
        return "git"
    if has_svn:
        return "svn"
    return "none"


def read_tail_text(path: Path, max_bytes: int = 2_097_152) -> tuple[str, bool]:
    """从日志尾部读取最多 max_bytes，防止大日志撑爆内存或上下文。"""
    size = path.stat().st_size
    if size <= max_bytes:
        return path.read_text(encoding="utf-8", errors="replace"), False

    with path.open("rb") as fh:
        fh.seek(size - max_bytes)
        raw = fh.read()
    # 从中间 seek 可能切到半行，丢弃首行以免解析出残缺错误项。
    newline_pos = raw.find(b"\n")
    if newline_pos != -1:
        raw = raw[newline_pos + 1 :]
    return raw.decode("utf-8", errors="replace"), True


def is_lockfile_held(lockfile: Path) -> bool:
    """以非阻塞方式尝试加锁，判断锁文件是否仍被活跃进程持有。"""
    try:
        with lockfile.open("r+b") as fh:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                return False

            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return True


def list_process_pids(image_names: Sequence[str]) -> list[int]:
    """枚举本机匹配进程名的 PID 列表（Windows 用 Toolhelp32 快照，避免沙箱下 tasklist 超时卡顿）。"""
    targets = {name.lower() for name in image_names if name}
    if not targets:
        return []
    if sys.platform == "win32":
        return _list_process_pids_win32(targets)

    pids: list[int] = []
    seen: set[int] = set()
    try:
        for name in image_names:
            proc = subprocess.run(
                ["pgrep", "-x", name],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in proc.stdout.splitlines():
                if line.strip().isdigit():
                    pid = int(line.strip())
                    if pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
    except (OSError, subprocess.SubprocessError):
        return pids
    return pids


def _list_process_pids_win32(targets: set[str]) -> list[int]:
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snapshot == ctypes.c_void_p(-1).value or snapshot == -1:
        return []
    pids: list[int] = []
    seen: set[int] = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return []
        while True:
            exe = entry.szExeFile.lower()
            pid = int(entry.th32ProcessID)
            if exe in targets and pid not in seen:
                seen.add(pid)
                pids.append(pid)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return pids


def run_subprocess(
    command: list[str] | str,
    cwd: Path,
    timeout_sec: int,
    *,
    shell: bool = False,
) -> tuple[int | None, bool, float, str, str]:
    """执行外部构建/测试命令并返回退出码、超时标记、耗时与输出。"""
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            timeout=timeout_sec,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=shell,
            check=False,
        )
        return (
            completed.returncode,
            False,
            round(time.perf_counter() - started, 2),
            completed.stdout or "",
            completed.stderr or "",
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return None, True, round(time.perf_counter() - started, 2), stdout, stderr
    except OSError as exc:
        return 127, False, round(time.perf_counter() - started, 2), "", str(exc)


def parse_generic_build_log(
    text: str,
    max_errors: int = 50,
    extra_error_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """解析多编译器/多引擎构建与运行日志（Roslyn/MSVC/Clang/GCC/TS/Rust/Godot/Unreal/Node）。"""
    lines = text.splitlines()
    compile_errors: list[dict[str, Any]] = []
    seen_errors: set[tuple[str, int, int, str, str]] = set()
    native_crash_lines: list[str] = []
    warning_count = 0

    compiled_extra: list[re.Pattern[str]] = []
    for raw in extra_error_patterns:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            compiled_extra.append(re.compile(raw))
        except re.error:
            continue

    def _add_error(file: str, line_no: int, col: int, code: str, message: str) -> None:
        key = (file.strip(), line_no, col, code.strip(), message.strip())
        if key in seen_errors or len(compile_errors) >= max_errors:
            return
        seen_errors.add(key)
        compile_errors.append(
            {
                "file": key[0],
                "line": key[1],
                "column": key[2],
                "code": key[3],
                "message": key[4],
            }
        )

    index = 0
    total = len(lines)
    while index < total:
        raw_line = lines[index]
        stripped = raw_line.strip()
        if not stripped:
            index += 1
            continue

        # 先匹配编译/链接/UHT 错误，避免 Clang 缺头文件 `fatal error:` 被误判为 native_crash。
        if match := _ROSLYN_ERR_RE.match(stripped):
            _add_error(
                match.group("file"),
                int(match.group("line")),
                int(match.group("col")),
                match.group("code") or "MSBUILD",
                match.group("message"),
            )
        elif match := _TS_COLON_ERR_RE.match(stripped):
            _add_error(
                match.group("file"),
                int(match.group("line")),
                int(match.group("col")),
                match.group("code"),
                match.group("message"),
            )
        elif match := _MSVC_ERR_RE.match(stripped):
            _add_error(
                match.group("file"),
                int(match.group("line")),
                int(match.group("col") or 0),
                match.group("code"),
                match.group("message"),
            )
        elif match := _MSVC_LINKER_ERR_RE.match(stripped):
            _add_error(
                match.group("file"),
                0,
                0,
                match.group("code"),
                match.group("message"),
            )
        elif match := _UHT_ERR_RE.match(stripped):
            _add_error(
                match.group("file"),
                int(match.group("line")),
                0,
                "UHT",
                match.group("message"),
            )
        elif match := _GCC_CLANG_ERR_RE.match(stripped):
            _add_error(
                match.group("file"),
                int(match.group("line")),
                int(match.group("col")),
                "ERROR",
                match.group("message"),
            )
        elif _CRASH_RE.search(stripped) and not native_crash_lines:
            native_crash_lines = lines[index : min(index + 40, total)]
            if "fatal error:" not in stripped.lower():
                index += len(native_crash_lines)
                continue
        elif match := _RUST_ERR_RE.match(stripped):
            file_name, line_no, col_no = "", 0, 0
            if index + 1 < total:
                loc_match = _RUST_LOC_RE.match(lines[index + 1])
                if loc_match:
                    file_name = loc_match.group("file")
                    line_no = int(loc_match.group("line"))
                    col_no = int(loc_match.group("col"))
            _add_error(file_name, line_no, col_no, match.group("code") or "RUST", match.group("message"))
        elif match := _GODOT_ERR_RE.match(stripped):
            file_name, line_no = "", 0
            lookahead = " ".join(lines[index : min(index + 3, total)])
            at_match = _GODOT_AT_RE.search(lookahead)
            if at_match:
                file_name = at_match.group("file")
                line_no = int(at_match.group("line"))
            _add_error(file_name, line_no, 0, "GODOT", match.group("message"))
        elif match := _UNREAL_ASSERT_RE.search(stripped):
            _add_error("", 0, 0, "UNREAL", match.group("message"))
        elif match := _BUNDLER_ERR_RE.match(stripped):
            _add_error("", 0, 0, "ERROR", match.group("message"))
        else:
            matched_custom = False
            for pat in compiled_extra:
                if pat.search(stripped):
                    _add_error("", 0, 0, "CUSTOM", stripped)
                    matched_custom = True
                    break
            if not matched_custom and _WARNING_RE.search(stripped):
                warning_count += 1

        index += 1

    if native_crash_lines:
        status = "native_crash"
    elif compile_errors:
        status = "compile_error"
    else:
        status = "ok"

    return {
        "ok": status == "ok",
        "status": status,
        "compile_errors": compile_errors,
        "warning_count": warning_count,
        "resolved_earlier_errors": False,
        "domain_reload_errors": [],
        "native_crash_lines": native_crash_lines,
        "batchmode_failures": [],
    }


def load_engine_manifest(project_root: Path) -> dict[str, Any]:
    """安全加载 `<project>/.game-agent/engine.yaml`（缺失或损坏时返回空字典）。"""
    manifest_file = project_root / ENGINE_MANIFEST_REL
    if not manifest_file.is_file():
        return {}
    try:
        loaded = yaml.safe_load(manifest_file.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, yaml.YAMLError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def merge_guardrail_specs(base: GuardrailSpec, manifest: dict[str, Any]) -> GuardrailSpec:
    """将 engine.yaml 的自定义保护项以“只增不减”的方式并入基础安全边界。"""
    if not manifest:
        return base

    def _norm_names(raw: Any) -> set[str]:
        if not isinstance(raw, list):
            return set()
        return {str(item).strip().lower() for item in raw if str(item).strip()}

    def _norm_exts(raw: Any) -> set[str]:
        if not isinstance(raw, list):
            return set()
        result: set[str] = set()
        for item in raw:
            ext = str(item).strip().lower()
            if not ext:
                continue
            result.add(ext if ext.startswith(".") else f".{ext}")
        return result

    raw_prefixes = manifest.get("private_path_prefixes")
    extra_prefixes = tuple(
        str(p).strip().lower() for p in raw_prefixes if isinstance(raw_prefixes, list) and str(p).strip()
    ) if isinstance(raw_prefixes, list) else ()
    merged_prefixes = tuple(dict.fromkeys((*base.private_path_prefixes, *extra_prefixes)))

    return GuardrailSpec(
        protected_dirs=base.protected_dirs | _norm_names(manifest.get("protected_dirs")),
        sidecar_extensions=base.sidecar_extensions | _norm_exts(manifest.get("sidecar_extensions")),
        serialized_asset_extensions=base.serialized_asset_extensions
        | _norm_exts(manifest.get("protected_extensions")),
        protected_wipe_roots=base.protected_wipe_roots | _norm_names(manifest.get("protected_wipe_roots")),
        private_path_prefixes=merged_prefixes,
    )


def render_engine_manifest_template(template: str = "custom") -> str:
    """返回指定模板类型的 `.game-agent/engine.yaml` 初始内容。"""
    key = template.strip().lower()
    if key not in _MANIFEST_TEMPLATES:
        choices = ", ".join(sorted(_MANIFEST_TEMPLATES.keys()))
        raise ValueError(f"不支持的 engine.yaml 模板：{template}（可选：{choices}）")
    return _MANIFEST_TEMPLATES[key]


def write_engine_manifest_template(
    project_path: str | Path,
    template: str = "custom",
    *,
    force: bool = False,
) -> Path:
    """在目标工程生成 `.game-agent/engine.yaml`（默认不覆盖已有文件）。"""
    root = Path(project_path).resolve()
    target = root / ENGINE_MANIFEST_REL
    if target.exists() and not force:
        raise FileExistsError(f"配置文件已存在：{target.as_posix()}（如需覆盖请传 --force）")
    content = render_engine_manifest_template(template)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def resolve_manifest_log_path(
    root: Path,
    explicit_path: str | Path | None,
    manifest: dict[str, Any],
) -> Path | None:
    """优先使用显式日志路径，其次返回 engine.yaml `log_paths` 中首个存在的文件。"""
    if explicit_path is not None:
        return Path(explicit_path)
    for rel in manifest.get("log_paths") or []:
        cand = root / str(rel)
        if cand.is_file():
            return cand
    return None


def diagnose_log_file(
    resolved: Path | None,
    manifest: dict[str, Any],
    *,
    max_errors: int = 50,
) -> dict[str, Any]:
    """统一的日志尾部读取与多编译器诊断入口（供非 Unity 适配器复用）。"""
    if resolved is None or not resolved.is_file():
        return {
            "ok": False,
            "status": "not_found",
            "log_path": resolved.as_posix() if resolved else None,
            "truncated": False,
            "compile_errors": [],
            "warning_count": 0,
            "resolved_earlier_errors": False,
            "domain_reload_errors": [],
            "native_crash_lines": [],
            "batchmode_failures": [],
        }
    text, truncated = read_tail_text(resolved)
    result = parse_generic_build_log(
        text,
        max_errors=max_errors,
        extra_error_patterns=manifest.get("error_patterns") or (),
    )
    result["log_path"] = resolved.as_posix()
    result["truncated"] = truncated
    return result


def read_package_json(project_root: Path) -> dict[str, Any]:
    """安全读取项目根目录 `package.json`。"""
    pkg_file = project_root / "package.json"
    if not pkg_file.is_file():
        return {}
    try:
        data = json.loads(pkg_file.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def detect_js_package_manager(project_root: Path) -> str:
    """按锁文件推断 Node 包管理器。"""
    if (project_root / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (project_root / "yarn.lock").is_file():
        return "yarn"
    if (project_root / "bun.lockb").is_file() or (project_root / "bun.lock").is_file():
        return "bun"
    return "npm"


def inspect_manifest_lock(project_root: Path, manifest: dict[str, Any]) -> dict[str, Any] | None:
    """根据 engine.yaml 中的 lock_files / process_names 检测锁状态（未配置则返回 None）。"""
    lock_files = [str(p).strip() for p in (manifest.get("lock_files") or []) if str(p).strip()]
    proc_names = [str(n).strip() for n in (manifest.get("process_names") or []) if str(n).strip()]
    if not lock_files and not proc_names:
        return None

    pids = list_process_pids(proc_names) if proc_names else []
    held_path: str | None = None
    exists_path: str | None = None
    for rel in lock_files:
        candidate = (project_root / rel).resolve()
        if not candidate.is_file():
            continue
        exists_path = candidate.as_posix()
        if is_lockfile_held(candidate):
            held_path = candidate.as_posix()
            break

    if held_path or pids:
        return {
            "lockfile_exists": bool(exists_path),
            "lockfile_path": held_path or exists_path,
            "lockfile_held": bool(held_path),
            "running_pids": pids,
            "status": "editor_running",
            "recommendation": "检测到引擎编辑器或构建锁正在占用工程，请优先走实时工具或关闭后再执行离线检查。",
        }
    if exists_path:
        return {
            "lockfile_exists": True,
            "lockfile_path": exists_path,
            "lockfile_held": False,
            "running_pids": pids,
            "status": "stale_lockfile",
            "recommendation": "检测到未被占用的残留锁文件，确认无引擎进程运行后可继续。",
        }
    return {
        "lockfile_exists": False,
        "lockfile_path": None,
        "lockfile_held": False,
        "running_pids": pids,
        "status": "free",
        "recommendation": "工程未被锁定，可安全执行离线校验。",
    }


def run_manifest_command(
    project_root: Path,
    command: str,
    log_name: str,
    *,
    timeout_sec: int,
    extra_error_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """执行声明式或自动推断的 Shell 命令，写入日志并用通用解析器诊断。"""
    log_file = project_root / ".game-agent" / "logs" / log_name
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.unlink(missing_ok=True)

    exit_code, timed_out, duration_sec, stdout, stderr = run_subprocess(
        command, project_root, timeout_sec, shell=True
    )
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    log_file.write_text(combined + ("\n" if combined else ""), encoding="utf-8")

    diagnosis = parse_generic_build_log(combined, extra_error_patterns=extra_error_patterns)
    diagnosis["log_path"] = log_file.as_posix()
    diagnosis["truncated"] = False

    ok = not timed_out and exit_code == 0 and bool(diagnosis["ok"])
    if timed_out:
        status = "timeout"
    elif ok:
        status = "ok"
    elif not diagnosis["ok"]:
        status = diagnosis["status"]
    else:
        status = "failed"

    return {
        "ok": ok,
        "status": status,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "command": [command],
        "log_path": log_file.as_posix(),
        "diagnosis": diagnosis,
    }
