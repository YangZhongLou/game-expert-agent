"""跨引擎无人值守 5 阶段薄外环状态机：隔离与画像 -> 只读方案 -> 编码编译自愈 -> 只读 QA 返工 -> 交付留痕。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from game_expert_agent.engines.base import detect_vcs
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.hooks import check_write_path, classify_block_reason
from game_expert_agent.improve import auto_evolve_from_traces
from game_expert_agent.packs import load_knowledge_packs, render_packs_prompt, select_pack_names
from game_expert_agent.profiler import profile_project, write_profile_yaml
from game_expert_agent.qa_static import scan_touched_files
from game_expert_agent.trace import append_run_event, record_run_trace, record_usage_event

DEFAULT_MAX_COMPILE_RETRIES = 4
DEFAULT_MAX_QA_REWORKS = 2
DEFAULT_MAX_WALL_TIME_SEC = 1200
_NON_RETRYABLE_COMPILE_STATUSES = frozenset(
    {
        "blocked_by_running_editor",
        "engine_not_found",
        "unity_not_found",
        "licensing_error",
        "native_crash",
        "no_command_configured",
    }
)


def prepare_isolation(
    project_path: str | Path,
    run_id: str,
    *,
    create_branch: bool = True,
    mode: str = "branch",
    worktree_root: str = ".game-agent/worktrees",
) -> dict[str, Any]:
    """检查 VCS 状态；支持 branch 或轻量 git worktree 隔离，绝不执行 commit/push/reset。"""
    root = Path(project_path).resolve()
    vcs = detect_vcs(root)

    if vcs in ("git", "both"):
        if mode == "worktree" and create_branch:
            from game_expert_agent.worktree_pool import create_worktree

            wt = create_worktree(root, run_id, worktree_root=worktree_root)
            return {"vcs": "git", **wt}

        status_proc = _run_vcs_cmd(["git", "status", "--porcelain"], root)
        if status_proc is None:
            return {"vcs": "git", "isolated": False, "status": "git_unavailable", "branch": None}
        if status_proc.returncode != 0:
            return {
                "vcs": "git",
                "isolated": False,
                "status": "git_error",
                "branch": None,
                "detail": status_proc.stderr.strip(),
            }
        dirty = bool(status_proc.stdout.strip())
        if dirty and create_branch:
            return {
                "vcs": "git",
                "isolated": False,
                "status": "dirty_working_tree",
                "branch": None,
                "detail": "工作区存在未提交改动，拒绝自动切分支以免污染现场。",
            }
        if not create_branch:
            return {"vcs": "git", "isolated": False, "status": "git_checked", "dirty": dirty, "branch": None}

        branch = f"game-agent/{run_id}"
        branch_proc = _run_vcs_cmd(["git", "checkout", "-b", branch], root)
        if branch_proc is None or branch_proc.returncode != 0:
            return {
                "vcs": "git",
                "isolated": False,
                "status": "branch_create_failed",
                "branch": None,
                "detail": branch_proc.stderr.strip() if branch_proc else "git unavailable",
            }
        return {"vcs": "git", "isolated": True, "status": "branch_created", "branch": branch}

    if vcs == "svn":
        svn_proc = _run_vcs_cmd(["svn", "status"], root)
        dirty = bool(svn_proc.stdout.strip()) if svn_proc and svn_proc.returncode == 0 else None
        return {"vcs": "svn", "isolated": False, "status": "svn_baseline_checked", "dirty": dirty, "branch": None}

    return {"vcs": "none", "isolated": False, "status": "no_vcs", "branch": None}


def run_autonomous_task(
    project_path: str | Path,
    task: str,
    *,
    engine: str | None = None,
    allowed_paths: Sequence[str] | None = None,
    max_compile_retries: int = DEFAULT_MAX_COMPILE_RETRIES,
    max_qa_reworks: int = DEFAULT_MAX_QA_REWORKS,
    max_wall_time_sec: int = DEFAULT_MAX_WALL_TIME_SEC,
    budget_limit_usd: float | None = None,
    dry_run: bool = False,
    isolate_git: bool = True,
    isolation_mode: str = "branch",
    worktree_root: str = ".game-agent/worktrees",
    role: str | None = None,
    role_prompt: str | None = None,
    studio: str | None = None,
    read_only_role: bool = False,
    auto_improve: bool = False,
    shared_dir: str | Path | None = None,
    engine_executable: str | Path | None = None,
    run_tests_mode: str | None = "test",
    step_executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    verifier: Callable[[str], dict[str, Any]] | None = None,
    qa_checker: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    enable_static_qa: bool = True,
) -> dict[str, Any]:
    """运行跨引擎全自动 5 阶段闭环（含硬熔断、安全门禁、报告产出与轨迹留痕）。"""
    cleaned_task = task.strip()
    if not cleaned_task:
        raise ValueError("task 不能为空")

    started = time.perf_counter()
    root = Path(project_path).resolve()
    run_id = f"run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    caller_allow = list(allowed_paths) if allowed_paths is not None else None

    # Stage 0：引擎探测、冷启动剖析、知识包匹配与锁探测
    t_stage0 = time.perf_counter()
    adapter, _ = detect_engine(root, explicit_engine=engine)
    engine_id = adapter.engine_id
    guardrail = adapter.guardrail_spec(root)
    profile = profile_project(root, engine=engine_id)
    profile_path = write_profile_yaml(profile, root)
    selected_packs = select_pack_names(profile)
    loaded_packs = load_knowledge_packs(profile, project_path=root, shared_dir=shared_dir)
    knowledge_prompt = render_packs_prompt(loaded_packs)
    lock = adapter.inspect_lock(root)
    stage0_sec = round(time.perf_counter() - t_stage0, 3)

    stage_timings_sec: dict[str, float] = {"stage0_profile": stage0_sec}
    stage_costs_usd: dict[str, float] = {}
    qa_rules_triggered: list[str] = []
    events_file: Path | None = None

    def _emit_event(
        stage: str,
        event: str,
        *,
        ok: bool = True,
        duration_ms: float | None = None,
        cost_usd: float | None = None,
        detail: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        nonlocal events_file
        if dry_run:
            return
        written = append_run_event(
            root,
            run_id=run_id,
            stage=stage,
            event=event,
            ok=ok,
            duration_ms=duration_ms,
            cost_usd=cost_usd,
            detail=detail,
            data=data,
        )
        if written is not None:
            events_file = written

    base_info: dict[str, Any] = {
        "run_id": run_id,
        "engine": engine_id,
        "engine_display_name": adapter.display_name,
        "project_root": root.as_posix(),
        "project_name": profile["project_name"],
        "profile_path": profile_path.as_posix(),
        "verify_channel": profile["default_verify_channel"],
        "lock": lock,
        "selected_packs": selected_packs,
        "loaded_pack_names": [p["name"] for p in loaded_packs],
        "allowed_paths": caller_allow,
        "isolation_mode": isolation_mode,
        "role": role,
        "studio": studio,
    }

    if dry_run:
        return {
            "ok": True,
            "status": "preflight_ready",
            **base_info,
            "message": "Stage 0 预检就绪（dry_run=True），未切分支或执行写入。",
        }

    _emit_event(
        "stage0_profile",
        "profiled",
        ok=True,
        duration_ms=stage0_sec * 1000,
        data={
            "engine": engine_id,
            "verify_channel": profile["default_verify_channel"],
            "lock_status": lock.get("status"),
            "selected_packs": selected_packs,
        },
    )

    error_codes: list[str] = []
    rework_reasons: list[str] = []
    touched_paths: list[str] = []
    compile_retries = 0
    qa_reworks = 0
    spent_usd = 0.0
    isolation: dict[str, Any] | None = None
    last_test_summary: dict[str, Any] | None = None

    def finish(
        ok: bool,
        status: str,
        stage: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        total_ms = (time.perf_counter() - started) * 1000
        _emit_event(
            "stage4_finish",
            status,
            ok=ok,
            duration_ms=total_ms,
            cost_usd=spent_usd if spent_usd else None,
            detail=message,
            data={"final_stage": stage, "compile_retries": compile_retries, "qa_reworks": qa_reworks},
        )
        return _finalize_run(
            root,
            base_info,
            run_id=run_id,
            engine_id=engine_id,
            task=cleaned_task,
            ok=ok,
            status=status,
            stage=stage,
            message=message,
            started=started,
            compile_retries=compile_retries,
            qa_reworks=qa_reworks,
            spent_usd=spent_usd,
            error_codes=error_codes,
            rework_reasons=rework_reasons,
            touched_paths=touched_paths,
            qa_rules=qa_rules_triggered,
            stage_timings_sec=stage_timings_sec,
            stage_costs_usd=stage_costs_usd,
            loaded_packs=base_info["loaded_pack_names"],
            events_path=events_file.as_posix() if events_file else None,
            isolation=isolation,
            vcs=str(profile.get("vcs") or "none"),
            test_summary=last_test_summary,
            auto_improve=auto_improve,
            shared_dir=shared_dir,
            extra=extra,
        )

    exec_root = root
    if isolate_git and profile["vcs"] in ("git", "both"):
        t_iso = time.perf_counter()
        isolation = prepare_isolation(
            root,
            run_id,
            create_branch=True,
            mode=isolation_mode,
            worktree_root=worktree_root,
        )
        iso_sec = round(time.perf_counter() - t_iso, 3)
        stage_timings_sec["stage0_isolate"] = round(stage_timings_sec.get("stage0_isolate", 0.0) + iso_sec, 3)
        _emit_event(
            "stage0_isolate",
            str(isolation.get("status") or "checked"),
            ok=bool(isolation["isolated"]),
            duration_ms=iso_sec * 1000,
            detail=isolation.get("detail"),
            data={"branch": isolation.get("branch"), "worktree_path": isolation.get("worktree_path")},
        )
        if not isolation["isolated"]:
            return finish(False, "isolation_failed", "stage0_isolate", isolation.get("detail", isolation["status"]))
        if isolation.get("worktree_path"):
            exec_root = Path(isolation["worktree_path"]).resolve()
            base_info["worktree_path"] = exec_root.as_posix()

    if step_executor is None:
        return finish(
            False,
            "no_executor_configured",
            "stage0_preflight",
            "未配置 step_executor（可通过 --executor / --agent-cmd 或编程接口传入）。",
        )

    # Stage 1：只读方案与关键歧义断点
    t_plan = time.perf_counter()
    try:
        plan_res = step_executor(
            "plan",
            {
                "run_id": run_id,
                "engine": engine_id,
                "task": cleaned_task,
                "project_root": root.as_posix(),
                "worktree_path": exec_root.as_posix() if exec_root != root else None,
                "profile": profile,
                "knowledge_prompt": knowledge_prompt,
                "role": role,
                "role_prompt": role_prompt,
                "studio": studio,
                "read_only": True,
                "allowed_paths": [],
            },
        )
    except Exception as exc:
        plan_sec = round(time.perf_counter() - t_plan, 3)
        stage_timings_sec["stage1_plan"] = round(stage_timings_sec.get("stage1_plan", 0.0) + plan_sec, 3)
        _emit_event("stage1_plan", "executor_error", ok=False, duration_ms=plan_sec * 1000, detail=str(exc))
        return finish(False, "executor_error", "stage1_plan", f"步骤执行器异常：{exc}")
    plan_sec = round(time.perf_counter() - t_plan, 3)
    plan_cost = float(plan_res.get("cost_usd", 0.0))
    spent_usd += plan_cost
    stage_timings_sec["stage1_plan"] = round(stage_timings_sec.get("stage1_plan", 0.0) + plan_sec, 3)
    if plan_cost:
        stage_costs_usd["stage1_plan"] = round(stage_costs_usd.get("stage1_plan", 0.0) + plan_cost, 6)
    _emit_event(
        "stage1_plan",
        "planned",
        ok=not bool(plan_res.get("needs_clarification")),
        duration_ms=plan_sec * 1000,
        cost_usd=plan_cost or None,
        data={
            "needs_clarification": bool(plan_res.get("needs_clarification")),
            "allowed_count": len(plan_res.get("allowed_paths") or ()) if isinstance(plan_res.get("allowed_paths"), list) else 0,
        },
    )
    if breaker := _check_circuit_breakers(started, max_wall_time_sec, spent_usd, budget_limit_usd):
        return finish(False, breaker, "stage1_plan", f"触发硬熔断：{breaker}")

    if plan_res.get("needs_clarification"):
        return finish(
            False,
            "needs_clarification",
            "stage1_plan",
            "需求存在关键歧义，开工前等待确认。",
            extra={"questions": list(plan_res.get("questions") or [])},
        )

    effective_allow, lock_error = _resolve_effective_allowlist(root, caller_allow, plan_res.get("allowed_paths"))
    if lock_error:
        _emit_event("stage1_plan", "allowlist_violation", ok=False, detail=lock_error, data={"block_category": "allowlist"})
        return finish(False, "guardrail_violation", "stage1_plan", lock_error)

    # Stage 2 + Stage 3：编码编译自愈与只读 QA 返工闭环
    last_compile_errors: list[dict[str, Any]] = []
    last_qa_defects: list[str] = []
    code_attempt = 0
    compile_attempt = 0
    qa_round = 0

    while True:
        while True:
            if breaker := _check_circuit_breakers(started, max_wall_time_sec, spent_usd, budget_limit_usd):
                return finish(False, breaker, "stage2_code", f"触发硬熔断：{breaker}")
            code_attempt += 1
            t_code = time.perf_counter()
            try:
                code_res = step_executor(
                    "code",
                    {
                        "run_id": run_id,
                        "engine": engine_id,
                        "task": cleaned_task,
                        "project_root": root.as_posix(),
                        "worktree_path": exec_root.as_posix() if exec_root != root else None,
                        "profile": profile,
                        "knowledge_prompt": knowledge_prompt,
                        "plan": plan_res,
                        "role": role,
                        "role_prompt": role_prompt,
                        "studio": studio,
                        "read_only": read_only_role,
                        "allowed_paths": [] if read_only_role else effective_allow,
                        "compile_errors": last_compile_errors,
                        "qa_defects": last_qa_defects,
                    },
                )
            except Exception as exc:
                code_sec = round(time.perf_counter() - t_code, 3)
                stage_timings_sec["stage2_code"] = round(stage_timings_sec.get("stage2_code", 0.0) + code_sec, 3)
                _emit_event("stage2_code", "executor_error", ok=False, duration_ms=code_sec * 1000, detail=str(exc), data={"attempt": code_attempt})
                return finish(False, "executor_error", "stage2_code", f"步骤执行器异常：{exc}")
            code_sec = round(time.perf_counter() - t_code, 3)
            code_cost = float(code_res.get("cost_usd", 0.0))
            spent_usd += code_cost
            stage_timings_sec["stage2_code"] = round(stage_timings_sec.get("stage2_code", 0.0) + code_sec, 3)
            if code_cost:
                stage_costs_usd["stage2_code"] = round(stage_costs_usd.get("stage2_code", 0.0) + code_cost, 6)
            step_touched = [str(p) for p in (code_res.get("touched_paths") or [])]
            _emit_event(
                "stage2_code",
                "edited",
                ok=True,
                duration_ms=code_sec * 1000,
                cost_usd=code_cost or None,
                data={"attempt": code_attempt, "touched_count": len(step_touched)},
            )

            for path in step_touched:
                allowed, reason = check_write_path(
                    exec_root,
                    path,
                    allowed_paths=[] if read_only_role else effective_allow,
                    guardrail=guardrail,
                )
                if not allowed:
                    _emit_event(
                        "stage2_guardrail",
                        "blocked",
                        ok=False,
                        detail=reason,
                        data={"path": path, "block_category": classify_block_reason(reason)},
                    )
                    rework_reasons.append(reason)
                    return finish(False, "guardrail_violation", "stage2_code", reason)
                touched_paths.append(path)

            compile_attempt += 1
            t_compile = time.perf_counter()
            compile_res = (
                verifier("compile")
                if verifier
                else adapter.batch_check(root, "compile", executable=engine_executable)
            )
            compile_sec = round(time.perf_counter() - t_compile, 3)
            stage_timings_sec["stage2_compile"] = round(stage_timings_sec.get("stage2_compile", 0.0) + compile_sec, 3)
            compile_ok = bool(compile_res.get("ok"))
            compile_status = str(compile_res.get("status") or ("ok" if compile_ok else "failed"))
            diag = compile_res.get("diagnosis") or {}
            step_compile_errors = list(diag.get("compile_errors") or [])
            step_codes = [str(err.get("code") or "").strip() for err in step_compile_errors if str(err.get("code") or "").strip()]
            _emit_event(
                "stage2_compile",
                compile_status,
                ok=compile_ok,
                duration_ms=compile_sec * 1000,
                data={"attempt": compile_attempt, "error_codes": list(dict.fromkeys(step_codes))[:20]},
            )
            if compile_ok:
                last_compile_errors = []
                break

            if compile_status in _NON_RETRYABLE_COMPILE_STATUSES:
                return finish(
                    False,
                    compile_status,
                    "stage2_compile",
                    f"检测到不可靠代码修复解决的环境故障：{compile_status}，已立即中止。",
                )

            last_compile_errors = step_compile_errors
            error_codes.extend(step_codes)
            compile_retries += 1
            if compile_retries > max_compile_retries:
                return finish(
                    False,
                    "max_compile_retries_exceeded",
                    "stage2_compile",
                    f"编译修复超过上限（{max_compile_retries} 轮），已保留现场。",
                )

        if breaker := _check_circuit_breakers(started, max_wall_time_sec, spent_usd, budget_limit_usd):
            return finish(False, breaker, "stage3_qa", f"触发硬熔断：{breaker}")

        qa_round += 1
        test_ok = True
        round_defects: list[str] = []
        test_res: dict[str, Any] | None = None
        if run_tests_mode:
            t_test = time.perf_counter()
            test_res = (
                verifier(run_tests_mode)
                if verifier
                else adapter.batch_check(root, run_tests_mode, executable=engine_executable)
            )
            test_sec = round(time.perf_counter() - t_test, 3)
            stage_timings_sec["stage3_test"] = round(stage_timings_sec.get("stage3_test", 0.0) + test_sec, 3)
            summary_obj = (test_res.get("test_results") or {}).get("summary")
            if isinstance(summary_obj, dict):
                last_test_summary = summary_obj
            cases = (test_res.get("test_results") or {}).get("cases") or []
            failed_cases = [c for c in cases if c.get("result") == "Failed"]
            test_ok = bool(test_res.get("ok"))
            _emit_event(
                "stage3_test",
                str(test_res.get("status") or ("ok" if test_ok else "failed")),
                ok=test_ok,
                duration_ms=test_sec * 1000,
                data={"round": qa_round, "failed_count": len(failed_cases)},
            )
            if not test_ok:
                if failed_cases:
                    round_defects.extend(f"测试失败：{c.get('fullname') or c.get('name')}" for c in failed_cases)
                else:
                    round_defects.append(f"测试阶段失败：{test_res.get('status', 'failed')}")

        qa_ctx = {
            "run_id": run_id,
            "engine": engine_id,
            "task": cleaned_task,
            "project_root": root.as_posix(),
            "worktree_path": exec_root.as_posix() if exec_root != root else None,
            "touched_paths": list(dict.fromkeys(touched_paths)),
            "test_results": test_res,
            "role": role,
            "studio": studio,
            "read_only": True,
        }
        t_qa = time.perf_counter()
        if qa_checker is not None:
            qa_res = qa_checker(qa_ctx)
        elif enable_static_qa:
            qa_res = scan_touched_files(exec_root, qa_ctx["touched_paths"], engine=engine_id, profile=profile)
        else:
            qa_res = {"ok": True, "defects": []}
        qa_sec = round(time.perf_counter() - t_qa, 3)
        stage_timings_sec["stage3_qa"] = round(stage_timings_sec.get("stage3_qa", 0.0) + qa_sec, 3)

        step_qa_rules = [
            str(f["rule"]).strip()
            for f in (qa_res.get("findings") or ())
            if isinstance(f, dict) and f.get("severity") == "error" and f.get("rule")
        ]
        qa_rules_triggered.extend(step_qa_rules)
        qa_ok = bool(qa_res.get("ok"))
        qa_defects = [str(d) for d in (qa_res.get("defects") or [])]
        _emit_event(
            "stage3_qa",
            "ok" if qa_ok and not qa_defects else "qa_failed",
            ok=qa_ok and not qa_defects,
            duration_ms=qa_sec * 1000,
            data={
                "round": qa_round,
                "qa_rules": list(dict.fromkeys(step_qa_rules))[:20],
                "error_count": qa_res.get("error_count", len(qa_defects)),
                "warning_count": qa_res.get("warning_count", 0),
            },
        )
        if not qa_ok or qa_defects:
            round_defects.extend(qa_defects or ["QA 检查未通过"])

        if test_ok and not round_defects:
            return finish(True, "delivered", "stage4_deliver", "编译、测试与只读 QA 全部通过，已生成交付报告。")

        last_qa_defects = round_defects
        rework_reasons.extend(round_defects)
        qa_reworks += 1
        if qa_reworks > max_qa_reworks:
            return finish(
                False,
                "max_qa_reworks_exceeded",
                "stage3_qa",
                f"QA 返工超过上限（{max_qa_reworks} 轮），已保留现场。",
            )


def build_shell_step_executor(agent_cmd: str, project_path: str | Path) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    cwd = Path(project_path).resolve()

    def execute(stage: str, context: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps({"stage": stage, **context}, ensure_ascii=False)
        proc = subprocess.run(
            agent_cmd,
            input=payload,
            text=True,
            capture_output=True,
            shell=True,
            cwd=cwd,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"执行器退出异常（code={proc.returncode}）：{proc.stderr.strip()}")
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise RuntimeError("执行器 stdout 必须为 JSON 对象")
        return data

    return execute


def default_models_config_path(config_path: str | Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).resolve()
    env_path = os.environ.get("GAME_AGENT_MODELS_CONFIG", "").strip()
    if env_path:
        return Path(env_path).resolve()
    return (Path.home() / ".game-agent" / "models.yaml").resolve()


def load_stage_models(
    preset: str,
    *,
    config_path: str | Path | None = None,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    normalized = preset.strip().lower()
    merged: dict[str, Any] = {}
    cfg_file = default_models_config_path(config_path)
    try:
        raw_text = cfg_file.read_text(encoding="utf-8-sig", errors="replace") if cfg_file.is_file() else ""
        loaded = yaml.safe_load(raw_text) if raw_text.strip() else None
    except (OSError, yaml.YAMLError):
        loaded = None

    if isinstance(loaded, dict):
        for section_key in ("default", normalized):
            section = loaded.get(section_key)
            if isinstance(section, dict):
                merged.update(section)
    if overrides:
        for key, value in overrides.items():
            ck, cv = str(key).strip().lower(), str(value).strip()
            if ck and cv:
                merged[ck] = cv
    return merged


def default_executors_dir(executors_dir: str | Path | None = None) -> Path:
    if executors_dir is not None:
        return Path(executors_dir).resolve()
    env_dir = os.environ.get("GAME_AGENT_EXECUTORS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".game-agent" / "executors").resolve()


def available_preset_executors() -> tuple[str, ...]:
    builtin = ("claude", "codex", "antigravity", "agy")
    extras = tuple(sorted(_load_local_executors().keys()))
    return builtin + tuple(name for name in extras if name not in builtin)


def _load_local_executors(
    executors_dir: str | Path | None = None,
) -> dict[str, Callable[..., Callable[[str, dict[str, Any]], dict[str, Any]]]]:
    found: dict[str, Callable[..., Callable[[str, dict[str, Any]], dict[str, Any]]]] = {}
    try:
        root = default_executors_dir(executors_dir)
        files = sorted(root.glob("*.py")) if root.is_dir() else []
    except OSError:
        return found

    for path in files:
        if path.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"game_agent_ext_{path.stem}", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            continue
        registry = getattr(mod, "LOCAL_EXECUTORS", None)
        if not isinstance(registry, dict):
            continue
        for name, factory in registry.items():
            if isinstance(name, str) and callable(factory):
                found[name.strip().lower()] = factory
    return found


def _build_cli_executor_cmd(
    preset: str,
    exe: str,
    stage: str,
    prompt: str,
    *,
    stage_model: str | None = None,
    read_only: bool = False,
) -> list[str]:
    is_ro = bool(read_only or stage in ("plan", "verify"))
    if preset == "claude":
        cmd = [exe, "-p", "--output-format", "json"]
        if stage_model:
            cmd.extend(["--model", stage_model])
        return cmd
    if preset == "agy":
        # 不传 --disable-slash-commands：实测 agy 1.6.1 下该标志会让 --mode plan 失效。
        cmd = [exe, "-p", prompt, "--mode", "plan" if is_ro else "auto", "--output-format", "json"]
        if not is_ro:
            cmd.append("--sandbox")
        if stage_model:
            cmd.extend(["--model", stage_model])
        return cmd
    cmd = [exe, "exec", "-"]
    if stage_model:
        cmd.extend(["-m", stage_model])
    return cmd


def _build_cli_executor_prompt(stage: str, context: dict[str, Any]) -> str:
    parts = [f"You are executing stage `{stage}` of game-expert-agent (engine={context.get('engine', 'generic')})."]
    if context.get("role"):
        parts.append(f"Role: {context['role']} (studio={context.get('studio') or 'default'})")
    if context.get("role_prompt"):
        parts.append(str(context["role_prompt"]))
    if stage == "verify":
        parts.append(
            "You are strictly read-only. Return ONLY one JSON object with keys: "
            "ok (bool), approved (bool), reason (str), summary (str)."
        )
    else:
        parts.append(
            "Return ONLY one JSON object with keys: "
            "allowed_paths (list[str]), touched_paths (list[str]), "
            "needs_clarification (bool), questions (list[str]), summary (str)."
        )
    parts.append(f"Context:\n{json.dumps(context, ensure_ascii=False)}")
    return "\n\n".join(parts)


def build_preset_step_executor(
    preset: str,
    project_path: str | Path,
    *,
    binary: str | None = None,
    stage_models: Mapping[str, str] | None = None,
    models_config: str | Path | None = None,
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    normalized = preset.strip().lower()
    local_factory = _load_local_executors().get(normalized)
    if local_factory is not None:
        return local_factory(project_path, binary=binary, stage_models=stage_models, models_config=models_config)

    if normalized == "antigravity":
        from game_expert_agent.executors.antigravity_sdk import build_antigravity_step_executor

        return build_antigravity_step_executor(
            project_path,
            stage_models=stage_models,
            models_config=models_config,
        )

    if normalized not in ("claude", "codex", "agy"):
        raise ValueError(f"不支持的预设执行器：{preset}（可选：{' / '.join(available_preset_executors())}）")

    exe = _locate_cli_binary(normalized, binary)
    cwd = Path(project_path).resolve()
    resolved_cfg = load_stage_models(normalized, config_path=models_config, overrides=stage_models)

    def execute(stage: str, context: dict[str, Any]) -> dict[str, Any]:
        raw_model = resolved_cfg.get(stage) or resolved_cfg.get("default")
        stage_model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else None
        is_ro = bool(context.get("read_only")) or stage in ("plan", "verify")
        run_cwd = Path(context.get("worktree_path") or cwd).resolve()
        prompt = _build_cli_executor_prompt(stage, context)
        cmd = _build_cli_executor_cmd(normalized, exe, stage, prompt, stage_model=stage_model, read_only=is_ro)
        stdin_text = None if normalized == "agy" else prompt

        proc = subprocess.run(
            cmd, input=stdin_text, text=True, encoding="utf-8", errors="replace", capture_output=True, cwd=run_cwd, check=False
        )
        if proc.returncode != 0:
            raise RuntimeError(f"{normalized} 退出异常（code={proc.returncode}）：{proc.stderr.strip()}")
        if normalized == "claude":
            envelope = _extract_json_object(proc.stdout)
            if "result" in envelope and isinstance(envelope["result"], str):
                parsed = _extract_json_object(envelope["result"])
                if "cost_usd" not in parsed and envelope.get("total_cost_usd") is not None:
                    parsed["cost_usd"] = float(envelope["total_cost_usd"])
                return parsed
            return envelope
        if normalized == "agy":
            envelope = _extract_json_object(proc.stdout)
            resp_text = envelope.get("response")
            if isinstance(resp_text, str) and resp_text.strip():
                return _extract_json_object(resp_text)
            denied = envelope.get("denied_actions")
            if denied:
                raise RuntimeError(f"agy 无头模式权限被拒（denied_actions={denied}）：{proc.stderr.strip()}")
            if "response" in envelope and isinstance(resp_text, str):
                return _extract_json_object(resp_text)
            return envelope
        return _extract_json_object(proc.stdout)

    return execute


def _locate_cli_binary(name: str, explicit: str | None) -> str:
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise FileNotFoundError(f"指定的执行器不存在：{explicit}")
        return str(path)
    if found := shutil.which(name):
        return found
    if name == "agy":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            agy_bin = Path(local_app_data) / "agy" / "bin" / "agy.exe"
            if agy_bin.is_file():
                return str(agy_bin)
    local_bin = Path.home() / ".local" / "bin" / f"{name}.exe"
    if local_bin.is_file():
        return str(local_bin)
    raise FileNotFoundError(f"未在本机找到 `{name}` 可执行文件，请先安装或传入 binary 路径")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass
    fenced_matches = list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE))
    if fenced_matches:
        loaded = json.loads(fenced_matches[-1].group(1))
        if isinstance(loaded, dict):
            return loaded
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        loaded = json.loads(text[start : end + 1])
        if isinstance(loaded, dict):
            return loaded
    raise RuntimeError(f"无法从执行器输出解析 JSON 对象：{text[:200]}")


def _run_vcs_cmd(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _check_circuit_breakers(
    started: float,
    max_wall_time_sec: int,
    spent_usd: float,
    budget_limit_usd: float | None,
) -> str | None:
    if time.perf_counter() - started > max_wall_time_sec:
        return "timeout_exceeded"
    if budget_limit_usd is not None and spent_usd > budget_limit_usd:
        return "budget_exceeded"
    return None


def _resolve_effective_allowlist(
    root: Path,
    caller_allow: list[str] | None,
    plan_allow: Any,
) -> tuple[list[str] | None, str | None]:
    plan_list = [str(p) for p in plan_allow] if isinstance(plan_allow, list) and plan_allow else None
    if caller_allow is None:
        return plan_list, None
    if plan_list is None:
        return caller_allow, None

    allowed_roots = [(root / p).resolve() if not Path(p).is_absolute() else Path(p).resolve() for p in caller_allow]
    for entry in plan_list:
        candidate = (root / entry).resolve() if not Path(entry).is_absolute() else Path(entry).resolve()
        if not any(candidate == base or candidate.is_relative_to(base) for base in allowed_roots):
            return None, f"方案请求的写集路径超出调用方锁定范围：{entry}"
    return plan_list, None


def _collect_vcs_diff_summary(root: Path, vcs: str, max_lines: int = 40) -> str | None:
    lines: list[str] = []
    if vcs in ("git", "both"):
        for cmd in (["git", "status", "--short"], ["git", "diff", "--stat"]):
            proc = _run_vcs_cmd(cmd, root)
            if proc is not None and proc.returncode == 0 and proc.stdout.strip():
                lines.extend(proc.stdout.strip().splitlines())
    elif vcs == "svn":
        proc = _run_vcs_cmd(["svn", "status"], root)
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            lines.extend(proc.stdout.strip().splitlines())
    else:
        return None

    if not lines:
        return None
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... ({len(lines) - max_lines} more lines)"]
    return "\n".join(lines)


def _finalize_run(
    root: Path,
    base_info: dict[str, Any],
    *,
    run_id: str,
    engine_id: str,
    task: str,
    ok: bool,
    status: str,
    stage: str,
    message: str,
    started: float,
    compile_retries: int,
    qa_reworks: int,
    spent_usd: float,
    error_codes: list[str],
    rework_reasons: list[str],
    touched_paths: list[str],
    qa_rules: list[str],
    stage_timings_sec: dict[str, float],
    stage_costs_usd: dict[str, float],
    loaded_packs: list[str],
    events_path: str | None,
    isolation: dict[str, Any] | None,
    vcs: str,
    test_summary: dict[str, Any] | None,
    auto_improve: bool,
    shared_dir: str | Path | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    duration_sec = round(time.perf_counter() - started, 2)
    dedup_codes = list(dict.fromkeys(error_codes))
    dedup_reasons = list(dict.fromkeys(rework_reasons))
    dedup_touched = list(dict.fromkeys(touched_paths))
    dedup_qa_rules = list(dict.fromkeys(qa_rules))
    vcs_diff_summary = _collect_vcs_diff_summary(root, vcs)

    trace_path = record_run_trace(
        root,
        run_id=run_id,
        engine=engine_id,
        task=task,
        outcome=status,
        stage=stage,
        compile_retries=compile_retries,
        qa_reworks=qa_reworks,
        duration_sec=duration_sec,
        error_codes=dedup_codes,
        rework_reasons=dedup_reasons,
        touched_paths=dedup_touched,
        qa_rules=dedup_qa_rules,
        stage_timings_sec=stage_timings_sec,
        stage_costs_usd=stage_costs_usd,
        loaded_packs=loaded_packs,
        events_path=events_path,
        extra=extra,
    )

    record_usage_event(
        source="pipeline",
        action="run_autonomous_task",
        ok=ok,
        project_path=root,
        engine=engine_id,
        status=status,
        duration_ms=duration_sec * 1000,
        detail=message[:160],
        meta={
            "stage": stage,
            "compile_retries": compile_retries,
            "qa_reworks": qa_reworks,
            "spent_usd": round(spent_usd, 4),
            "error_codes": dedup_codes[:20],
            "qa_rules": dedup_qa_rules[:20],
        },
    )

    reports_dir = root / ".game-agent" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_json = reports_dir / f"{run_id}.json"
    report_md = reports_dir / f"{run_id}.md"

    result: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "stage": stage,
        "message": message,
        **base_info,
        "isolation": isolation,
        "compile_retries": compile_retries,
        "qa_reworks": qa_reworks,
        "spent_usd": round(spent_usd, 4),
        "duration_sec": duration_sec,
        "error_codes": dedup_codes,
        "rework_reasons": dedup_reasons,
        "touched_paths": dedup_touched,
        "qa_rules": dedup_qa_rules,
        "stage_timings_sec": dict(stage_timings_sec),
        "stage_costs_usd": dict(stage_costs_usd),
        "test_summary": test_summary,
        "vcs_diff_summary": vcs_diff_summary,
        "events_path": events_path,
        "trace_path": trace_path.as_posix(),
        "report_json_path": report_json.as_posix(),
        "report_md_path": report_md.as_posix(),
    }
    if extra:
        result.update(extra)
    if auto_improve and status != "preflight_ready":
        result["auto_improve"] = auto_evolve_from_traces(root, shared_dir=shared_dir)

    report_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    md_lines = [
        f"# Game Agent 执行报告（{run_id}）",
        "",
        f"- **引擎**：`{engine_id}`（{base_info['engine_display_name']}）",
        f"- **任务**：{task}",
        f"- **结果**：`{status}`（stage=`{stage}`，耗时 `{duration_sec}s`）",
        f"- **说明**：{message}",
        f"- **编译重试**：{compile_retries} / **QA 返工**：{qa_reworks}",
        f"- **改动文件**：{len(dedup_touched)}",
    ]
    md_lines.extend(f"  - `{p}`" for p in dedup_touched)
    if stage_timings_sec:
        timing_text = ", ".join(f"{k}={v}s" for k, v in stage_timings_sec.items())
        md_lines.append(f"- **阶段耗时**：{timing_text}")
    if stage_costs_usd:
        cost_text = ", ".join(f"{k}=${v}" for k, v in stage_costs_usd.items())
        md_lines.append(f"- **阶段费用**：{cost_text}")
    if dedup_qa_rules:
        md_lines.append(f"- **触发 QA 规则**：{', '.join(dedup_qa_rules)}")
    if events_path:
        md_lines.append(f"- **事件流水日志**：`{events_path}`")
    if test_summary:
        md_lines.append(
            f"- **测试汇总**：total={test_summary.get('total', 0)} / passed={test_summary.get('passed', 0)} / "
            f"failed={test_summary.get('failed', 0)} / skipped={test_summary.get('skipped', 0)}"
        )
    if dedup_reasons:
        md_lines.append("- **返工原因**：")
        md_lines.extend(f"  - {r}" for r in dedup_reasons)
    if vcs_diff_summary:
        md_lines.extend(["", "## VCS 改动摘要", "", "```text", vcs_diff_summary, "```"])
    report_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return result
