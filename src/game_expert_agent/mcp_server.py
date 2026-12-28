"""跨引擎伴生 L0 救援 MCP 服务（mcp 2.x MCPServer）：不替代各引擎 L1 MCP，专注兜底诊断、剖析与门禁。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from game_expert_agent import __version__
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.improve import author_skill_or_rule
from game_expert_agent.improve_watch import McpWatchers, watch_status
from game_expert_agent.orchestrator import get_orchestrator_status, run_wave
from game_expert_agent.pipeline import run_autonomous_task
from game_expert_agent.profiler import profile_project, write_profile_yaml
from game_expert_agent.qa_static import scan_touched_files
from game_expert_agent.release_gates import evaluate_release_gates
from game_expert_agent.trace import extract_result_meta, record_usage_event

SERVER_NAME = "game_expert_agent"


def create_mcp_server(*, watchers: McpWatchers | None = None) -> MCPServer:
    """创建并注册 10 个跨引擎伴生 L0 与多 Agent 编排工具的 MCPServer 实例。"""
    server = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=(
            "Multi-engine companion L0 recovery, profiler, watchdog, QA scan, and preflight server "
            "for Unity, Unreal Engine, Godot, Cocos Creator, Three.js, and custom game engines."
        ),
    )

    ro_hints = ToolAnnotations(read_only_hint=True, idempotent_hint=True)
    write_idempotent_hints = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    exec_hints = ToolAnnotations(read_only_hint=False, destructive_hint=False)

    @server.tool(annotations=write_idempotent_hints)
    def game_profile_project(
        project_path: str,
        engine: str = "auto",
        write_yaml: bool = True,
    ) -> dict[str, Any]:
        """自动探测引擎并扫描工程画像与模块拓扑，可选写入 .game-agent/profile.yaml。"""
        def _exec() -> dict[str, Any]:
            profile = profile_project(project_path, engine=engine)
            if write_yaml:
                written = write_profile_yaml(profile, project_path)
                if watchers is not None and profile["detection"]["auto_hook"]:
                    watchers.observe(project_path)
                return dict(profile, output_path=written.as_posix())
            return profile

        return _tracked("game_profile_project", project_path, _exec)

    @server.tool(annotations=ro_hints)
    def game_diagnose_log(
        project_path: str | None = None,
        log_path: str | None = None,
        engine: str = "auto",
        max_errors: int = 50,
    ) -> dict[str, Any]:
        """定位并诊断引擎/构建日志的最新编译错误、断言失败或原生崩溃堆栈。"""
        def _exec() -> dict[str, Any]:
            root = Path(project_path).resolve() if project_path else Path.cwd()
            adapter, _ = detect_engine(root, explicit_engine=engine)
            result = adapter.diagnose_log(root, log_path=log_path, max_errors=max_errors)
            result.setdefault("engine", adapter.engine_id)
            return result

        return _tracked("game_diagnose_log", project_path or str(Path.cwd()), _exec)

    @server.tool(annotations=exec_hints)
    def game_batch_check(
        project_path: str,
        mode: str = "compile",
        engine: str = "auto",
        executable: str | None = None,
        test_filter: str | None = None,
        timeout_sec: int = 600,
    ) -> dict[str, Any]:
        """按引擎执行 L0 离线编译或测试校验（mode: compile | test | editmode | playmode）。"""
        def _exec() -> dict[str, Any]:
            root = Path(project_path).resolve()
            adapter, _ = detect_engine(root, explicit_engine=engine)
            return adapter.batch_check(
                root,
                mode=mode,
                executable=executable,
                test_filter=test_filter,
                timeout_sec=timeout_sec,
            )

        if watchers is not None:
            watchers.observe(project_path)
        return _tracked("game_batch_check", project_path, _exec)

    @server.tool(annotations=ro_hints)
    def game_watchdog_status(
        project_path: str,
        engine: str = "auto",
        log_path: str | None = None,
    ) -> dict[str, Any]:
        """汇总工程锁状态、运行中引擎进程与最新日志健康摘要。"""
        def _exec() -> dict[str, Any]:
            root = Path(project_path).resolve()
            adapter, _ = detect_engine(root, explicit_engine=engine)
            lock = adapter.inspect_lock(root)
            diagnosis = adapter.diagnose_log(root, log_path=log_path, max_errors=10)
            return {
                "engine": adapter.engine_id,
                "lock": lock,
                "auto_improve": watch_status(root),
                "log_summary": {
                    "status": diagnosis["status"],
                    "compile_error_count": len(diagnosis["compile_errors"]),
                    "has_native_crash": diagnosis["status"] == "native_crash",
                    "log_path": diagnosis["log_path"],
                },
            }

        return _tracked("game_watchdog_status", project_path, _exec)

    @server.tool(annotations=ro_hints)
    def game_qa_scan(
        project_path: str,
        files: list[str],
        engine: str = "auto",
    ) -> dict[str, Any]:
        """按引擎对指定源码文件执行确定性静态 QA 审查（热路径分配/查找、边界越界、GPU 泄漏、超长方法/深嵌套/死代码及 VCS diff 增删统计）。"""
        def _exec() -> dict[str, Any]:
            root = Path(project_path).resolve()
            profile = _load_profile_yaml(root)
            return scan_touched_files(root, files, engine=engine, profile=profile)

        return _tracked("game_qa_scan", project_path, _exec)

    @server.tool(annotations=exec_hints)
    def game_run_autonomous_task(
        project_path: str,
        task: str,
        engine: str = "auto",
        allowed_paths: list[str] | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """启动跨引擎全自动闭环（dry_run=True 仅执行 Stage 0 预检）。"""
        if watchers is not None and not dry_run:
            watchers.observe(project_path)
        return _tracked(
            "game_run_autonomous_task",
            project_path,
            lambda: run_autonomous_task(
                project_path,
                task,
                engine=engine,
                allowed_paths=allowed_paths,
                dry_run=dry_run,
            ),
        )

    @server.tool(annotations=exec_hints)
    def game_author_skill_or_rule(
        project_path: str,
        kind: str,
        name: str,
        description: str,
        content: str,
        scope: str = "auto",
        engine: str = "auto",
        source_run_id: str | None = None,
    ) -> dict[str, Any]:
        """按需新建或更新技能/规则（自动过安全校验、预算上限与 engine/scope 路由）。"""
        return _tracked(
            "game_author_skill_or_rule",
            project_path,
            lambda: author_skill_or_rule(
                project_path,
                kind=kind,
                name=name,
                description=description,
                content=content,
                scope=scope,
                engine=engine,
                source_run_id=source_run_id,
            ),
        )

    @server.tool(annotations=ro_hints)
    def game_release_check(
        project_path: str,
        run_commands: bool = False,
    ) -> dict[str, Any]:
        """机检 Gate A/B/C/D 上线门禁、8 维体验评分与 RC 冻结过渡条件（默认只读不执行命令）。"""
        return _tracked(
            "game_release_check",
            project_path,
            lambda: evaluate_release_gates(project_path, run_commands=run_commands),
        )

    @server.tool(annotations=ro_hints)
    def game_orchestrator_status(
        project_path: str,
    ) -> dict[str, Any]:
        """只读汇总多 Agent 波次编排器状态、人工卡点与下波并发预览。"""
        return _tracked(
            "game_orchestrator_status",
            project_path,
            lambda: get_orchestrator_status(project_path),
        )

    @server.tool(annotations=exec_hints)
    def game_run_wave(
        project_path: str,
        max_waves: int = 1,
        dry_run: bool = True,
        allow_local_merge: bool = False,
    ) -> dict[str, Any]:
        """规划或运行多 Agent 并发波次（默认 dry_run=True 且 allow_local_merge=False）。"""
        if watchers is not None and not dry_run:
            watchers.observe(project_path)
        return _tracked(
            "game_run_wave",
            project_path,
            lambda: run_wave(
                project_path,
                max_waves=max_waves,
                dry_run=dry_run,
                allow_local_merge=allow_local_merge,
            ),
        )

    return server


def _load_profile_yaml(root: Path) -> dict[str, Any] | None:
    profile_file = root / ".game-agent" / "profile.yaml"
    if not profile_file.is_file():
        return None
    try:
        loaded = yaml.safe_load(profile_file.read_text(encoding="utf-8-sig", errors="replace"))
        return loaded if isinstance(loaded, dict) else None
    except yaml.YAMLError:
        return None


def _tracked(action: str, project_path: str | None, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        res = fn()
    except Exception as exc:
        record_usage_event(
            source="mcp",
            action=action,
            ok=False,
            project_path=project_path,
            status="exception",
            duration_ms=(time.perf_counter() - started) * 1000,
            detail=str(exc)[:160],
        )
        raise
    ok = bool(res.get("ok", True)) if isinstance(res, dict) and "ok" in res else True
    status = str(res.get("status") or ("ok" if ok else "failed")) if isinstance(res, dict) else "ok"
    engine_id = str(res.get("engine")) if isinstance(res, dict) and res.get("engine") else None
    detail: str | None = None
    if not ok and isinstance(res, dict):
        raw_detail = res.get("reason") or res.get("message")
        if raw_detail:
            detail = str(raw_detail)[:160]
    meta = extract_result_meta(action, res)
    record_usage_event(
        source="mcp",
        action=action,
        ok=ok,
        project_path=project_path,
        engine=engine_id,
        status=status,
        duration_ms=(time.perf_counter() - started) * 1000,
        detail=detail,
        meta=meta or None,
    )
    return res


def run_stdio_server() -> None:
    watchers = McpWatchers()
    try:
        create_mcp_server(watchers=watchers).run(transport="stdio")
    finally:
        watchers.close()
