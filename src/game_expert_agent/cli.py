"""game-agent 命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Sequence

import yaml

from game_expert_agent import __version__
from game_expert_agent.benchmark import compare_benchmark_reports, list_benchmark_cases, run_benchmark
from game_expert_agent.engines.base import write_engine_manifest_template
from game_expert_agent.engines.registry import detect_engine, list_engines
from game_expert_agent.hooks import (
    classify_block_reason,
    evaluate_tool_action,
    evaluate_pretool_with_context,
)
from game_expert_agent.improve import (
    apply_improvement_proposal,
    author_skill_or_rule,
    auto_evolve_from_traces,
    list_custom_assets,
    propose_improvements,
    rollback_skill_or_rule,
)
from game_expert_agent.improve_watch import add_watch_arguments, watch_command
from game_expert_agent.installer import install_targets, run_doctor, uninstall_targets
from game_expert_agent.mcp_server import run_stdio_server
from game_expert_agent.orchestrator import (
    approve_action,
    build_independent_verifier,
    get_orchestrator_status,
    run_wave,
)
from game_expert_agent.pipeline import (
    DEFAULT_MAX_COMPILE_RETRIES,
    DEFAULT_MAX_QA_REWORKS,
    DEFAULT_MAX_WALL_TIME_SEC,
    available_preset_executors,
    build_preset_step_executor,
    build_shell_step_executor,
    run_autonomous_task,
)
from game_expert_agent.profiler import profile_project, write_profile_yaml
from game_expert_agent.qa_static import scan_touched_files
from game_expert_agent.quality import EVENTS, FEEDBACK_SIGNALS, ISSUE_CODES, quality_report, record_quality_event
from game_expert_agent.release_gates import evaluate_release_gates
from game_expert_agent.session_hook import evaluate_session_start_payload
from game_expert_agent.trace import (
    extract_result_meta,
    record_hook_heartbeat,
    record_usage_event,
    summarize_usage,
)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    started = time.perf_counter()

    if args.command == "mcp-serve":
        run_stdio_server()
        return 0
    if args.command == "improve-watch":
        return watch_command(args)
    if args.command in ("quality-record", "quality-report"):
        try:
            if args.command == "quality-report":
                result = quality_report(args.week, args.project)
            else:
                result = record_quality_event(
                    args.project, args.task, args.event, args.evidence, args.delivery, args.issue,
                    args.direction_round, args.host, args.basis, args.cause, args.next_delivery, args.feedback_signal,
                )
        except (ValueError, OSError) as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 2
        _print_json(result)
        return 0

    handlers = {
        "engines": _cmd_engines,
        "init-engine": _cmd_init_engine,
        "profile": _cmd_profile,
        "diagnose-log": _cmd_diagnose_log,
        "batch-check": _cmd_batch_check,
        "qa-scan": _cmd_qa_scan,
        "check-hook": _cmd_check_hook,
        "session-start": _cmd_session_start,
        "run": _cmd_run,
        "improve": _cmd_improve,
        "bench": _cmd_bench,
        "install": _cmd_install,
        "uninstall": _cmd_uninstall,
        "doctor": _cmd_doctor,
        "stats": _cmd_stats,
        "release-check": _cmd_release_check,
        "wave": _cmd_wave,
        "approve": _cmd_approve,
        "orchestrator-status": _cmd_orchestrator_status,
    }
    handler = handlers.get(args.command)
    if handler is None:
        return 2

    args._telemetry = {}
    code = handler(args)
    is_pretool = args.command == "check-hook" and getattr(args, "pretool_stdin", False)
    telemetry: dict[str, Any] = getattr(args, "_telemetry", {}) or {}
    skip_usage = args.command in ("stats", "session-start") or is_pretool or bool(telemetry.get("skip_usage"))
    if not skip_usage:
        engine_arg = getattr(args, "engine", None)
        resolved_engine = telemetry.get("engine") or (engine_arg if engine_arg and engine_arg != "auto" else None)
        record_usage_event(
            source="cli",
            action=args.command,
            ok=(code == 0),
            project_path=getattr(args, "project_path", None),
            engine=resolved_engine,
            status=telemetry.get("status") or ("ok" if code == 0 else f"exit_{code}"),
            duration_ms=(time.perf_counter() - started) * 1000,
            detail=telemetry.get("detail"),
            meta=telemetry.get("meta") or None,
        )
    return code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="game-agent", description="跨引擎游戏工程化外骨骼 CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    preset_executors = available_preset_executors()
    sub = parser.add_subparsers(dest="command", required=True)

    p_eng = sub.add_parser("engines", help="列出内置与本机插件注册的全部引擎适配器")
    p_eng.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_init = sub.add_parser("init-engine", help="在工程内生成声明式 .game-agent/engine.yaml 模板")
    p_init.add_argument("project_path", help="目标工程根目录")
    p_init.add_argument("--template", choices=("custom", "cpp", "rust", "lua", "web"), default="custom")
    p_init.add_argument("--force", action="store_true", help="允许覆盖已有 engine.yaml")
    p_init.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_profile = sub.add_parser("profile", help="探测引擎并生成 .game-agent/profile.yaml")
    p_profile.add_argument("project_path", help="游戏工程根目录")
    p_profile.add_argument("--engine", default="auto", help="引擎 ID（默认 auto）")
    p_profile.add_argument("--output", help="自定义 profile.yaml 输出路径")
    p_profile.add_argument("--no-write", action="store_true", help="仅输出，不写文件")
    p_profile.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_log = sub.add_parser("diagnose-log", help="诊断引擎或构建日志")
    p_log.add_argument("--project", dest="project_path", help="游戏工程根目录")
    p_log.add_argument("--engine", default="auto", help="引擎 ID（默认 auto）")
    p_log.add_argument("--log", help="指定日志路径")
    p_log.add_argument("--max-errors", type=int, default=50)
    p_log.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_batch = sub.add_parser("batch-check", help="检测锁状态或执行 L0 离线编译/测试")
    p_batch.add_argument("project_path", help="游戏工程根目录")
    p_batch.add_argument("--engine", default="auto", help="引擎 ID（默认 auto）")
    p_batch.add_argument("--mode", default="compile", help="校验模式（compile|test|editmode|playmode）")
    p_batch.add_argument("--lock-only", action="store_true", help="仅检测工程锁与进程")
    p_batch.add_argument("--executable", help="指定引擎可执行文件路径或目录")
    p_batch.add_argument("--filter", dest="test_filter", help="测试过滤表达式")
    p_batch.add_argument("--timeout", type=int, default=600)
    p_batch.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_qa = sub.add_parser("qa-scan", help="按引擎执行确定性静态 QA 审查")
    p_qa.add_argument("project_path", help="游戏工程根目录")
    p_qa.add_argument("files", nargs="+", help="待审查的源码文件路径")
    p_qa.add_argument("--engine", default="auto", help="引擎 ID（默认 auto）")
    p_qa.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_hook = sub.add_parser("check-hook", help="检查写入路径、Shell 命令或 Antigravity PreToolUse stdin")
    p_hook.add_argument("project_path", nargs="?", help="游戏工程根目录（--pretool-stdin 时可省略）")
    p_hook.add_argument("--engine", default="auto", help="引擎 ID（默认 auto）")
    group = p_hook.add_mutually_exclusive_group(required=True)
    group.add_argument("--write-path", help="待写入/修改/删除的目标路径")
    group.add_argument("--command", dest="shell_command", help="待执行的 Shell 命令")
    group.add_argument("--pretool-stdin", action="store_true", help="从 stdin 读取 Antigravity PreToolUse JSON")
    p_hook.add_argument("--action", choices=("write", "edit", "delete", "shell"))
    p_hook.add_argument("--allow", action="append", dest="allowed_paths", help="写集白名单路径（可重复）")
    p_hook.add_argument("--read-only", action="store_true", help="只读模式（空白名单）")
    p_hook.add_argument("--json", action="store_true", help="输出 JSON 格式")

    sub.add_parser("session-start", help="从 stdin 读取 Antigravity SessionStart JSON 并为游戏工程自动注入上下文")
    sub.add_parser("mcp-serve", help="以 Stdio 模式启动跨引擎伴生 L0 MCP 服务")
    add_watch_arguments(sub.add_parser("improve-watch", help="持续分析工程运行记录与新增诊断信号"))

    p_run = sub.add_parser("run", help="运行跨引擎无人值守 5 阶段闭环")
    p_run.add_argument("project_path", help="游戏工程根目录")
    p_run.add_argument("--engine", default="auto", help="引擎 ID（默认 auto）")
    p_run.add_argument("--task", required=True, help="任务描述")
    p_run.add_argument("--allow", action="append", dest="allowed_paths")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--no-isolate", action="store_true")
    p_run.add_argument("--test-mode", default="test", help="测试模式（test|editmode|playmode|none）")
    p_run.add_argument("--max-compile-retries", type=int, default=DEFAULT_MAX_COMPILE_RETRIES)
    p_run.add_argument("--max-qa-reworks", type=int, default=DEFAULT_MAX_QA_REWORKS)
    p_run.add_argument("--timeout", type=int, default=DEFAULT_MAX_WALL_TIME_SEC)
    p_run.add_argument("--budget-limit", type=float)
    p_run.add_argument("--auto-improve", action="store_true")
    p_run.add_argument("--executable", help="指定引擎可执行文件路径或目录")
    p_run.add_argument("--agent-cmd", help="外部步骤执行器命令")
    p_run.add_argument("--executor", choices=preset_executors)
    p_run.add_argument("--stage-model", action="append", dest="stage_models")
    p_run.add_argument("--models-config")
    p_run.add_argument("--no-static-qa", action="store_true")
    p_run.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_imp = sub.add_parser("improve", help="聚类运行轨迹并沉淀 learnings 或自建技能/规则")
    p_imp.add_argument("project_path", help="游戏工程根目录")
    p_imp.add_argument("--min-occurrences", type=int, default=2)
    p_imp.add_argument("--apply", dest="proposal_path")
    p_imp.add_argument("--approve", action="store_true")
    p_imp.add_argument("--auto", action="store_true")
    p_imp.add_argument("--author-kind", choices=("skill", "rule"))
    p_imp.add_argument("--name")
    p_imp.add_argument("--description")
    p_imp.add_argument("--content-file")
    p_imp.add_argument("--scope", choices=("auto", "project", "shared"), default="auto")
    p_imp.add_argument("--engine", default="auto")
    p_imp.add_argument("--shared-dir")
    p_imp.add_argument("--list-assets", action="store_true")
    p_imp.add_argument("--rollback")
    p_imp.add_argument("--no-usage", action="store_true", help="分析时忽略全局 usage.jsonl 遥测")
    p_imp.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_bench = sub.add_parser("bench", help="运行跨引擎评测集并做回归对比")
    p_bench.add_argument("--list", action="store_true")
    p_bench.add_argument("--engine", default="all", help="筛选引擎（all|unity|unreal|godot|cocos|threejs|generic）")
    p_bench.add_argument("--case", action="append", dest="cases")
    p_bench.add_argument("--verify-mode", choices=("static", "native"), default="static")
    p_bench.add_argument("--executor", choices=("reference", "noop", *preset_executors), default="reference")
    p_bench.add_argument("--stage-model", action="append", dest="stage_models")
    p_bench.add_argument("--models-config")
    p_bench.add_argument("--agent-cmd")
    p_bench.add_argument("--unity-version", default="2022.3.62f3", help="Unity 评测工程版本号")
    p_bench.add_argument("--executable", help="指定引擎可执行文件路径或目录")
    p_bench.add_argument("--output")
    p_bench.add_argument("--compare")
    p_bench.add_argument("--shared-dir")
    p_bench.add_argument("--json", action="store_true", help="输出 JSON 格式")

    for name, help_text in (
        ("install", "跨 IDE 无损安装 companion MCP 与规则"),
        ("uninstall", "对称卸载 companion MCP 与受管资产"),
        ("doctor", "检查运行环境、工程锁与宿主安装状态"),
    ):
        p_host = sub.add_parser(name, help=help_text)
        p_host.add_argument("--project", dest="project_path")
        p_host.add_argument("--target", action="append", dest="targets")
        p_host.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_stats = sub.add_parser("stats", help="查看全局 MCP/CLI/Hook 使用统计")
    p_stats.add_argument("--days", type=int, default=7)
    p_stats.add_argument("--all", action="store_true", dest="all_time")
    p_stats.add_argument("--project", dest="project_filter")
    p_stats.add_argument("--engine", dest="engine_filter")
    p_stats.add_argument("--usage-log")
    p_stats.add_argument("--json", action="store_true", help="输出 JSON 格式")

    record = sub.add_parser("quality-record", help="登记真实开发任务的交付与验收事件")
    record.add_argument("project")
    record.add_argument("task", help="跨交付复用的任务编号")
    record.add_argument("event", choices=EVENTS)
    record.add_argument("--evidence", required=True, help="证据编号，禁止传入原始对话")
    record.add_argument("--delivery", type=int, default=0)
    record.add_argument("--host", default="", help="宿主短编号，跨端沿用原任务编号")
    record.add_argument("--basis", choices=("explicit", "inferred"), default="explicit", help="明确反馈或上下文推断")
    record.add_argument("--cause", choices=("misunderstanding", "execution"), default="", help="需求理解或执行偏差")
    record.add_argument("--direction-round", type=int, default=0, help="交付前用户纠偏轮次，从 1 开始")
    record.add_argument("--next-delivery", type=int, default=0, help="同轮已备好可验收版本时一并登记下一交付轮次")
    record.add_argument("--feedback-signal", choices=FEEDBACK_SIGNALS, default="",
                        help="仅 uncertain 需指定用户实际反馈的结果依据，单纯追问不登记")
    record.add_argument("--issue", action="append", help="返工问题类别，可重复。优先使用 " + ", ".join(ISSUE_CODES))
    report = sub.add_parser("quality-report", help="按本机自然周汇总开发质量，默认上一个完整周")
    report.add_argument("--project")
    report.add_argument("--week", help="current 或该周的 YYYY-MM-DD")

    p_rc = sub.add_parser("release-check", help="机检 Gate A/B/C/D 上线门禁与 RC 冻结条件")
    p_rc.add_argument("project_path", help="游戏工程根目录")
    p_rc.add_argument("--run-commands", action="store_true", help="执行 Gate A 中绑定的检查命令")
    p_rc.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_wave = sub.add_parser("wave", help="规划或执行多 Agent 并行波次（默认 dry-run=False 且未授权不合线）")
    p_wave.add_argument("project_path", help="游戏工程根目录")
    p_wave.add_argument("--max-waves", type=int, default=1)
    p_wave.add_argument("--dry-run", action="store_true")
    p_wave.add_argument("--allow-local-merge", action="store_true", help="允许确定性编排器合入本地集成分支")
    p_wave.add_argument("--verify-mode", choices=("none", "static", "full"), default="static", help="独立复验强度")
    p_wave.add_argument("--executor", choices=preset_executors)
    p_wave.add_argument("--stage-model", action="append", dest="stage_models")
    p_wave.add_argument("--models-config")
    p_wave.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_app = sub.add_parser("approve", help="执行显式人工审批（审美拍板/熔断恢复/RC 冻结/试玩完成/Gate D）")
    p_app.add_argument("project_path", help="游戏工程根目录")
    p_app.add_argument("--ticket", dest="ticket_id")
    p_app.add_argument("--art", action="store_true", help="批准指定工单审美源稿")
    p_app.add_argument("--clear-escalation", action="store_true", help="解除指定工单升级熔断")
    p_app.add_argument("--rc-freeze", action="store_true", help="确认进入 rc_freeze 特性冻结阶段")
    p_app.add_argument("--playtest-done", action="store_true", help="确认完成真人试玩并恢复波次")
    p_app.add_argument("--gate-d", action="store_true", help="签署 Gate D 真人终验与发行放行")
    p_app.add_argument("--note", default="")
    p_app.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_ost = sub.add_parser("orchestrator-status", help="查看多 Agent 波次编排器状态与下波预览")
    p_ost.add_argument("project_path", help="游戏工程根目录")
    p_ost.add_argument("--json", action="store_true", help="输出 JSON 格式")

    return parser


def _cmd_engines(args: argparse.Namespace) -> int:
    engines = list_engines()
    if args.json:
        _print_json({"engines": engines})
    else:
        for item in engines:
            print(f"{item['engine_id']:<10} priority={item['priority']:<3} {item['display_name']}")
    return 0


def _cmd_init_engine(args: argparse.Namespace) -> int:
    try:
        target = write_engine_manifest_template(args.project_path, template=args.template, force=args.force)
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json({"ok": True, "path": target.as_posix(), "template": args.template})
    else:
        print(f"created: {target.as_posix()} (template={args.template})")
    return 0


def _attach_telemetry(
    args: argparse.Namespace,
    action: str,
    result: dict[str, Any],
    *,
    engine: str | None = None,
    skip_usage: bool = False,
) -> None:
    store = getattr(args, "_telemetry", None)
    if not isinstance(store, dict):
        return
    if skip_usage:
        store["skip_usage"] = True
        return
    store["engine"] = engine or result.get("engine")
    if result.get("status"):
        store["status"] = str(result["status"])
    raw_detail = result.get("reason") or result.get("message")
    if raw_detail and not result.get("ok", True):
        store["detail"] = str(raw_detail)[:160]
    meta = extract_result_meta(action, result, getattr(args, "project_path", None))
    if meta:
        store["meta"] = meta


def _cmd_profile(args: argparse.Namespace) -> int:
    try:
        profile = profile_project(args.project_path, engine=args.engine)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    _attach_telemetry(args, "profile", profile)
    if not args.no_write:
        written = write_profile_yaml(profile, args.project_path, args.output)
        profile = dict(profile, output_path=written.as_posix())
    if args.json:
        _print_json(profile)
    else:
        s = profile["stats"]
        print(
            f"{profile['project_name']} | {profile['engine']} {profile['engine_version'] or 'unknown'} "
            f"| vcs={profile['vcs']} | {profile['default_verify_channel']} "
            f"| modules={s['module_count']} files={s['total_source_files']} ({s['scan_duration_ms']}ms)"
        )
        if "output_path" in profile:
            print(f"profile: {profile['output_path']}")
    return 0


def _cmd_diagnose_log(args: argparse.Namespace) -> int:
    root = Path(args.project_path).resolve() if args.project_path else Path.cwd()
    args.project_path = str(root)
    adapter, _ = detect_engine(root, explicit_engine=args.engine)
    result = adapter.diagnose_log(root, log_path=args.log, max_errors=args.max_errors)
    _attach_telemetry(args, "diagnose-log", result, engine=adapter.engine_id)
    if args.json:
        _print_json(result)
    else:
        print(
            f"engine={adapter.engine_id} status={result['status']} "
            f"errors={len(result['compile_errors'])} warnings={result['warning_count']} log={result['log_path']}"
        )
        for err in result["compile_errors"]:
            print(f"  {err['file']}({err['line']},{err['column']}): error {err['code']}: {err['message']}")
    if result["status"] == "not_found":
        return 2
    return 0 if result["ok"] else 1


def _cmd_batch_check(args: argparse.Namespace) -> int:
    root = Path(args.project_path).resolve()
    try:
        adapter, _ = detect_engine(root, explicit_engine=args.engine)
        if args.lock_only:
            lock = adapter.inspect_lock(root)
            _attach_telemetry(args, "batch-check", {"ok": lock["status"] == "free", "status": lock["status"], "lock": lock}, engine=adapter.engine_id)
            if args.json:
                _print_json(lock)
            else:
                print(f"engine={adapter.engine_id} status={lock['status']} pids={lock.get('running_pids', [])}")
                print(lock["recommendation"])
            return 0 if lock["status"] == "free" else 1
        result = adapter.batch_check(
            root,
            mode=args.mode,
            executable=args.executable,
            test_filter=args.test_filter,
            timeout_sec=args.timeout,
        )
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    _attach_telemetry(args, "batch-check", result, engine=adapter.engine_id)
    if args.json:
        _print_json(result)
    else:
        print(f"engine={adapter.engine_id} status={result['status']} exit_code={result.get('exit_code')} duration={result.get('duration_sec')}s")
        if result.get("log_path"):
            print(f"log: {result['log_path']}")
    return 0 if result["ok"] else 1


def _cmd_qa_scan(args: argparse.Namespace) -> int:
    root = Path(args.project_path).resolve()
    profile: dict[str, Any] | None = None
    profile_file = root / ".game-agent" / "profile.yaml"
    if profile_file.is_file():
        try:
            loaded = yaml.safe_load(profile_file.read_text(encoding="utf-8-sig", errors="replace"))
            if isinstance(loaded, dict):
                profile = loaded
        except yaml.YAMLError:
            profile = None
    result = scan_touched_files(root, args.files, engine=args.engine, profile=profile)
    _attach_telemetry(args, "qa-scan", result)
    if args.json:
        _print_json(result)
    else:
        extras: list[str] = []
        if result.get("ignored_count"):
            rules_preview = ",".join(result.get("ignored_rules") or ())
            extras.append(f"ignored={result['ignored_count']}" + (f"({rules_preview})" if rules_preview else ""))
        ds = result.get("diff_stats")
        if isinstance(ds, dict):
            extras.append(f"diff=+{ds['added']}/-{ds['deleted']} (net={ds['net']:+d}, {ds['vcs']})")
        suffix = (" " + " ".join(extras)) if extras else ""
        print(f"engine={result['engine']} ok={result['ok']} errors={result['error_count']} warnings={result['warning_count']}{suffix}")
        for item in result["findings"]:
            print(f"  [{item['severity']}] {item['file']}:{item['line']} {item['rule']} - {item['message']}")
    return 0 if result["ok"] else 1


def _cmd_check_hook(args: argparse.Namespace) -> int:
    if args.pretool_stdin:
        raw = _read_stdin_utf8()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        decision, ctx = evaluate_pretool_with_context(payload)
        if decision.get("decision") == "deny":
            reason = str(decision.get("reason") or "")
            meta: dict[str, Any] = {"block_category": classify_block_reason(reason)}
            if ctx.get("tool_name"):
                meta["tool_name"] = ctx["tool_name"]
            if ctx.get("target_ext"):
                meta["target_ext"] = ctx["target_ext"]
            record_usage_event(
                source="hook",
                action="pretool_deny",
                ok=False,
                project_path=ctx.get("project_path") or (payload.get("cwd") if isinstance(payload, dict) else None),
                engine=ctx.get("engine"),
                status="denied",
                detail=reason[:160],
                meta=meta,
            )
        elif ctx.get("project_path") and ctx.get("engine"):
            record_hook_heartbeat(
                project_path=ctx["project_path"],
                engine=ctx["engine"],
                tool_name=ctx.get("tool_name"),
            )
        # PreToolUse 严格按 protojson 解析 stdout，用 ensure_ascii 避免 Windows GBK 管道破坏中文。
        print(json.dumps(decision, ensure_ascii=True))
        return 0

    if not args.project_path:
        print("[error] 非 --pretool-stdin 模式必须提供 project_path", file=sys.stderr)
        return 2

    action = args.action or ("shell" if args.shell_command is not None else "write")
    allowed_paths = [] if args.read_only else args.allowed_paths
    try:
        result = evaluate_tool_action(
            args.project_path,
            action,
            target_path=args.write_path,
            command=args.shell_command,
            allowed_paths=allowed_paths,
            engine=args.engine,
        )
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    store = getattr(args, "_telemetry", None)
    if isinstance(store, dict) and not result["allowed"]:
        store["detail"] = str(result.get("reason") or "")[:160]
        store["meta"] = {"block_category": classify_block_reason(str(result.get("reason") or ""))}
    if args.json:
        _print_json(result)
    else:
        print(f"allowed={result['allowed']} action={result['action']} reason={result['reason']}")
    return 0 if result["allowed"] else 1


def _read_stdin_utf8() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8-sig", errors="replace")
    return sys.stdin.read()


def _cmd_session_start(_args: argparse.Namespace) -> int:
    raw = _read_stdin_utf8()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    try:
        result = evaluate_session_start_payload(payload)
    except Exception:
        result = {}
    # SessionStart 严格按 protojson 解析 stdout，输出纯 ASCII 单行合法 JSON。
    print(json.dumps(result, ensure_ascii=True))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        stage_models = _parse_stage_model_args(args.stage_models)
        if args.agent_cmd:
            executor = build_shell_step_executor(args.agent_cmd, args.project_path)
        elif args.executor:
            executor = build_preset_step_executor(
                args.executor, args.project_path, stage_models=stage_models, models_config=args.models_config
            )
        else:
            executor = None
        test_mode = None if str(args.test_mode).lower() == "none" else args.test_mode
        result = run_autonomous_task(
            args.project_path,
            args.task,
            engine=args.engine,
            allowed_paths=args.allowed_paths,
            max_compile_retries=args.max_compile_retries,
            max_qa_reworks=args.max_qa_reworks,
            max_wall_time_sec=args.timeout,
            budget_limit_usd=args.budget_limit,
            dry_run=args.dry_run,
            isolate_git=not args.no_isolate,
            auto_improve=args.auto_improve,
            engine_executable=args.executable,
            run_tests_mode=test_mode,
            step_executor=executor,
            enable_static_qa=not args.no_static_qa,
        )
    except (ValueError, FileNotFoundError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    # 非 dry_run 运行已由 pipeline._finalize_run 写入带完整指标的 pipeline 事件，避免重复计数。
    _attach_telemetry(args, "run", result, skip_usage=not args.dry_run)
    if args.json:
        _print_json(result)
    else:
        print(f"engine={result['engine']} status={result['status']} run_id={result['run_id']} message={result.get('message', '')}")
    return 0 if result["ok"] else 1


def _cmd_improve(args: argparse.Namespace) -> int:
    include_usage = not getattr(args, "no_usage", False)
    try:
        if args.list_assets:
            result = {"ok": True, "status": "ok", **list_custom_assets(args.project_path, shared_dir=args.shared_dir)}
        elif args.rollback:
            result = rollback_skill_or_rule(args.rollback)
        elif args.author_kind:
            if not args.name or not args.description or not args.content_file:
                raise ValueError("--author-kind 需要同时提供 --name、--description 与 --content-file")
            body = Path(args.content_file).read_text(encoding="utf-8-sig")
            result = author_skill_or_rule(
                args.project_path,
                kind=args.author_kind,
                name=args.name,
                description=args.description,
                content=body,
                scope=args.scope,
                engine=args.engine,
                shared_dir=args.shared_dir,
            )
        elif args.auto:
            result = auto_evolve_from_traces(
                args.project_path,
                min_occurrences=args.min_occurrences,
                scope=args.scope,
                shared_dir=args.shared_dir,
                include_usage=include_usage,
            )
        elif args.proposal_path:
            result = apply_improvement_proposal(args.project_path, args.proposal_path, approved=args.approve)
        else:
            result = propose_improvements(
                args.project_path,
                min_occurrences=args.min_occurrences,
                include_usage=include_usage,
            )
    except (ValueError, OSError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(result)
    else:
        print(f"status={result['status']} ok={result['ok']}")
        analysis = result.get("analysis") if isinstance(result.get("analysis"), dict) else None
        if analysis:
            print(
                f"analyzed: traces={analysis.get('trace_count', 0)} "
                f"usage={analysis.get('usage_events_analyzed', 0)} "
                f"err={len(analysis.get('recurring_errors') or ())} "
                f"qa_rules={len(analysis.get('recurring_qa_rules') or ())} "
                f"hook_denies={len(analysis.get('recurring_hook_denies') or ())} "
                f"bottlenecks={len(analysis.get('stage_bottlenecks') or ())}"
            )
    return 0 if result["ok"] else 1


def _cmd_bench(args: argparse.Namespace) -> int:
    if args.list:
        cases = list_benchmark_cases(engine=args.engine)
        if args.json:
            _print_json({"cases": cases})
        else:
            for item in cases:
                print(f"{item['case_id']:<34} [{item['engine']:<8}] {item['category']} - {item['task']}")
        return 0
    try:
        stage_models = _parse_stage_model_args(args.stage_models)
        report = run_benchmark(
            cases=args.cases,
            engine=args.engine,
            verify_mode=args.verify_mode,
            unity_version=args.unity_version,
            engine_executable=args.executable,
            executor_name=args.executor,
            agent_cmd=args.agent_cmd,
            stage_models=stage_models,
            models_config=args.models_config,
            output_dir=args.output,
            shared_dir=args.shared_dir,
        )
        comparison = None
        if args.compare:
            baseline = json.loads(Path(args.compare).read_text(encoding="utf-8-sig"))
            comparison = compare_benchmark_reports(baseline, report)
            report = dict(report, comparison=comparison)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    _attach_telemetry(args, "bench", report)
    if args.json:
        _print_json(report)
    else:
        s = report["summary"]
        print(
            f"bench={report['bench_id']} executor={report['executor']} mode={report['verify_mode']} "
            f"engine={report['engine_filter']} passed={s['passed_cases']}/{s['total_cases']} ({s['pass_rate'] * 100:.1f}%)"
        )
    return 0 if report["ok"] and (comparison is None or comparison["ok"]) else 1


def _cmd_install(args: argparse.Namespace) -> int:
    try:
        result = install_targets(args.project_path, args.targets)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(result)
    else:
        print(f"installed targets: {', '.join(result['targets'])}")
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    try:
        result = uninstall_targets(args.project_path, args.targets)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(result)
    else:
        print(f"uninstalled targets: {', '.join(result['targets'])}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        result = run_doctor(args.project_path, args.targets)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(result)
    else:
        print(f"ok={result['ok']} targets={', '.join(result['targets'])}")
    return 0 if result["ok"] else 1


def _cmd_stats(args: argparse.Namespace) -> int:
    days = None if args.all_time else args.days
    summary = summarize_usage(
        days=days,
        project_filter=args.project_filter,
        engine_filter=args.engine_filter,
        usage_log_path=args.usage_log,
    )
    if args.json:
        _print_json(summary)
        return 0
    window_label = "全部历史" if days is None else f"最近 {days} 天"
    if summary["total_calls"] == 0:
        print(f"暂无使用记录（{window_label}，log={summary['log_path']}）")
        return 0
    print(
        f"统计范围：{window_label} | 总调用：{summary['total_calls']} "
        f"(成功 {summary['ok_calls']} / 失败 {summary['failed_calls']}) "
        f"| 来源：{summary['by_source']} | 引擎：{summary['by_engine']}"
    )
    if summary.get("by_status"):
        print(f"状态分布：{summary['by_status']}")
    slow_map = {row["action"]: row for row in summary.get("slow_actions") or ()}
    if summary.get("by_action"):
        print("高频动作：")
        for row in summary["by_action"][:8]:
            lat = slow_map.get(row["action"])
            lat_text = f" avg={lat['avg_ms']}ms max={lat['max_ms']}ms" if lat else ""
            print(f"  - {row['action']}: {row['total']} (ok={row['ok']}, failed={row['failed']}){lat_text}")
    if summary.get("top_error_codes"):
        print("高频错误码：")
        for row in summary["top_error_codes"][:8]:
            print(f"  - {row['code']}: {row['count']}")
    if summary.get("top_qa_rules"):
        print("高频 QA 规则：")
        for row in summary["top_qa_rules"][:8]:
            print(f"  - {row['rule']}: {row['count']}")
    if summary.get("top_warning_rules"):
        print("高频 QA 告警：")
        for row in summary["top_warning_rules"][:8]:
            print(f"  - {row['rule']}: {row['count']}")
    if summary.get("top_ignored_rules"):
        print("高频忽略 QA 规则（疑似误报）：")
        for row in summary["top_ignored_rules"][:8]:
            print(f"  - {row['rule']}: {row['count']}")
    if summary.get("hook_active_projects"):
        active = ", ".join(f"{r['project']}({r['engine']})" for r in summary["hook_active_projects"][:8])
        print(f"门禁在线工程：{active}")
    if summary.get("top_hook_denies"):
        print("高频门禁拦截：")
        for row in summary["top_hook_denies"][:8]:
            print(f"  - [{row['category']}] {row['count']}x {row['detail']}")
    if summary.get("generic_fallbacks"):
        print("引擎识别回落 generic：")
        for row in summary["generic_fallbacks"][:8]:
            print(f"  - {row['project']} (sub={row['sub_engine']}, reason={row['reason']}): {row['count']}")
    return 0


def _cmd_release_check(args: argparse.Namespace) -> int:
    result = evaluate_release_gates(args.project_path, run_commands=args.run_commands)
    if args.json:
        _print_json(result)
    else:
        if not result.get("configured"):
            print(result.get("message", "未配置 release-gates.yaml"))
            return 2
        exp = result["experience"]
        print(
            f"phase={result['phase']} wave={exp['latest_wave']} score={exp['total_score']}/100 "
            f"open={exp['open_by_severity']} rc_ready={result['rc_transition_ready']} release_ready={result['release_ready']}"
        )
        for gk, gv in result["gates"].items():
            print(f"  - {gk}: {gv['status']} (auto_pass={gv['auto_pass']})")
    if not result.get("configured"):
        return 2
    return 0


def _cmd_wave(args: argparse.Namespace) -> int:
    step_exec = None
    if args.executor and not args.dry_run:
        stage_models = _parse_stage_model_args(args.stage_models)
        step_exec = build_preset_step_executor(
            args.executor,
            args.project_path,
            stage_models=stage_models,
            models_config=args.models_config,
        )
    ind_verifier = None
    if not args.dry_run and args.verify_mode != "none":
        ind_verifier = build_independent_verifier(
            args.project_path,
            step_executor=step_exec,
            run_manifest_verify=(args.verify_mode == "full"),
        )
    result = run_wave(
        args.project_path,
        max_waves=args.max_waves,
        dry_run=args.dry_run,
        allow_local_merge=args.allow_local_merge,
        step_executor=step_exec,
        independent_verifier=ind_verifier,
    )
    if args.json:
        _print_json(result)
    else:
        print(f"status={result.get('status')} phase={result.get('phase')} paused={result.get('paused_reason')}")
        if result.get("plan"):
            picked = [t["id"] for t in result["plan"]["selected_tickets"]]
            print(f"selected={picked} skipped={len(result['plan']['skipped_tickets'])}")
    return 0 if result.get("ok") else 1


def _cmd_approve(args: argparse.Namespace) -> int:
    try:
        result = approve_action(
            args.project_path,
            ticket_id=args.ticket_id,
            approve_art=args.art,
            clear_escalation=args.clear_escalation,
            approve_rc_freeze=args.rc_freeze,
            resume_playtest=args.playtest_done,
            approve_gate_d=args.gate_d,
            note=args.note,
        )
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(result)
    else:
        print(f"approved: {', '.join(result['actions'])}")
    return 0


def _cmd_orchestrator_status(args: argparse.Namespace) -> int:
    result = get_orchestrator_status(args.project_path)
    if args.json:
        _print_json(result)
    else:
        print(
            f"phase={result['phase']} wave_index={result['wave_index']} "
            f"branch={result['integration_branch']} green_streak={result['consecutive_green_waves']} "
            f"paused={result['paused_reason']} rc_proposed={result['rc_freeze_proposed']}"
        )
    return 0


def _parse_stage_model_args(items: Sequence[str] | None) -> dict[str, str] | None:
    if not items:
        return None
    mapping: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"非法的 --stage-model 格式：{raw}（期望 stage=model）")
        key, value = raw.split("=", 1)
        ck, cv = key.strip().lower(), value.strip()
        if not ck or not cv:
            raise ValueError(f"非法的 --stage-model 格式：{raw}")
        mapping[ck] = cv
    return mapping


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
