"""跨引擎伴生 L0 救援 MCP 服务（mcp 2.x MCPServer）：不替代各引擎 L1 MCP，专注兜底诊断、剖析与门禁。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from game_expert_agent import __version__
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.improve import author_skill_or_rule
from game_expert_agent.improve_watch import McpWatchers, watch_status
from game_expert_agent.orchestrator import get_orchestrator_status, run_wave
from game_expert_agent.pipeline import run_autonomous_task
from game_expert_agent.profiler import profile_project, write_profile_yaml
from game_expert_agent.qa_static import scan_touched_files
from game_expert_agent.quality import QualityInputError, quality_report, record_quality_event
from game_expert_agent.release_gates import evaluate_release_gates
from game_expert_agent.trace import extract_result_meta, record_usage_event

SERVER_NAME = "game_expert_agent"


def create_mcp_server(*, watchers: McpWatchers | None = None) -> MCPServer:
    """注册跨引擎伴生、开发质量和编排工具。"""
    server = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=(
            "Development coordinator, learning observer, L0 recovery, profiler, watchdog, QA and preflight server "
            "for Unity, Unreal Engine, Godot, Cocos Creator, Three.js, and custom game engines. "
            "When key requirements are ambiguous, ask concise questions and end the turn. "
            "No draft code, edits or invented defaults before the user resolves them. When quality tracking is enabled, "
            "the host's lead assistant interprets feedback in context and records structured game_quality_event "
            "entries for actual milestones before replying and checks the receipt. Explanation requests alone are "
            "not feedback. Preserve real feedback expressed in a question. Keep inferred decisions separate. "
            "For chat-only work, never edit files, run commands, or delegate edits until explicitly authorized. "
            "Use the local quality tool for actual development milestones even if the deliverable is in chat."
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
        observe: bool = False,
    ) -> dict[str, Any]:
        """探测项目。普通开发项目用 write_yaml=false；observe=true 可显式请求按用户策略观察。"""
        def _exec() -> dict[str, Any]:
            profile = profile_project(project_path, engine=engine)
            if watchers is not None and (write_yaml or observe):
                watchers.observe(project_path)
            if write_yaml:
                written = write_profile_yaml(profile, project_path)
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
        """只读返回用户统筹角色、适用经验、项目角色、人工卡点与下波预览。"""
        return _tracked(
            "game_orchestrator_status",
            project_path,
            lambda: get_orchestrator_status(project_path),
        )

    @server.tool(annotations=write_idempotent_hints)
    def game_quality_event(
        project_path: str, task_id: str, event: str, evidence_id: str,
        delivery: int = 0, issues: list[str] | None = None, direction_round: int = 0, host: str = "",
        basis: str = "explicit", cause: str = "", next_delivery: int = 0, feedback_signal: str = "",
    ) -> dict[str, Any]:
        """回复前登记真实开发，聊天交付同样适用。task_id 用小写字母开头的短代号，后续复用回执 task_id。event 必填。澄清不立项。
        首次直接交付用 start + delivery=0 + next_delivery=1。交付前纠正已定要求的理解（即使同时叫停）用 redirect + direction_round，单纯叫停或指定补救路径才用 intervene。另定目标用 change。
        单独交付用 delivered + delivery=版本号。退回第 1 版并同轮交付第 2 版用 rework + delivery=1 + next_delivery=2 并传 issues，边界问题传 ["boundary_error"]，类别无据才传 []。
        通过用 accepted。推断验收或退回传 basis=inferred。另有 abandoned、takeover。只传结构化编号，核对 events 和 current_delivery。
        只问原理、理由或用法时不要调用。问句里有明确反馈仍按反馈记录。仅当用户确实报告结果但无法判定时才用 uncertain，须传 feedback_signal=partial_result（结果不完整）或 conflicting_results（结果矛盾）。"""
        if event == "rework" and next_delivery and issues is None:
            raise ToolError('同轮返工交付请补传 issues，边界错误用 ["boundary_error"]，证据不足用 []。用原证据重试。')
        try:
            return record_quality_event(
                project_path, task_id, event, evidence_id, delivery, issues, direction_round,
                host, basis, cause, next_delivery, feedback_signal,
            )
        except QualityInputError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=ro_hints)
    def game_quality_report(week: str | None = None, project_path: str | None = None) -> dict[str, Any]:
        """只读统计明确反馈及含推断的独立对照 including_inferred。默认上个完整周，current 指本周，也可传 YYYY-MM-DD。"""
        return quality_report(week, project_path)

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
    meta = extract_result_meta(action, res, project_path)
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
        watchers.observe()
        create_mcp_server(watchers=watchers).run(transport="stdio")
    finally:
        watchers.close()
