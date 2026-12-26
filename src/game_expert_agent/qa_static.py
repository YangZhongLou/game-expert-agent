"""跨引擎确定性静态 QA 审查器：拦截每帧热路径分配/查找、边界越界与资源泄漏。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.registry import detect_engine

_IGNORE_MARKERS = ("game-agent:ignore", "unity-agent:ignore")
_IF_RE = re.compile(r"^\s*#\s*if\b(.*)$")
_ELIF_RE = re.compile(r"^\s*#\s*elif\b(.*)$")
_ELSE_RE = re.compile(r"^\s*#\s*else\b")
_ENDIF_RE = re.compile(r"^\s*#\s*endif\b")
_C_COMMENT_OR_STRING_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|@\"(?:\"\"|[^\"])*\"|`(?:\\.|[^`\\])*`|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'"
)
_HASH_COMMENT_OR_STRING_RE = re.compile(
    r"#[^\n]*|\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'"
)
_EMPTY_CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}")

# Unity 规则
_USING_UNITY_EDITOR_RE = re.compile(r"^\s*using\s+UnityEditor(?:\s*\.\s*[\w.]+)?\s*;")
_ASYNC_VOID_RE = re.compile(r"\basync\s+void\s+[A-Za-z_]\w*\s*\(")
_UNITY_HOTPATH_RE = re.compile(r"\bvoid\s+(?:Update|LateUpdate|FixedUpdate|_Process|_PhysicsProcess)\s*\(")
_UNITY_LOOKUP_RE = re.compile(
    r"(?:\bGameObject\.Find\s*\(|\bFind(?:First|Any)?Objects?OfType\s*[<(]|\bResources\.Load(?:Async|All)?\s*[<(])"
)
_CS_HOTPATH_GC_RE = re.compile(
    r"(?:\bnew\s+(?:List|Dictionary|HashSet|Queue|Stack)\s*<|\.(?:ToList|ToArray|Where|Select|OrderBy|GroupBy)\s*\()"
)
_EVENT_SUB_RE = re.compile(r"\+=(?!\s*(?:\d+(?:\.\d+)?[fFdDmM]?\s*;|\"\"))")

# Unreal 规则
_UE_TICK_RE = re.compile(r"\b(?:Tick|TickComponent)\s*\(")
_UE_LOOKUP_RE = re.compile(
    r"(?:\bUGameplayStatics::GetAllActorsOfClass\s*\(|\bTActorIterator\s*<|\bLoadObject\s*<|\bStaticLoadObject\s*\(|\bConstructorHelpers::)"
)
_UE_EDITOR_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*["<](?:UnrealEd|Editor|AssetToolsModule)\.h[">]')
_UE_RAW_UPTR_RE = re.compile(
    r"^\s*(?:UObject|AActor|UActorComponent|USceneComponent|UUserWidget|UTexture\w*|UStaticMesh|USkeletalMesh|UMaterial\w*)\s*\*\s*[A-Za-z_]\w*\s*(?:=[^;]*)?;"
)

# Godot GDScript 规则
_GD_PROCESS_RE = re.compile(r"^\s*func\s+(?:_process|_physics_process)\s*\(")
_GD_LOOKUP_RE = re.compile(r"(?:\bget_node\s*\(|\bfind_child\s*\(|\bResourceLoader\.load\s*\(|\bload\s*\()")

# Cocos Creator 规则
_COCOS_UPDATE_RE = re.compile(r"\b(?:update|lateUpdate)\s*\([^)]*\)\s*(?::\s*[\w<>]+\s*)?\{")
_COCOS_LOOKUP_RE = re.compile(
    r"(?:\bfind\s*\(|\bgetComponent(?:sInChildren|InChildren|s)?\s*[<(]|\bresources\.load\s*\()"
)
_COCOS_ALLOC_RE = re.compile(r"\bnew\s+(?:Vec[234]|Color|Mat[34]|Quat|Node)\s*\(")

# Three.js / R3F 规则
_THREE_LOOP_RE = re.compile(
    r"(?:\bfunction\s+(?:animate|renderLoop|tick|update)\s*\(|\b(?:animate|renderLoop|tick|update)\s*\([^)]*\)\s*(?::\s*[\w<>]+\s*)?\{|\brequestAnimationFrame\s*\(|\buseFrame\s*\()"
)
_THREE_USEFRAME_RE = re.compile(r"\buseFrame\s*\(")
_THREE_MATH_ALLOC_RE = re.compile(
    r"\bnew\s+(?:THREE\.)?(?:Vector[234]|Matrix[34]|Quaternion|Euler|Color|Raycaster|Box[23]|Sphere|Plane|Frustum)\s*\("
)
_THREE_GPU_ALLOC_RE = re.compile(
    r"\bnew\s+(?:THREE\.)?(?:\w+Geometry|\w+Material|\w*Texture|Mesh|WebGLRenderTarget)\s*\("
)
_THREE_LOOKUP_RE = re.compile(r"(?:\bgetObjectByName\s*\(|\bgetObjectById\s*\(|\.traverse\s*\()")
_R3F_SETSTATE_RE = re.compile(r"\bset[A-Z]\w*\s*\(")
_THREE_DISPOSABLE_CREATE_RE = re.compile(
    r"\bnew\s+(?:THREE\.)?(?:\w+Geometry|\w+Material|\w*Texture|WebGLRenderTarget)\s*\("
)

# Python 规则
_PY_BARE_EXCEPT_RE = re.compile(r"^\s*except\s*(?:Exception\b[^:]*)?:\s*$")


def scan_file(
    file_path: str | Path,
    *,
    engine: str = "generic",
    is_editor_module: bool = False,
    display_path: str | None = None,
) -> list[dict[str, Any]]:
    """按引擎与文件类型执行静态 QA 检查（error 会阻断交付，warning 仅提示）。"""
    path = Path(file_path)
    if not path.is_file():
        return []

    label = display_path or path.as_posix()
    ext = path.suffix.lower()
    raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")
    ignored = {idx for idx, line in enumerate(raw_lines, start=1) if any(m in line for m in _IGNORE_MARKERS)}
    eng = engine.strip().lower()

    if ext == ".cs":
        if eng == "unity":
            return _scan_unity_cs(normalized, ignored, label, is_editor_module)
        return _scan_generic_cs(normalized, ignored, label)

    if eng == "unreal" and ext in (".h", ".hpp", ".cpp", ".cc"):
        return _scan_unreal_cpp(normalized, raw_lines, ignored, label, ext, is_editor_module)

    if eng == "godot" and ext == ".gd":
        return _scan_godot_gd(normalized, raw_lines, ignored, label)

    if eng == "cocos" and ext in (".ts", ".js", ".tsx", ".jsx"):
        return _scan_cocos_ts(normalized, ignored, label)

    if eng == "threejs" and ext in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
        return _scan_threejs(normalized, ignored, label)

    if ext == ".py":
        return _scan_python(normalized, ignored, label)

    if ext in (".cpp", ".cc", ".h", ".hpp", ".ts", ".tsx", ".js", ".jsx", ".rs"):
        return _scan_empty_catch(_strip_with_regex(normalized, _C_COMMENT_OR_STRING_RE), ignored, label)

    return []


def scan_touched_files(
    project_root: str | Path,
    touched_paths: Sequence[str],
    *,
    engine: str = "auto",
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """批量审查改动涉及的源码文件，返回供 pipeline Stage 3 与 MCP 使用的结构化结果。"""
    root = Path(project_root).resolve()
    if engine == "auto":
        resolved_engine = str((profile or {}).get("engine") or detect_engine(root)[0].engine_id)
    else:
        resolved_engine = engine.strip().lower()

    modules = (profile or {}).get("modules") or (profile or {}).get("assemblies") or []
    findings: list[dict[str, Any]] = []

    for raw_path in touched_paths:
        candidate = Path(raw_path)
        full_path = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if not full_path.is_file() or not full_path.is_relative_to(root):
            continue
        rel_posix = full_path.relative_to(root).as_posix()
        is_editor = _is_editor_path(rel_posix, modules)
        findings.extend(
            scan_file(full_path, engine=resolved_engine, is_editor_module=is_editor, display_path=rel_posix)
        )

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    defects = [f"{f['file']}:{f['line']} [{f['rule']}] {f['message']}" for f in errors]
    return {
        "ok": len(errors) == 0,
        "engine": resolved_engine,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "findings": findings,
        "defects": defects,
    }


def _scan_unity_cs(text: str, ignored: set[int], label: str, is_editor: bool) -> list[dict[str, Any]]:
    lines = _strip_with_regex(text, _C_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    editor_guard_stack: list[bool] = []
    brace_depth = 0
    hotpath_pending = False
    hotpath_exit_depth: int | None = None
    has_sub = False
    has_unsub = False

    for line_no, code in enumerate(lines, start=1):
        is_ignored = line_no in ignored
        if _update_guard_stack(code.strip(), editor_guard_stack, "UNITY_EDITOR"):
            continue

        if not is_ignored and not is_editor and not any(editor_guard_stack) and _USING_UNITY_EDITOR_RE.match(code):
            findings.append(_finding(label, line_no, "runtime-using-unityeditor", "error", "非 Editor 程序集引用了 UnityEditor，请包裹 `#if UNITY_EDITOR` 或移入 Editor 目录。"))
        if not is_ignored and _ASYNC_VOID_RE.search(code):
            findings.append(_finding(label, line_no, "bare-async-void", "error", "检测到裸 `async void`，请改用 `UniTaskVoid`/`Task` 并显式处理异常。"))
        if not is_ignored:
            if _EVENT_SUB_RE.search(code):
                has_sub = True
            if "-=" in code:
                has_unsub = True

        in_hotpath, hotpath_pending, hotpath_exit_depth, brace_depth = _track_brace_scope(
            code, _UNITY_HOTPATH_RE, hotpath_pending, hotpath_exit_depth, brace_depth
        )
        if in_hotpath and not is_ignored:
            if _UNITY_LOOKUP_RE.search(code):
                findings.append(_finding(label, line_no, "update-hotpath-lookup", "error", "每帧回调内禁止高频查找或 Resources.Load，请缓存引用。"))
            if _CS_HOTPATH_GC_RE.search(code):
                findings.append(_finding(label, line_no, "update-hotpath-gc", "error", "每帧回调内存在集合分配或 LINQ 调用，会产生持续 GC 抖动。"))

    if has_sub and not has_unsub:
        findings.append(_finding(label, 1, "unmatched-event-subscribe", "warning", "文件存在事件订阅 `+=` 但未见对应 `-=`，请确认生命周期配对释放。"))
    findings.extend(_scan_empty_catch(lines, ignored, label))
    return findings


def _scan_generic_cs(text: str, ignored: set[int], label: str) -> list[dict[str, Any]]:
    lines = _strip_with_regex(text, _C_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    brace_depth = 0
    hotpath_pending = False
    hotpath_exit_depth: int | None = None
    for line_no, code in enumerate(lines, start=1):
        is_ignored = line_no in ignored
        if not is_ignored and _ASYNC_VOID_RE.search(code):
            findings.append(_finding(label, line_no, "bare-async-void", "error", "检测到裸 `async void`，请改用 `Task` 并显式处理异常。"))
        in_hotpath, hotpath_pending, hotpath_exit_depth, brace_depth = _track_brace_scope(
            code, _UNITY_HOTPATH_RE, hotpath_pending, hotpath_exit_depth, brace_depth
        )
        if in_hotpath and not is_ignored and _CS_HOTPATH_GC_RE.search(code):
            findings.append(_finding(label, line_no, "update-hotpath-gc", "error", "每帧回调内存在集合分配或 LINQ 调用，会产生持续 GC 抖动。"))
    findings.extend(_scan_empty_catch(lines, ignored, label))
    return findings


def _scan_unreal_cpp(
    text: str,
    raw_lines: list[str],
    ignored: set[int],
    label: str,
    ext: str,
    is_editor: bool,
) -> list[dict[str, Any]]:
    # 先保留 #include 行字面量供头文件检测，再剥离注释。
    lines = _strip_with_regex(text, _C_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    editor_guard_stack: list[bool] = []
    brace_depth = 0
    tick_pending = False
    tick_exit_depth: int | None = None

    for line_no, code in enumerate(lines, start=1):
        raw_line = raw_lines[line_no - 1]
        is_ignored = line_no in ignored
        if _update_guard_stack(code.strip(), editor_guard_stack, "WITH_EDITOR"):
            continue

        if (
            not is_ignored
            and not is_editor
            and not any(editor_guard_stack)
            and _UE_EDITOR_INCLUDE_RE.match(raw_line)
        ):
            findings.append(_finding(label, line_no, "ue-runtime-editor-include", "error", "非 Editor 模块直接包含了编辑器头文件，请包裹 `#if WITH_EDITOR`。"))

        in_tick, tick_pending, tick_exit_depth, brace_depth = _track_brace_scope(
            code, _UE_TICK_RE, tick_pending, tick_exit_depth, brace_depth
        )
        if in_tick and not is_ignored and _UE_LOOKUP_RE.search(code):
            findings.append(_finding(label, line_no, "ue-tick-hotpath-lookup", "error", "Tick/TickComponent 内禁止执行 GetAllActorsOfClass / TActorIterator / LoadObject 等重操作。"))

        if ext in (".h", ".hpp") and not is_ignored and _UE_RAW_UPTR_RE.match(code):
            prev_text = "\n".join(raw_lines[max(0, line_no - 4) : line_no - 1])
            if "UPROPERTY" not in prev_text and "TObjectPtr" not in raw_line:
                findings.append(_finding(label, line_no, "ue-raw-uobject-ptr", "warning", "头文件中裸 UObject 指针未见 `UPROPERTY()`，可能导致 GC 悬空或无法追踪引用。"))

    findings.extend(_scan_empty_catch(lines, ignored, label))
    return findings


def _scan_godot_gd(text: str, raw_lines: list[str], ignored: set[int], label: str) -> list[dict[str, Any]]:
    lines = _strip_with_regex(text, _HASH_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    in_process_indent: int | None = None

    for line_no, code in enumerate(lines, start=1):
        stripped = code.strip()
        if not stripped:
            continue
        indent = len(raw_lines[line_no - 1]) - len(raw_lines[line_no - 1].lstrip(" \t"))
        if in_process_indent is not None and indent <= in_process_indent:
            in_process_indent = None
        if _GD_PROCESS_RE.match(code):
            in_process_indent = indent
            continue
        if in_process_indent is not None and line_no not in ignored and _GD_LOOKUP_RE.search(code):
            findings.append(_finding(label, line_no, "godot-process-hotpath-lookup", "error", "`_process`/`_physics_process` 内禁止高频 `get_node`/`find_child`/`load()`，请在 `_ready()` 缓存。"))
    return findings


def _scan_cocos_ts(text: str, ignored: set[int], label: str) -> list[dict[str, Any]]:
    lines = _strip_with_regex(text, _C_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    brace_depth = 0
    update_pending = False
    update_exit_depth: int | None = None

    for line_no, code in enumerate(lines, start=1):
        is_ignored = line_no in ignored
        in_update, update_pending, update_exit_depth, brace_depth = _track_brace_scope(
            code, _COCOS_UPDATE_RE, update_pending, update_exit_depth, brace_depth
        )
        if in_update and not is_ignored:
            if _COCOS_LOOKUP_RE.search(code):
                findings.append(_finding(label, line_no, "cocos-update-hotpath-lookup", "error", "`update`/`lateUpdate` 内禁止高频查找节点/组件或动态加载资源，请缓存引用。"))
            if _COCOS_ALLOC_RE.search(code):
                findings.append(_finding(label, line_no, "cocos-update-hotpath-alloc", "error", "`update`/`lateUpdate` 内频繁 `new Vec/Color/Mat4/Quat/Node` 会引发 GC 抖动，请复用临时对象。"))
    findings.extend(_scan_empty_catch(lines, ignored, label))
    return findings


def _scan_threejs(text: str, ignored: set[int], label: str) -> list[dict[str, Any]]:
    lines = _strip_with_regex(text, _C_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    brace_depth = 0
    loop_pending = False
    loop_exit_depth: int | None = None
    in_useframe_depth: int | None = None
    has_disposable_create = False
    has_dispose_call = ".dispose(" in "\n".join(lines)

    for line_no, code in enumerate(lines, start=1):
        is_ignored = line_no in ignored
        if not is_ignored and _THREE_DISPOSABLE_CREATE_RE.search(code):
            has_disposable_create = True

        was_in_loop = loop_exit_depth is not None
        starts_useframe = bool(_THREE_USEFRAME_RE.search(code))
        in_loop, loop_pending, loop_exit_depth, brace_depth = _track_brace_scope(
            code, _THREE_LOOP_RE, loop_pending, loop_exit_depth, brace_depth
        )
        # 单行 `useFrame(() => { ... });` 退出深度会立刻清零，需按当行 `in_loop` 标记判定。
        in_useframe = in_useframe_depth is not None or (starts_useframe and in_loop)
        if starts_useframe and not was_in_loop and loop_exit_depth is not None:
            in_useframe_depth = loop_exit_depth
        elif loop_exit_depth is None:
            in_useframe_depth = None

        if in_loop and not is_ignored:
            if _THREE_GPU_ALLOC_RE.search(code):
                findings.append(_finding(label, line_no, "three-hotpath-gpu-alloc", "error", "渲染循环内创建 Geometry/Material/Texture/Mesh 会导致显存泄漏与卡顿，请预先创建并复用。"))
            elif _THREE_MATH_ALLOC_RE.search(code):
                findings.append(_finding(label, line_no, "three-hotpath-alloc", "error", "渲染循环内 `new Vector/Matrix/Quaternion/Raycaster` 会产生持续 GC，请提升到循环外复用。"))
            if _THREE_LOOKUP_RE.search(code):
                findings.append(_finding(label, line_no, "three-hotpath-lookup", "error", "渲染循环内禁止高频 `getObjectByName`/`traverse` 遍历场景图，请缓存对象引用。"))
            if in_useframe and _R3F_SETSTATE_RE.search(code):
                findings.append(_finding(label, line_no, "r3f-useframe-setstate", "error", "R3F `useFrame` 内禁止调用 React `setState`，请直接修改 ref 属性避免每帧重渲染。"))

    if has_disposable_create and not has_dispose_call:
        findings.append(_finding(label, 1, "three-missing-dispose", "warning", "检测到创建 Three.js Geometry/Material/Texture/RenderTarget 但文件内未见 `.dispose()`，请确认卸载时释放 GPU 资源。"))
    findings.extend(_scan_empty_catch(lines, ignored, label))
    return findings


def _scan_python(text: str, ignored: set[int], label: str) -> list[dict[str, Any]]:
    lines = _strip_with_regex(text, _HASH_COMMENT_OR_STRING_RE)
    findings: list[dict[str, Any]] = []
    for idx, code in enumerate(lines):
        line_no = idx + 1
        if line_no in ignored or not _PY_BARE_EXCEPT_RE.match(code):
            continue
        if idx + 1 < len(lines) and lines[idx + 1].strip() == "pass":
            findings.append(_finding(label, line_no, "python-bare-except-pass", "warning", "检测到 `except: pass`，避免静默吞错。"))
    return findings


def _scan_empty_catch(lines: list[str], ignored: set[int], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    joined = "\n".join(lines)
    for match in _EMPTY_CATCH_RE.finditer(joined):
        line_no = joined.count("\n", 0, match.start()) + 1
        if line_no in ignored:
            continue
        findings.append(_finding(label, line_no, "empty-catch-block", "warning", "检测到空 `catch` 块，避免静默吞错。"))
    return findings


def _strip_with_regex(normalized_text: str, pattern: re.Pattern[str]) -> list[str]:
    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        newlines = "\n" * raw.count("\n")
        if raw.startswith(("//", "/*", "#")):
            return newlines
        return '""' + newlines

    return pattern.sub(_replace, normalized_text).split("\n")


def _track_brace_scope(
    code: str,
    header_re: re.Pattern[str],
    pending: bool,
    exit_depth: int | None,
    brace_depth: int,
) -> tuple[bool, bool, int | None, int]:
    if exit_depth is None and header_re.search(code):
        pending = True
    open_count = code.count("{")
    close_count = code.count("}")
    in_scope = exit_depth is not None or (pending and open_count > 0)
    if pending and open_count > 0:
        exit_depth = brace_depth
        pending = False
    brace_depth = max(0, brace_depth + open_count - close_count)
    if exit_depth is not None and brace_depth <= exit_depth:
        exit_depth = None
    return in_scope, pending, exit_depth, brace_depth


def _update_guard_stack(stripped: str, stack: list[bool], macro: str) -> bool:
    if m := _IF_RE.match(stripped):
        cond = m.group(1)
        stack.append(macro in cond and not bool(re.search(rf"!\s*{macro}", cond)))
        return True
    if (m := _ELIF_RE.match(stripped)) and stack:
        cond = m.group(1)
        stack[-1] = macro in cond and not bool(re.search(rf"!\s*{macro}", cond))
        return True
    if _ELSE_RE.match(stripped) and stack:
        stack[-1] = not stack[-1]
        return True
    if _ENDIF_RE.match(stripped):
        if stack:
            stack.pop()
        return True
    return False


def _is_editor_path(rel_posix: str, modules: Sequence[dict[str, Any]]) -> bool:
    if any(part.lower() in ("editor", "unrealed") for part in Path(rel_posix).parts[:-1]):
        return True
    best_len = -1
    best_is_editor = False
    for mod in modules:
        if not isinstance(mod, dict):
            continue
        mod_dir = str(mod.get("directory") or "").rstrip("/")
        if mod_dir and rel_posix.startswith(mod_dir + "/") and len(mod_dir) > best_len:
            best_len = len(mod_dir)
            best_is_editor = bool(mod.get("is_editor"))
    return best_is_editor


def _finding(file: str, line: int, rule: str, severity: str, message: str) -> dict[str, Any]:
    return {"file": file, "line": line, "rule": rule, "severity": severity, "message": message}
