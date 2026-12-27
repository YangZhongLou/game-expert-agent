"""跨引擎零弹窗安全门禁：写集白名单硬锁、引擎受保护资产拦截与高危 VCS 命令拦截。

本模块属于不可变安全边界，禁止被任何自动改进流程修改。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.base import GuardrailSpec
from game_expert_agent.engines.registry import detect_engine, get_engine_adapter

_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|\r\n]+")
_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_META_MUTATION_CMDS = frozenset(
    {"rm", "del", "erase", "remove-item", "ri", "mv", "move", "move-item", "ren", "rename-item"}
)
_GLOBAL_SIDECARS = frozenset({".meta", ".import", ".uid"})
_PROTECTED_MAIN_BRANCHES = frozenset({"main", "master"})
_SVN_DELETE_SUBCMDS = frozenset({"delete", "del", "remove", "rm"})
_GIT_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
_GIT_PUSH_VALUE_FLAGS = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})
_GIT_UPDATE_REF_VALUE_FLAGS = frozenset({"-m"})
_SVN_VALUE_FLAGS = frozenset({"--config-dir", "--config-option", "--username", "--password"})
_SVN_DELETE_VALUE_FLAGS = frozenset(
    {
        "-m",
        "--message",
        "-F",
        "--file",
        "--encoding",
        "--with-revprop",
        "--editor-cmd",
        "--targets",
        "--username",
        "--password",
        "--config-dir",
        "--config-option",
    }
)


def check_write_path(
    project_root: str | Path,
    target_path: str | Path,
    allowed_paths: Sequence[str] | None = None,
    *,
    engine: str | None = None,
    guardrail: GuardrailSpec | None = None,
) -> tuple[bool, str]:
    """校验待写/删/改路径是否满足安全边界、引擎资产保护与写集白名单。"""
    root = Path(project_root).resolve()
    raw_target = Path(target_path)
    target = raw_target.resolve() if raw_target.is_absolute() else (root / raw_target).resolve()

    if not target.is_relative_to(root):
        return False, f"禁止写入工程根目录以外的路径：{target.as_posix()}"

    spec = guardrail or _resolve_guardrail(root, engine)
    rel = target.relative_to(root)
    for part in rel.parts:
        # Windows 文件系统大小写不敏感，统一小写比对防止绕过。
        if part.lower() in spec.protected_dirs:
            return False, f"禁止修改受保护目录 `{part}/` 下的文件：{rel.as_posix()}"

    suffix = target.suffix.lower()
    if suffix in spec.sidecar_extensions:
        return False, f"禁止手动修改或删除引擎元数据文件 `{suffix}`：{rel.as_posix()}"

    if suffix in spec.serialized_asset_extensions:
        return False, f"禁止裸改引擎序列化/二进制资产 `{suffix}`，请通过对应编辑器 API 或管线操作：{rel.as_posix()}"

    if allowed_paths is not None:
        if len(allowed_paths) == 0:
            return False, "只读阶段禁止写入任何文件"
        if not _is_within_allowlist(root, target, allowed_paths):
            return False, f"路径不在当前写集白名单 allowed_paths 内：{rel.as_posix()}"

    return True, "ok"


def check_shell_command(command: str, *, guardrail: GuardrailSpec | None = None) -> tuple[bool, str]:
    """拆检链式 Shell 命令，拦截越权提交、删改元数据与破坏性清空核心目录。"""
    if not command or not command.strip():
        return True, "ok"

    sidecars = (guardrail.sidecar_extensions | _GLOBAL_SIDECARS) if guardrail else _GLOBAL_SIDECARS
    wipe_roots = guardrail.protected_wipe_roots if guardrail else frozenset({"assets", "projectsettings", "content", "source"})

    for segment in _SEGMENT_SPLIT_RE.split(command):
        tokens = _tokenize(segment)
        if not tokens:
            continue
        ok, reason = _check_command_segment(tokens, sidecars, wipe_roots)
        if not ok:
            return False, reason

    return True, "ok"


def evaluate_tool_action(
    project_root: str | Path,
    action: str,
    *,
    target_path: str | Path | None = None,
    command: str | None = None,
    allowed_paths: Sequence[str] | None = None,
    engine: str | None = None,
) -> dict[str, Any]:
    """统一评估工具动作，返回供 Hook 或 CLI 消费的结构化结果。"""
    root = Path(project_root).resolve()
    spec = _resolve_guardrail(root, engine)
    normalized = action.strip().lower()
    if normalized in {"write", "edit", "delete"}:
        if target_path is None:
            raise ValueError(f"action={action} 必须提供 target_path")
        allowed, reason = check_write_path(root, target_path, allowed_paths, guardrail=spec)
        return {"allowed": allowed, "action": normalized, "reason": reason}

    if normalized == "shell":
        if command is None:
            raise ValueError("action=shell 必须提供 command")
        allowed, reason = check_shell_command(command, guardrail=spec)
        return {"allowed": allowed, "action": normalized, "reason": reason}

    raise ValueError(f"不支持的 action：{action}（仅支持 write / edit / delete / shell）")


def evaluate_pretool_with_context(payload: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """单次探测同时返回 Antigravity PreToolUse 决策与只读遥测上下文。"""
    allow = {"decision": "allow"}
    empty_ctx: dict[str, Any] = {"project_path": None, "engine": None, "tool_name": None, "target_ext": None}
    if not isinstance(payload, dict):
        return allow, empty_ctx
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return allow, empty_ctx

    tool_name = str(tool_call.get("name") or "").strip().lower() or None
    raw_args = tool_call.get("args")
    if not isinstance(raw_args, dict):
        raw_args = tool_call.get("arguments")
    args = raw_args if isinstance(raw_args, dict) else {}
    raw_path = args.get("Path") or args.get("path") or args.get("file_path") or args.get("TargetFile")
    target_ext = Path(str(raw_path)).suffix.lower() or None if raw_path and str(raw_path).strip() else None

    game_roots = _collect_game_roots(payload)
    if not game_roots:
        return allow, {"project_path": None, "engine": None, "tool_name": tool_name, "target_ext": target_ext}

    primary_root, primary_engine = game_roots[0][0], game_roots[0][2]
    ctx = {
        "project_path": primary_root.as_posix(),
        "engine": primary_engine,
        "tool_name": tool_name,
        "target_ext": target_ext,
    }

    if tool_name == "run_command":
        cmd = args.get("CommandLine") or args.get("command") or args.get("commandLine") or ""
        combined_spec = _combine_specs([spec for _, spec, _ in game_roots])
        allowed, reason = check_shell_command(str(cmd), guardrail=combined_spec)
        return (allow if allowed else {"decision": "deny", "reason": reason}), ctx

    if tool_name in ("write_file", "edit_file"):
        if not raw_path or not str(raw_path).strip():
            return allow, ctx
        target = _resolve_hook_target(str(raw_path), payload.get("cwd"), primary_root)
        # 仅拦截落在游戏工程内的写入，放行 artifact/scratch/shared 等工程外路径。
        for root, spec, eng_id in game_roots:
            if target.is_relative_to(root):
                ctx["project_path"] = root.as_posix()
                ctx["engine"] = eng_id
                allowed, reason = check_write_path(root, target, guardrail=spec)
                return (allow if allowed else {"decision": "deny", "reason": reason}), ctx
        return allow, ctx

    return allow, ctx


def evaluate_pretool_payload(payload: Any) -> dict[str, Any]:
    """评估 Antigravity PreToolUse protojson 载荷；仅在已识别游戏工程会话内生效。"""
    return evaluate_pretool_with_context(payload)[0]


def classify_block_reason(reason: str) -> str:
    """将门禁拦截原因归类为稳定标签，供统计与改进分析使用。"""
    text = reason or ""
    if "根目录以外" in text:
        return "outside_root"
    if "受保护目录" in text:
        return "protected_dir"
    if "元数据文件" in text and "命令行" not in text:
        return "sidecar_asset"
    if "序列化/二进制资产" in text:
        return "serialized_asset"
    if "只读阶段" in text:
        return "read_only"
    if "白名单" in text:
        return "allowlist"
    if "命令行删除、移动或重命名" in text:
        return "meta_shell"
    if "递归删除" in text:
        return "destructive_wipe"
    if "`git " in text or "`svn " in text:
        return "vcs_command"
    return "other"


def inspect_pretool_context(payload: Any) -> dict[str, Any]:
    """仅用于拦截埋点的只读上下文提取；不参与或改变拦截决策。"""
    return evaluate_pretool_with_context(payload)[1]


def _resolve_guardrail(root: Path, engine: str | None) -> GuardrailSpec:
    if engine and engine.strip().lower() not in ("", "auto"):
        return get_engine_adapter(engine).guardrail_spec(root)
    adapter, _ = detect_engine(root)
    return adapter.guardrail_spec(root)


def _collect_game_roots(payload: dict[str, Any]) -> list[tuple[Path, GuardrailSpec, str]]:
    candidates: list[Any] = [payload.get("cwd")]
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        candidates.extend(ws)

    roots: list[tuple[Path, GuardrailSpec, str]] = []
    seen: set[Path] = set()
    for raw in candidates:
        if not raw or not str(raw).strip():
            continue
        try:
            path = Path(str(raw)).resolve()
        except OSError:
            continue
        if path in seen or not path.is_dir():
            continue
        adapter, det = detect_engine(path)
        if not det.auto_hook:
            continue
        seen.add(path)
        roots.append((path, adapter.guardrail_spec(path), adapter.engine_id))
    return roots


def _combine_specs(specs: Sequence[GuardrailSpec]) -> GuardrailSpec:
    protected_dirs: set[str] = set()
    sidecars: set[str] = set()
    serialized: set[str] = set()
    wipe_roots: set[str] = set()
    prefixes: list[str] = []
    for spec in specs:
        protected_dirs.update(spec.protected_dirs)
        sidecars.update(spec.sidecar_extensions)
        serialized.update(spec.serialized_asset_extensions)
        wipe_roots.update(spec.protected_wipe_roots)
        prefixes.extend(spec.private_path_prefixes)
    return GuardrailSpec(
        protected_dirs=frozenset(protected_dirs),
        sidecar_extensions=frozenset(sidecars),
        serialized_asset_extensions=frozenset(serialized),
        protected_wipe_roots=frozenset(wipe_roots),
        private_path_prefixes=tuple(dict.fromkeys(prefixes)),
    )


def _resolve_hook_target(raw_path: str, cwd: Any, fallback_root: Path) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate.resolve()
    base = Path(str(cwd)).resolve() if cwd and str(cwd).strip() else fallback_root
    return (base / candidate).resolve()


def _is_within_allowlist(root: Path, target: Path, allowed_paths: Sequence[str]) -> bool:
    for entry in allowed_paths:
        raw = Path(entry)
        allowed_resolved = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
        if target == allowed_resolved or target.is_relative_to(allowed_resolved):
            return True
    return False


def _tokenize(segment: str) -> list[str]:
    # 不用 shlex.split，避免 Windows 反斜杠与未闭合引号抛异常绕过拦截。
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(segment):
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            tokens.append(raw[1:-1])
        else:
            tokens.append(raw)
    return tokens


def _check_command_segment(
    tokens: list[str],
    sidecars: frozenset[str],
    wipe_roots: frozenset[str],
) -> tuple[bool, str]:
    cmd = Path(tokens[0]).name.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if cmd.endswith(ext):
            cmd = cmd[: -len(ext)]
            break

    if cmd == "git":
        return _check_git(tokens[1:])
    if cmd == "svn":
        return _check_svn(tokens[1:])

    if cmd in _META_MUTATION_CMDS and any(Path(t).suffix.lower() in sidecars for t in tokens[1:]):
        return False, "禁止通过命令行删除、移动或重命名引擎元数据文件（如 `.meta`/`.import`/`.uid`）"

    if _is_destructive_wipe(cmd, tokens[1:], wipe_roots):
        return False, "禁止递归删除引擎核心源码或资源目录"

    return True, "ok"


def _check_git(args: list[str]) -> tuple[bool, str]:
    subcmd, rest = _split_subcommand(args, _GIT_VALUE_FLAGS)
    if subcmd == "branch":
        return _check_git_branch_delete(rest)
    if subcmd == "push":
        return _check_git_push_delete(rest)
    if subcmd == "update-ref":
        flags, positionals = _parse_subcmd_args(rest, _GIT_UPDATE_REF_VALUE_FLAGS)
        if _has_short_flag(flags, "d") and positionals:
            branch = _normalize_git_branch(positionals[0])
            if branch in _PROTECTED_MAIN_BRANCHES:
                return False, f"禁止通过 `git update-ref` 删除主线分支 `{branch}`"
    return True, "ok"


def _check_git_branch_delete(rest: list[str]) -> tuple[bool, str]:
    flags, positionals = _parse_subcmd_args(rest, frozenset())
    if "--delete" not in flags and not _has_short_flag(flags, "dD"):
        return True, "ok"
    is_remote = "--remotes" in flags or "--all" in flags or _has_short_flag(flags, "ra")
    for target in positionals:
        branch = _normalize_git_branch(target, is_remote=is_remote)
        if branch in _PROTECTED_MAIN_BRANCHES:
            return False, f"禁止通过 `git branch` 删除主线分支 `{branch}`"
    return True, "ok"


def _check_git_push_delete(rest: list[str]) -> tuple[bool, str]:
    flags, positionals = _parse_subcmd_args(rest, _GIT_PUSH_VALUE_FLAGS)
    has_delete = "--delete" in flags or any(
        f.startswith("-") and not f.startswith("--") and not f.startswith("-o") and "d" in f[1:]
        for f in flags
    )
    has_repo_flag = any(f == "--repo" or f.startswith("--repo=") for f in flags)
    refspecs = positionals if has_repo_flag or len(positionals) < 2 else positionals[1:]
    for spec in refspecs:
        cleaned = spec.lstrip("+")
        if not has_delete and not cleaned.startswith(":"):
            continue
        branch = _normalize_git_branch(cleaned.lstrip(":"))
        if branch in _PROTECTED_MAIN_BRANCHES:
            return False, f"禁止通过 `git push` 删除远程主线分支 `{branch}`"
    return True, "ok"


def _check_svn(args: list[str]) -> tuple[bool, str]:
    subcmd, rest = _split_subcommand(args, _SVN_VALUE_FLAGS)
    if subcmd in _SVN_DELETE_SUBCMDS:
        _, positionals = _parse_subcmd_args(rest, _SVN_DELETE_VALUE_FLAGS)
        if any(_is_svn_trunk_target(target) for target in positionals):
            return False, "禁止通过 `svn delete` 删除主线 `trunk`"
    return True, "ok"


def _parse_subcmd_args(args: list[str], value_flags: frozenset[str]) -> tuple[list[str], list[str]]:
    flags: list[str] = []
    positionals: list[str] = []
    index = 0
    after_double_dash = False
    while index < len(args):
        token = args[index]
        if after_double_dash:
            positionals.append(token)
            index += 1
            continue
        if token == "--":
            after_double_dash = True
            index += 1
            continue
        if token in value_flags:
            flags.append(token)
            index += 2 if index + 1 < len(args) else 1
            continue
        if token.startswith("-"):
            flags.append(token)
            index += 1
            continue
        positionals.append(token)
        index += 1
    return flags, positionals


def _has_short_flag(flags: list[str], chars: str) -> bool:
    return any(f.startswith("-") and not f.startswith("--") and any(ch in f[1:] for ch in chars) for f in flags)


def _normalize_git_branch(ref: str, *, is_remote: bool = False) -> str:
    cleaned = ref.strip().lower()
    if cleaned.startswith("refs/heads/"):
        return cleaned[len("refs/heads/") :]
    if cleaned.startswith("refs/remotes/"):
        remote_ref = cleaned[len("refs/remotes/") :]
        return remote_ref.split("/", 1)[1] if "/" in remote_ref else remote_ref
    if is_remote and "/" in cleaned:
        return cleaned.split("/", 1)[1]
    return cleaned


def _is_svn_trunk_target(target: str) -> bool:
    normalized = target.strip().replace("\\", "/")
    # 剥离 SVN peg 版本号（如 trunk@HEAD），避免绕过主线名称比对。
    normalized = re.sub(r"@[^/]*$", "", normalized).rstrip("/").lower()
    if not normalized:
        return False
    if normalized.startswith(("branches/", "tags/")) or "/branches/" in normalized or "/tags/" in normalized:
        return False
    return normalized.rsplit("/", 1)[-1] == "trunk"


def _split_subcommand(args: list[str], value_flags: frozenset[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(args):
        token = args[index]
        if token in value_flags and index + 1 < len(args):
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token.lower(), args[index + 1 :]
    return "", []


def _is_destructive_wipe(cmd: str, args: list[str], wipe_roots: frozenset[str]) -> bool:
    if not wipe_roots:
        return False
    lowered = [a.lower() for a in args]
    if cmd == "rm":
        has_recursive = any(
            a == "--recursive" or (a.startswith("-") and not a.startswith("--") and "r" in a[1:])
            for a in lowered
        )
    elif cmd in ("remove-item", "ri"):
        has_recursive = any(a == "-recurse" for a in lowered)
    elif cmd in ("rd", "rmdir"):
        has_recursive = any(a == "/s" for a in lowered)
    else:
        return False
    if not has_recursive:
        return False

    for arg in lowered:
        if arg.startswith(("-", "/")):
            continue
        parts = [p for p in re.split(r"[\\/]+", arg) if p and p != "."]
        if parts and parts[0] in wipe_roots:
            return True
    return False
