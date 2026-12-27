"""跨引擎确定性静态 QA 审查器：拦截每帧热路径分配/查找、边界越界、资源泄漏与代码膨胀/死代码。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import detect_vcs
from game_expert_agent.engines.registry import detect_engine

MAX_METHOD_LINES = 80
MAX_NESTING_DEPTH = 3
MIN_COMMENTED_CODE_LINES = 5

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

_BRACE_EXTS = frozenset({".cs", ".cpp", ".cc", ".c", ".h", ".hpp", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".rs"})
_INDENT_EXTS = frozenset({".py", ".gd"})

# 通用结构与死代码规则
_CONTROL_KEYWORDS = frozenset(
    {
        "if", "else", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed",
        "return", "throw", "yield", "await", "case", "default", "delete", "new", "try", "finally",
        "do", "match", "sizeof", "typeof", "nameof",
    }
)
_CONTROL_HEADER_RE = re.compile(r"\b(?:if|else|for|foreach|while|do|switch|try|catch|finally|using|lock|fixed|match)\b")
_TYPE_DECL_RE = re.compile(r"\b(?:class|struct|interface|enum|record|namespace)\b")
_BRACE_METHOD_START_RE = re.compile(
    r"^(?:(?:public|private|protected|internal|static|virtual|override|abstract|sealed|async|extern|unsafe|"
    r"partial|readonly|inline|constexpr|export|default|pub(?:\([^)]*\))?|fn|func|function)\s+)*"
    r"(?:[\w:<>,\[\]\?*&~]+\s+)?([A-Za-z_~][\w:]*)\s*(?:<[^>{};=()]*>)?\s*\("
)
_ARROW_METHOD_START_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>\s*\{"
)
_INLINE_ARROW_CALLBACK_RE = re.compile(r",\s*\([^)]*\)\s*=>\s*$")
_INDENT_FUNC_RE = re.compile(r"^\s*(?:(?:async|static)\s+)?(?:def|func)\s+([A-Za-z_]\w*)\s*\(")
_INDENT_CONTROL_RE = re.compile(r"^\s*(?:if|elif|else|for|while|try|except|finally|with|match)\b")
_BRACE_DEAD_BRANCH_RE = re.compile(r"\bif\s*\(\s*(?:false|true|0)\s*\)")
_INDENT_DEAD_BRANCH_RE = re.compile(r"^\s*(?:if|elif)\s+(?:False|True|false|true)\s*:")
_CS_PRIVATE_METHOD_RE = re.compile(
    r"^\s*private\s+(?:[\w.<>,\[\]\?\s()*&]+?)\s+([A-Za-z_]\w*)\s*(?:<[^>{};=()]*>)?\s*\("
)
_TS_PRIVATE_METHOD_RE = re.compile(
    r"^\s*private\s+(?:(?:static|async|readonly|override)\s+)*([A-Za-z_]\w*)\s*(?:<[^>{};=()]*>)?\s*\("
)
_PARTIAL_TYPE_RE = re.compile(r"\bpartial\s+(?:class|struct|record)\b")
_COMMENT_CODE_PROSE_RE = re.compile(r"(?:https?://|<summary|</|@param|@return|@throws|\b(?:todo|fixme|note|hack):)", re.I)
_COMMENT_CODE_KW_RE = re.compile(
    r"^(?:if|for|foreach|while|switch|return|var|let|const|public|private|protected|internal|"
    r"def|func|class|using|import|from|await|yield|throw|new|self\.|this\.)\b"
)
_COMMENT_CODE_ASSIGN_OR_CALL_RE = re.compile(
    r"^[A-Za-z_][\w.\[\]]*\s*(?:[+\-*/]?=[^=]|:=|\([^)]*\)\s*;?\s*$)"
)
_HASH_DIRECTIVE_PREFIXES = ("#!", "# type:", "# noqa", "# pragma", "# region", "# endregion", "# pylint", "# mypy", "# ruff")
_BRACE_SPLIT_RE = re.compile(r"([{}])")

# 引擎通过反射/生命周期调度的私有回调，禁止误报为未使用方法。
_MAGIC_LIFECYCLE_METHODS = frozenset(
    {
        # Unity
        "Awake", "Start", "Update", "LateUpdate", "FixedUpdate",
        "OnEnable", "OnDisable", "OnDestroy", "OnValidate", "Reset", "OnGUI",
        "OnApplicationQuit", "OnApplicationPause", "OnApplicationFocus",
        "OnBecameVisible", "OnBecameInvisible", "OnRenderObject", "OnPostRender",
        "OnPreRender", "OnPreCull", "OnRenderImage", "OnAudioFilterRead",
        "OnDrawGizmos", "OnDrawGizmosSelected", "OnAnimatorIK", "OnAnimatorMove",
        "OnTransformChildrenChanged", "OnTransformParentChanged",
        "OnRectTransformDimensionsChange", "OnBeforeTransformParentChanged",
        "OnCanvasGroupChanged", "OnDidApplyAnimationProperties",
        "OnParticleCollision", "OnParticleTrigger", "OnJointBreak", "OnJointBreak2D",
        "OnControllerColliderHit", "OnServerInitialized", "OnConnectedToServer",
        "OnDisconnectedFromServer", "OnInspectorGUI", "OnSceneGUI", "CreateGUI",
        "OnFocus", "OnLostFocus", "OnHierarchyChange", "OnProjectChange", "OnSelectionChange",
        # Cocos
        "onLoad", "start", "update", "lateUpdate", "onEnable", "onDisable", "onDestroy",
        "onFocusInEditor", "onLostFocusInEditor", "resetInEditor", "onRestore",
        # Godot C#
        "_Ready", "_Process", "_PhysicsProcess", "_Input", "_UnhandledInput",
        "_EnterTree", "_ExitTree", "_Notification", "_Draw",
    }
)
_MAGIC_LIFECYCLE_PREFIXES = (
    "OnTrigger", "OnCollision", "OnMouse", "OnPointer", "OnBeginDrag", "OnDrag", "OnEndDrag",
)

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
_UE_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*["<]([^">]+)[">]')
_UE_QUALIFIED_FUNC_RE = re.compile(r"^\s*(?:[\w:<>,*&~\s]+?\s+)?([A-Za-z_]\w*)::([A-Za-z_~]\w*)\s*\(")
_UE_CTOR_HELPER_RE = re.compile(r"\bConstructorHelpers::F(?:Object|Class)Finder\s*<")
_UE_BUILDCS_EDITOR_GUARD_RE = re.compile(
    r"\bif\s*\(\s*(?:Target\.bBuildEditor\b|Target\.Type\s*==\s*TargetType\.Editor\b)"
)
_UE_BUILDCS_DEP_RE = re.compile(r"\b(?:Public|Private|DynamicallyLoaded)DependencyModuleNames\.(?:Add|AddRange)\b")
_UE_BUILDCS_EDITOR_MOD_RE = re.compile(
    r'"(UnrealEd|EditorStyle|LevelEditor|AssetTools|Blutility|PropertyEditor|EditorSubsystem|Kismet)"'
)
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
    active, _ = _scan_file_internal(
        file_path,
        engine=engine,
        is_editor_module=is_editor_module,
        display_path=display_path,
    )
    return active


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
    all_ignored_rules: list[str] = []
    scanned_rels: list[str] = []

    for raw_path in touched_paths:
        candidate = Path(raw_path)
        full_path = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if not full_path.is_file() or not full_path.is_relative_to(root):
            continue
        rel_posix = full_path.relative_to(root).as_posix()
        scanned_rels.append(rel_posix)
        is_editor = _is_editor_path(rel_posix, modules)
        file_findings, file_ignored = _scan_file_internal(
            full_path,
            engine=resolved_engine,
            is_editor_module=is_editor,
            display_path=rel_posix,
        )
        findings.extend(file_findings)
        all_ignored_rules.extend(file_ignored)

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    defects = [f"{f['file']}:{f['line']} [{f['rule']}] {f['message']}" for f in errors]
    return {
        "ok": len(errors) == 0,
        "engine": resolved_engine,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "ignored_count": len(all_ignored_rules),
        "ignored_rules": list(dict.fromkeys(all_ignored_rules)),
        "diff_stats": collect_touched_diff_stats(root, scanned_rels),
        "findings": findings,
        "defects": defects,
    }


def collect_touched_diff_stats(project_root: Path, rel_paths: Sequence[str]) -> dict[str, Any] | None:
    """采集改动文件在 Git/SVN 下的增删行统计（失败或非 VCS 时返回 None）。"""
    unique_rels = list(dict.fromkeys(p.replace("\\", "/") for p in rel_paths if p))
    if not unique_rels:
        return None
    vcs = detect_vcs(project_root)
    if vcs == "none":
        return None
    if vcs in ("git", "both"):
        git_stats = _collect_git_diff_stats(project_root, unique_rels)
        if git_stats is not None or vcs == "git":
            return git_stats
    return _collect_svn_diff_stats(project_root, unique_rels)


def _scan_file_internal(
    file_path: str | Path,
    *,
    engine: str = "generic",
    is_editor_module: bool = False,
    display_path: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    path = Path(file_path)
    if not path.is_file():
        return [], []

    label = display_path or path.as_posix()
    ext = path.suffix.lower()
    raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")
    ignored = {idx for idx, line in enumerate(raw_lines, start=1) if any(m in line for m in _IGNORE_MARKERS)}
    eng = engine.strip().lower()

    if ext in _INDENT_EXTS:
        stripped_lines = _strip_with_regex(normalized, _HASH_COMMENT_OR_STRING_RE)
    elif ext in _BRACE_EXTS:
        stripped_lines = _strip_with_regex(normalized, _C_COMMENT_OR_STRING_RE)
    else:
        return [], []

    raw_findings: list[dict[str, Any]] = []
    extra_suppressed: list[str] = []

    if ext == ".cs":
        if eng == "unity":
            raw_findings, extra_suppressed = _scan_unity_cs(stripped_lines, ignored, label, is_editor_module)
        else:
            raw_findings = _scan_generic_cs(stripped_lines, label)
            if eng == "unreal" and path.name.lower().endswith(".build.cs"):
                raw_findings.extend(_scan_unreal_build_cs(normalized, label, is_editor_module))
    elif eng == "unreal" and ext in (".h", ".hpp", ".cpp", ".cc"):
        comment_lines = _strip_comments_keep_strings(normalized).split("\n")
        raw_findings = _scan_unreal_cpp(stripped_lines, raw_lines, comment_lines, label, ext, is_editor_module)
    elif eng == "godot" and ext == ".gd":
        raw_findings = _scan_godot_gd(stripped_lines, raw_lines, label)
    elif eng == "cocos" and ext in (".ts", ".js", ".tsx", ".jsx"):
        raw_findings = _scan_cocos_ts(stripped_lines, label)
    elif eng == "threejs" and ext in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
        raw_findings, extra_suppressed = _scan_threejs(stripped_lines, ignored, label)
    elif ext == ".py":
        raw_findings = _scan_python(stripped_lines, label)
    elif ext in _BRACE_EXTS:
        raw_findings = _scan_empty_catch(stripped_lines, label)

    raw_findings.extend(_scan_structure_and_dead_code(normalized, raw_lines, stripped_lines, ext, label))

    active: list[dict[str, Any]] = []
    suppressed = list(extra_suppressed)
    for item in raw_findings:
        if item["line"] in ignored:
            suppressed.append(item["rule"])
        else:
            active.append(item)
    return active, suppressed


def _scan_unity_cs(
    lines: list[str],
    ignored: set[int],
    label: str,
    is_editor: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    findings: list[dict[str, Any]] = []
    editor_guard_stack: list[bool] = []
    brace_depth = 0
    hotpath_pending = False
    hotpath_exit_depth: int | None = None
    has_sub = False
    has_ignored_sub = False
    has_unsub = False

    for line_no, code in enumerate(lines, start=1):
        if _update_guard_stack(code.strip(), editor_guard_stack, "UNITY_EDITOR"):
            continue

        if not is_editor and not any(editor_guard_stack) and _USING_UNITY_EDITOR_RE.match(code):
            findings.append(_finding(label, line_no, "runtime-using-unityeditor", "error", "非 Editor 程序集引用了 UnityEditor，请包裹 `#if UNITY_EDITOR` 或移入 Editor 目录。"))
        if _ASYNC_VOID_RE.search(code):
            findings.append(_finding(label, line_no, "bare-async-void", "error", "检测到裸 `async void`，请改用 `UniTaskVoid`/`Task` 并显式处理异常。"))
        if _EVENT_SUB_RE.search(code):
            if line_no in ignored:
                has_ignored_sub = True
            else:
                has_sub = True
        if "-=" in code:
            has_unsub = True

        in_hotpath, hotpath_pending, hotpath_exit_depth, brace_depth = _track_brace_scope(
            code, _UNITY_HOTPATH_RE, hotpath_pending, hotpath_exit_depth, brace_depth
        )
        if in_hotpath:
            if _UNITY_LOOKUP_RE.search(code):
                findings.append(_finding(label, line_no, "update-hotpath-lookup", "error", "每帧回调内禁止高频查找或 Resources.Load，请缓存引用。"))
            if _CS_HOTPATH_GC_RE.search(code):
                findings.append(_finding(label, line_no, "update-hotpath-gc", "error", "每帧回调内存在集合分配或 LINQ 调用，会产生持续 GC 抖动。"))

    extra_suppressed: list[str] = []
    if has_sub and not has_unsub:
        findings.append(_finding(label, 1, "unmatched-event-subscribe", "warning", "文件存在事件订阅 `+=` 但未见对应 `-=`，请确认生命周期配对释放。"))
    elif has_ignored_sub and not has_unsub:
        extra_suppressed.append("unmatched-event-subscribe")
    findings.extend(_scan_empty_catch(lines, label))
    return findings, extra_suppressed


def _scan_generic_cs(lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    brace_depth = 0
    hotpath_pending = False
    hotpath_exit_depth: int | None = None
    for line_no, code in enumerate(lines, start=1):
        if _ASYNC_VOID_RE.search(code):
            findings.append(_finding(label, line_no, "bare-async-void", "error", "检测到裸 `async void`，请改用 `Task` 并显式处理异常。"))
        in_hotpath, hotpath_pending, hotpath_exit_depth, brace_depth = _track_brace_scope(
            code, _UNITY_HOTPATH_RE, hotpath_pending, hotpath_exit_depth, brace_depth
        )
        if in_hotpath and _CS_HOTPATH_GC_RE.search(code):
            findings.append(_finding(label, line_no, "update-hotpath-gc", "error", "每帧回调内存在集合分配或 LINQ 调用，会产生持续 GC 抖动。"))
    findings.extend(_scan_empty_catch(lines, label))
    return findings


def _scan_unreal_cpp(
    lines: list[str],
    raw_lines: list[str],
    comment_stripped_lines: list[str],
    label: str,
    ext: str,
    is_editor: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    editor_guard_stack: list[bool] = []
    brace_depth = 0
    tick_pending = False
    tick_exit_depth: int | None = None
    func_brace_depth = 0
    func_pending = False
    func_exit_depth: int | None = None
    func_is_non_ctor = False
    seen_generated_include = False

    for line_no, code in enumerate(lines, start=1):
        # 保留 #include 原始字面量供头文件检测。
        raw_line = raw_lines[line_no - 1]
        comment_line = comment_stripped_lines[line_no - 1]
        if _update_guard_stack(code.strip(), editor_guard_stack, "WITH_EDITOR"):
            continue

        if ext in (".h", ".hpp"):
            inc_match = _UE_INCLUDE_RE.match(comment_line)
            if inc_match:
                inc_name = inc_match.group(1).strip().lower()
                if seen_generated_include:
                    findings.append(_finding(label, line_no, "ue-generated-include-not-last", "error", "`.generated.h` 必须是头文件中的最后一个 `#include`，否则 UHT 反射生成会失败。"))
                elif inc_name.endswith(".generated.h"):
                    seen_generated_include = True

        if not is_editor and not any(editor_guard_stack) and _UE_EDITOR_INCLUDE_RE.match(raw_line):
            findings.append(_finding(label, line_no, "ue-runtime-editor-include", "error", "非 Editor 模块直接包含了编辑器头文件，请包裹 `#if WITH_EDITOR`。"))

        in_tick, tick_pending, tick_exit_depth, brace_depth = _track_brace_scope(
            code, _UE_TICK_RE, tick_pending, tick_exit_depth, brace_depth
        )
        if in_tick and _UE_LOOKUP_RE.search(code):
            findings.append(_finding(label, line_no, "ue-tick-hotpath-lookup", "error", "Tick/TickComponent 内禁止执行 GetAllActorsOfClass / TActorIterator / LoadObject 等重操作。"))

        if ext in (".cpp", ".cc"):
            if func_exit_depth is None and not func_pending:
                fn_match = _UE_QUALIFIED_FUNC_RE.match(code)
                if fn_match:
                    cls_name, fn_name = fn_match.group(1), fn_match.group(2)
                    paren_pos = code.find("(")
                    prefix = code[:paren_pos]
                    is_decl = ";" in code and ("{" not in code or code.find(";") < code.find("{"))
                    if (
                        cls_name not in _CONTROL_KEYWORDS
                        and fn_name not in _CONTROL_KEYWORDS
                        and cls_name != "ConstructorHelpers"
                        and "=" not in prefix
                        and not re.search(r"\breturn\b", prefix)
                        and not is_decl
                    ):
                        func_pending = True
                        func_is_non_ctor = cls_name != fn_name
            open_count = code.count("{")
            close_count = code.count("}")
            in_func = func_exit_depth is not None or (func_pending and open_count > 0)
            if func_pending and open_count > 0:
                func_exit_depth = func_brace_depth
                func_pending = False
            elif func_pending and ";" in code:
                func_pending = False
                func_is_non_ctor = False
            func_brace_depth = max(0, func_brace_depth + open_count - close_count)
            if func_exit_depth is not None and func_brace_depth <= func_exit_depth:
                func_exit_depth = None
                func_is_non_ctor = False
            if in_func and func_is_non_ctor and not in_tick and _UE_CTOR_HELPER_RE.search(code):
                findings.append(_finding(label, line_no, "ue-constructor-helper-outside-ctor", "error", "`ConstructorHelpers::FObjectFinder`/`FClassFinder` 仅限构造函数内使用，请改用软引用或资产管理器。"))

        if ext in (".h", ".hpp") and _UE_RAW_UPTR_RE.match(code):
            prev_text = "\n".join(raw_lines[max(0, line_no - 4) : line_no - 1])
            if "UPROPERTY" not in prev_text and "TObjectPtr" not in raw_line:
                findings.append(_finding(label, line_no, "ue-raw-uobject-ptr", "warning", "头文件中裸 UObject 指针未见 `UPROPERTY()`，可能导致 GC 悬空或无法追踪引用。"))

    findings.extend(_scan_empty_catch(lines, label))
    return findings


def _scan_unreal_build_cs(normalized: str, label: str, is_editor_module: bool) -> list[dict[str, Any]]:
    if is_editor_module or "editor" in Path(label).name.lower():
        return []
    findings: list[dict[str, Any]] = []
    comment_lines = _strip_comments_keep_strings(normalized).split("\n")
    brace_depth = 0
    guard_exit_depths: list[int] = []
    guard_pending = False
    in_dep_block = False

    for line_no, code in enumerate(comment_lines, start=1):
        stripped = code.strip()
        if not stripped:
            continue
        same_line_guarded = False
        if guard_pending and "{" in code:
            guard_exit_depths.append(brace_depth)
            guard_pending = False
        elif guard_pending:
            same_line_guarded = True
            guard_pending = False

        if _UE_BUILDCS_EDITOR_GUARD_RE.search(code) and not re.search(r"!\s*Target\.bBuildEditor\b", code):
            open_pos = code.find("{")
            close_paren = code.find(")", code.find("if"))
            if open_pos != -1:
                guard_exit_depths.append(brace_depth)
            elif close_paren != -1 and code[close_paren + 1 :].strip():
                same_line_guarded = True
            else:
                guard_pending = True

        if _UE_BUILDCS_DEP_RE.search(code):
            in_dep_block = True

        guarded = bool(guard_exit_depths) or same_line_guarded
        if in_dep_block and not guarded:
            for match in _UE_BUILDCS_EDITOR_MOD_RE.finditer(code):
                mod_name = match.group(1)
                findings.append(_finding(label, line_no, "ue-buildcs-runtime-editor-dep", "error", f"Runtime `.Build.cs` 未受 `if (Target.bBuildEditor)` 保护即依赖编辑器模块 `{mod_name}`。"))

        if ";" in code:
            in_dep_block = False

        brace_depth = max(0, brace_depth + code.count("{") - code.count("}"))
        while guard_exit_depths and brace_depth <= guard_exit_depths[-1]:
            guard_exit_depths.pop()
    return findings


def _scan_godot_gd(lines: list[str], raw_lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    in_process_indent: int | None = None

    for line_no, code in enumerate(lines, start=1):
        if not code.strip():
            continue
        indent = len(raw_lines[line_no - 1]) - len(raw_lines[line_no - 1].lstrip(" \t"))
        if in_process_indent is not None and indent <= in_process_indent:
            in_process_indent = None
        if _GD_PROCESS_RE.match(code):
            in_process_indent = indent
            continue
        if in_process_indent is not None and _GD_LOOKUP_RE.search(code):
            findings.append(_finding(label, line_no, "godot-process-hotpath-lookup", "error", "`_process`/`_physics_process` 内禁止高频 `get_node`/`find_child`/`load()`，请在 `_ready()` 缓存。"))
    return findings


def _scan_cocos_ts(lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    brace_depth = 0
    update_pending = False
    update_exit_depth: int | None = None

    for line_no, code in enumerate(lines, start=1):
        in_update, update_pending, update_exit_depth, brace_depth = _track_brace_scope(
            code, _COCOS_UPDATE_RE, update_pending, update_exit_depth, brace_depth
        )
        if in_update:
            if _COCOS_LOOKUP_RE.search(code):
                findings.append(_finding(label, line_no, "cocos-update-hotpath-lookup", "error", "`update`/`lateUpdate` 内禁止高频查找节点/组件或动态加载资源，请缓存引用。"))
            if _COCOS_ALLOC_RE.search(code):
                findings.append(_finding(label, line_no, "cocos-update-hotpath-alloc", "error", "`update`/`lateUpdate` 内频繁 `new Vec/Color/Mat4/Quat/Node` 会引发 GC 抖动，请复用临时对象。"))
    findings.extend(_scan_empty_catch(lines, label))
    return findings


def _scan_threejs(lines: list[str], ignored: set[int], label: str) -> tuple[list[dict[str, Any]], list[str]]:
    findings: list[dict[str, Any]] = []
    brace_depth = 0
    loop_pending = False
    loop_exit_depth: int | None = None
    in_useframe_depth: int | None = None
    has_disposable_create = False
    has_ignored_disposable = False
    has_dispose_call = ".dispose(" in "\n".join(lines)

    for line_no, code in enumerate(lines, start=1):
        if _THREE_DISPOSABLE_CREATE_RE.search(code):
            if line_no in ignored:
                has_ignored_disposable = True
            else:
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

        if in_loop:
            if _THREE_GPU_ALLOC_RE.search(code):
                findings.append(_finding(label, line_no, "three-hotpath-gpu-alloc", "error", "渲染循环内创建 Geometry/Material/Texture/Mesh 会导致显存泄漏与卡顿，请预先创建并复用。"))
            elif _THREE_MATH_ALLOC_RE.search(code):
                findings.append(_finding(label, line_no, "three-hotpath-alloc", "error", "渲染循环内 `new Vector/Matrix/Quaternion/Raycaster` 会产生持续 GC，请提升到循环外复用。"))
            if _THREE_LOOKUP_RE.search(code):
                findings.append(_finding(label, line_no, "three-hotpath-lookup", "error", "渲染循环内禁止高频 `getObjectByName`/`traverse` 遍历场景图，请缓存对象引用。"))
            if in_useframe and _R3F_SETSTATE_RE.search(code):
                findings.append(_finding(label, line_no, "r3f-useframe-setstate", "error", "R3F `useFrame` 内禁止调用 React `setState`，请直接修改 ref 属性避免每帧重渲染。"))

    extra_suppressed: list[str] = []
    if has_disposable_create and not has_dispose_call:
        findings.append(_finding(label, 1, "three-missing-dispose", "warning", "检测到创建 Three.js Geometry/Material/Texture/RenderTarget 但文件内未见 `.dispose()`，请确认卸载时释放 GPU 资源。"))
    elif has_ignored_disposable and not has_dispose_call:
        extra_suppressed.append("three-missing-dispose")
    findings.extend(_scan_empty_catch(lines, label))
    return findings, extra_suppressed


def _scan_python(lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for idx, code in enumerate(lines):
        if _PY_BARE_EXCEPT_RE.match(code) and idx + 1 < len(lines) and lines[idx + 1].strip() == "pass":
            findings.append(_finding(label, idx + 1, "python-bare-except-pass", "warning", "检测到 `except: pass`，避免静默吞错。"))
    return findings


def _scan_empty_catch(lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    joined = "\n".join(lines)
    for match in _EMPTY_CATCH_RE.finditer(joined):
        line_no = joined.count("\n", 0, match.start()) + 1
        findings.append(_finding(label, line_no, "empty-catch-block", "warning", "检测到空 `catch` 块，避免静默吞错。"))
    return findings


def _scan_structure_and_dead_code(
    normalized: str,
    raw_lines: list[str],
    stripped_lines: list[str],
    ext: str,
    label: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if ext in _BRACE_EXTS:
        findings.extend(_scan_brace_methods(stripped_lines, label))
    elif ext in _INDENT_EXTS:
        findings.extend(_scan_indent_methods(stripped_lines, raw_lines, label))
    findings.extend(_scan_commented_out_code(raw_lines, ext, label))
    findings.extend(_scan_dead_branches(stripped_lines, ext, label))
    findings.extend(_scan_unused_private_methods(normalized, raw_lines, stripped_lines, ext, label))
    return findings


def _scan_brace_methods(lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    state: dict[str, Any] = {
        "depth": 0,
        "base_depth": None,
        "start_line": 0,
        "pending_header": False,
        "paren_balance": 0,
        "control_stack": [],
        "reported_nest": False,
        "pending_control": False,
        "pending_control_line": 0,
    }

    for line_no, code in enumerate(lines, start=1):
        stripped = code.strip()
        if not stripped:
            continue
        if state["base_depth"] is None:
            _step_brace_outside_method(state, line_no, code, stripped)
            continue
        _step_brace_inside_method(state, line_no, code, stripped, findings, label)
    return findings


def _step_brace_outside_method(state: dict[str, Any], line_no: int, code: str, stripped: str) -> None:
    if state["pending_header"]:
        state["paren_balance"] += code.count("(") - code.count(")")
        if "{" in code and state["paren_balance"] <= 0:
            _enter_brace_method(state, line_no, code)
            return
        if ";" in code and state["paren_balance"] <= 0:
            state["pending_header"] = False
            state["paren_balance"] = 0
        state["depth"] = max(0, state["depth"] + code.count("{") - code.count("}"))
        return

    if _match_brace_method_start(stripped):
        state["start_line"] = line_no
        state["paren_balance"] = code.count("(") - code.count(")")
        if "{" in code and state["paren_balance"] <= 0:
            _enter_brace_method(state, line_no, code)
            return
        if ";" not in code:
            state["pending_header"] = True
    state["depth"] = max(0, state["depth"] + code.count("{") - code.count("}"))


def _enter_brace_method(state: dict[str, Any], line_no: int, code: str) -> None:
    state["base_depth"] = state["depth"]
    state["pending_header"] = False
    state["paren_balance"] = 0
    state["control_stack"] = []
    state["reported_nest"] = False
    state["pending_control"] = False
    state["pending_control_line"] = 0
    # 处理方法头与后续 `{}` / `}` 同行的情况。
    tail_brace = code.find("{")
    after_open = code[tail_brace + 1 :]
    state["depth"] += 1
    if after_open.strip():
        _step_brace_inside_method(state, line_no, after_open, after_open.strip(), [], "")


def _step_brace_inside_method(
    state: dict[str, Any],
    line_no: int,
    code: str,
    stripped: str,
    findings: list[dict[str, Any]],
    label: str,
) -> None:
    parts = _BRACE_SPLIT_RE.split(code)
    control_stack: list[bool] = state["control_stack"]
    for part in parts:
        if part == "{":
            is_ctrl = state["pending_control"]
            report_line = state["pending_control_line"] or line_no
            state["pending_control"] = False
            state["pending_control_line"] = 0
            at_method_body = state["depth"] > state["base_depth"]
            state["depth"] += 1
            if not at_method_body:
                continue
            control_stack.append(is_ctrl)
            if sum(control_stack) > MAX_NESTING_DEPTH and not state["reported_nest"]:
                findings.append(_finding(label, report_line, "deep-nesting", "warning", f"方法内控制流嵌套超过 {MAX_NESTING_DEPTH} 层，请改用卫语句或拆出自然阶段。"))
                state["reported_nest"] = True
            continue
        if part == "}":
            state["depth"] = max(0, state["depth"] - 1)
            state["pending_control"] = False
            if state["depth"] > state["base_depth"]:
                del control_stack[-1:]
                continue
            length = line_no - state["start_line"] + 1
            if length > MAX_METHOD_LINES:
                findings.append(_finding(label, state["start_line"], "long-method", "warning", f"方法跨度 {length} 行（超过 {MAX_METHOD_LINES} 行上限），请按自然阶段拆分或删减冗余逻辑。"))
            state["base_depth"] = None
            control_stack.clear()
            return

        seg = part.strip()
        if not seg:
            continue
        if _CONTROL_HEADER_RE.search(seg) and not seg.endswith(";"):
            state["pending_control"] = True
            state["pending_control_line"] = line_no
        else:
            state["pending_control"] = False
            state["pending_control_line"] = 0

    if stripped.endswith(";") and "{" not in code:
        state["pending_control"] = False


def _match_brace_method_start(stripped: str) -> bool:
    if not stripped or stripped.startswith("#") or _TYPE_DECL_RE.search(stripped):
        return False
    if _ARROW_METHOD_START_RE.match(stripped):
        return True
    match = _BRACE_METHOD_START_RE.match(stripped)
    if not match:
        return False
    name = match.group(1).rsplit("::", 1)[-1]
    if name in _CONTROL_KEYWORDS:
        return False
    paren_pos = stripped.find("(")
    prefix = stripped[:paren_pos]
    if "=" in prefix and "operator" not in prefix:
        return False
    if re.search(r"\bnew\b", prefix):
        return False
    if ";" in stripped and ("{" not in stripped or stripped.find(";") < stripped.find("{")):
        return False
    if "{" in stripped and _INLINE_ARROW_CALLBACK_RE.search(stripped[: stripped.find("{")]):
        return False
    return True


def _scan_indent_methods(lines: list[str], raw_lines: list[str], label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []

    def _settle(func: dict[str, Any]) -> None:
        length = func["last_body_line"] - func["start_line"] + 1
        if length > MAX_METHOD_LINES:
            findings.append(_finding(label, func["start_line"], "long-method", "warning", f"函数跨度 {length} 行（超过 {MAX_METHOD_LINES} 行上限），请按自然阶段拆分或删减冗余逻辑。"))

    for line_no, code in enumerate(lines, start=1):
        stripped = code.strip()
        if not stripped:
            continue
        expanded = raw_lines[line_no - 1].expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))

        if stack and stack[-1]["in_header"]:
            top = stack[-1]
            top["paren_balance"] += code.count("(") - code.count(")")
            top["last_body_line"] = line_no
            if top["paren_balance"] <= 0 and ":" in stripped:
                top["in_header"] = False
            continue

        while stack and indent <= stack[-1]["base_indent"]:
            _settle(stack.pop())

        if _INDENT_FUNC_RE.match(code):
            pbal = code.count("(") - code.count(")")
            in_header = pbal > 0 or not re.search(r"\)\s*(?:->[^:]+)?\s*:", stripped)
            stack.append(
                {
                    "start_line": line_no,
                    "base_indent": indent,
                    "in_header": in_header,
                    "paren_balance": pbal,
                    "last_body_line": line_no,
                    "control_indents": [],
                    "reported_nest": False,
                }
            )
            continue

        if not stack:
            continue
        cur = stack[-1]
        cur["last_body_line"] = line_no
        ctrl_indents: list[int] = cur["control_indents"]
        while ctrl_indents and ctrl_indents[-1] >= indent:
            ctrl_indents.pop()
        if len(ctrl_indents) > MAX_NESTING_DEPTH and not cur["reported_nest"]:
            findings.append(_finding(label, line_no, "deep-nesting", "warning", f"函数内控制流嵌套超过 {MAX_NESTING_DEPTH} 层，请改用卫语句或拆出自然阶段。"))
            cur["reported_nest"] = True
        if _INDENT_CONTROL_RE.match(code):
            ctrl_indents.append(indent)

    while stack:
        _settle(stack.pop())
    return findings


def _scan_commented_out_code(raw_lines: list[str], ext: str, label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    is_hash = ext in _INDENT_EXTS
    in_block = False
    is_doc_block = False
    run_start = 0
    run_len = 0

    def _flush() -> None:
        nonlocal run_start, run_len
        if run_len >= MIN_COMMENTED_CODE_LINES:
            findings.append(_finding(label, run_start, "commented-out-code", "warning", f"检测到连续 {run_len} 行疑似注释掉的旧代码，请直接删除（历史交给 VCS）。"))
        run_start = 0
        run_len = 0

    for line_no, raw in enumerate(raw_lines, start=1):
        body, in_block, is_doc_block = _extract_comment_line_body(raw, is_hash, in_block, is_doc_block)
        if body is not None and _looks_like_commented_code(body):
            if run_len == 0:
                run_start = line_no
            run_len += 1
        else:
            _flush()
    _flush()
    return findings


def _extract_comment_line_body(
    raw: str,
    is_hash: bool,
    in_block: bool,
    is_doc_block: bool,
) -> tuple[str | None, bool, bool]:
    stripped = raw.strip()
    if is_hash:
        if not stripped.startswith("#") or stripped.startswith(_HASH_DIRECTIVE_PREFIXES):
            return None, False, False
        return stripped[1:], False, False

    if in_block:
        end_idx = stripped.find("*/")
        if end_idx != -1:
            content = stripped[:end_idx].lstrip("* ")
            return (None if is_doc_block else content), False, False
        return (None if is_doc_block else stripped.lstrip("* ")), True, is_doc_block

    if stripped.startswith("//"):
        if stripped.startswith(("///", "//!")):
            return None, False, False
        return stripped[2:], False, False

    if stripped.startswith("/*"):
        doc = stripped.startswith(("/**", "/*!"))
        end_idx = stripped.find("*/", 2)
        if end_idx != -1:
            return (None if doc else stripped[2:end_idx]), False, False
        return (None if doc else stripped[2:]), True, doc

    return None, False, False


def _looks_like_commented_code(body: str) -> bool:
    s = body.strip()
    if s in ("{", "}", "};", "});"):
        return True
    if len(s) < 3 or any(m in s for m in _IGNORE_MARKERS) or _COMMENT_CODE_PROSE_RE.search(s):
        return False
    if s.endswith((";", "{", "}")):
        return True
    if _COMMENT_CODE_KW_RE.match(s) and any(ch in s for ch in ("(", ")", "=", ";", ":", "{", "}", ".")):
        return True
    return bool(_COMMENT_CODE_ASSIGN_OR_CALL_RE.match(s))


def _scan_dead_branches(lines: list[str], ext: str, label: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if ext in _INDENT_EXTS:
        for line_no, code in enumerate(lines, start=1):
            if _INDENT_DEAD_BRANCH_RE.match(code):
                findings.append(_finding(label, line_no, "dead-branch", "warning", "检测到字面量恒定分支（`if False:`/`if True:`），请清理死分支或冗余条件。"))
        return findings

    for line_no, code in enumerate(lines, start=1):
        if code.lstrip().startswith("#"):
            continue
        if _BRACE_DEAD_BRANCH_RE.search(code):
            findings.append(_finding(label, line_no, "dead-branch", "warning", "检测到字面量恒定分支（`if (false)`/`if (true)`/`if (0)`），请清理死分支或冗余条件。"))
    return findings


def _scan_unused_private_methods(
    normalized: str,
    raw_lines: list[str],
    stripped_lines: list[str],
    ext: str,
    label: str,
) -> list[dict[str, Any]]:
    if ext not in (".cs", ".ts", ".tsx"):
        return []
    if ext == ".cs" and _PARTIAL_TYPE_RE.search("\n".join(stripped_lines)):
        return []

    pattern = _CS_PRIVATE_METHOD_RE if ext == ".cs" else _TS_PRIVATE_METHOD_RE
    attr_prefix = "[" if ext == ".cs" else "@"
    comment_stripped = _strip_comments_keep_strings(normalized)
    findings: list[dict[str, Any]] = []

    for line_no, code in enumerate(stripped_lines, start=1):
        match = pattern.match(code)
        if not match:
            continue
        name = match.group(1)
        paren_pos = code.find("(")
        if len(name) < 2 or ("=" in code[:paren_pos]):
            continue
        if ext == ".cs" and re.search(r"\b(?:delegate|event)\b", code[:paren_pos]):
            continue
        if ext == ".cs" and _TYPE_DECL_RE.search(code[:paren_pos]):
            continue
        if ext != ".cs" and name in ("get", "set", "constructor"):
            continue
        if name in _MAGIC_LIFECYCLE_METHODS or name.startswith(_MAGIC_LIFECYCLE_PREFIXES):
            continue
        if _has_preceding_attribute(raw_lines, line_no, attr_prefix):
            continue
        if len(re.findall(rf"\b{re.escape(name)}\b", comment_stripped)) == 1:
            findings.append(_finding(label, line_no, "unused-private-method", "warning", f"私有方法 `{name}` 在当前文件内未见其他引用，若非反射/序列化回调请删除。"))
    return findings


def _has_preceding_attribute(raw_lines: list[str], line_no: int, attr_prefix: str) -> bool:
    idx = line_no - 2
    while idx >= 0:
        s = raw_lines[idx].strip()
        if not s:
            idx -= 1
            continue
        return s.startswith(attr_prefix)
    return False


def _collect_git_diff_stats(project_root: Path, unique_rels: list[str]) -> dict[str, Any] | None:
    def _run_git(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=project_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    proc = _run_git(["diff", "--numstat", "--relative", "HEAD", "--", *unique_rels])
    if proc is None:
        return None
    if proc.returncode != 0:
        proc = _run_git(["diff", "--numstat", "--relative", "--", *unique_rels])
        if proc is None or proc.returncode != 0:
            return None

    file_stats: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3 or parts[0] == "-" or parts[1] == "-":
            continue
        rel = parts[2].replace("\\", "/")
        try:
            added, deleted = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        file_stats.append({"file": rel, "added": added, "deleted": deleted, "net": added - deleted})
        seen_files.add(rel)

    missing = [p for p in unique_rels if p not in seen_files]
    untracked = _run_git(["ls-files", "--others", "--exclude-standard", "--", *missing]) if missing else None
    if untracked is not None and untracked.returncode == 0:
        for line in untracked.stdout.splitlines():
            rel = line.strip().replace("\\", "/")
            target = project_root / rel
            if not rel or rel in seen_files or not target.is_file():
                continue
            try:
                added = len(target.read_text(encoding="utf-8-sig", errors="replace").splitlines())
            except OSError:
                continue
            file_stats.append({"file": rel, "added": added, "deleted": 0, "net": added})
            seen_files.add(rel)

    return _summarize_diff_stats("git", file_stats)


def _collect_svn_diff_stats(project_root: Path, unique_rels: list[str]) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            ["svn", "diff", "--", *unique_rels],
            cwd=project_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _parse_svn_diff_stats(proc.stdout)


def _parse_svn_diff_stats(diff_text: str) -> dict[str, Any] | None:
    counts: dict[str, list[int]] = {}
    current_file: str | None = None
    in_hunk = False

    for line in diff_text.splitlines():
        if line.startswith("Index: "):
            current_file = line[7:].strip().replace("\\", "/")
            counts.setdefault(current_file, [0, 0])
            in_hunk = False
            continue
        if line.startswith("===="):
            in_hunk = False
            continue
        if line.startswith("@@ "):
            in_hunk = current_file is not None
            continue
        if not in_hunk or current_file is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            counts[current_file][0] += 1
        elif line.startswith("-") and not line.startswith("---"):
            counts[current_file][1] += 1

    file_stats = [
        {"file": path, "added": added, "deleted": deleted, "net": added - deleted}
        for path, (added, deleted) in counts.items()
        if added > 0 or deleted > 0
    ]
    return _summarize_diff_stats("svn", file_stats)


def _summarize_diff_stats(vcs: str, file_stats: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not file_stats:
        return None
    total_added = sum(row["added"] for row in file_stats)
    total_deleted = sum(row["deleted"] for row in file_stats)
    return {
        "vcs": vcs,
        "added": total_added,
        "deleted": total_deleted,
        "net": total_added - total_deleted,
        "files": file_stats,
    }


def _strip_with_regex(normalized_text: str, pattern: re.Pattern[str]) -> list[str]:
    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        newlines = "\n" * raw.count("\n")
        if raw.startswith(("//", "/*", "#")):
            return newlines
        return '""' + newlines

    return pattern.sub(_replace, normalized_text).split("\n")


def _strip_comments_keep_strings(normalized_text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw.startswith(("//", "/*")):
            return "\n" * raw.count("\n")
        return raw

    return _C_COMMENT_OR_STRING_RE.sub(_replace, normalized_text)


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
