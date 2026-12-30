"""项目级多 Agent 持久化波次状态机：并行 worktree 改写、串行独立复验、分级审美挂起与熔断回滚。"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from game_expert_agent.engines.base import detect_vcs, load_engine_manifest
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.packs import load_knowledge_packs
from game_expert_agent.pipeline import run_autonomous_task
from game_expert_agent.qa_static import scan_touched_files
from game_expert_agent.quality import quality_report
from game_expert_agent.release_gates import (
    detect_gate_regression,
    evaluate_release_gates,
    load_experience_store,
    load_release_gates,
)
from game_expert_agent.roster import (
    check_allowlist_conflict,
    load_roster,
    resolve_studio_for_ticket,
    ticket_requires_art_signoff,
    user_studios,
)
from game_expert_agent.worktree_pool import (
    DEFAULT_INTEGRATION_BRANCH,
    DEFAULT_PROTECTED_BRANCHES,
    DEFAULT_WORKTREE_ROOT,
    commit_worktree_changes,
    merge_branch_to_integration,
    remove_worktree,
    rollback_integration_branch,
)

STATE_REL = Path(".game-agent/orchestrator/state.json")
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
_SKIP_TICKET_STATES = frozenset({"escalated", "awaiting_art_signoff", "verified", "pending_independent_verify"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _state_path(root: Path) -> Path:
    return root / STATE_REL


def _default_state(gates_cfg: Mapping[str, Any], engine_cfg: Mapping[str, Any]) -> dict[str, Any]:
    lane = engine_cfg.get("warm_build_lane") or {}
    phases = gates_cfg.get("phases") or {}
    return {
        "schema_version": 1,
        "phase": str(phases.get("initial") or "feature_finish"),
        "wave_index": 0,
        "integration_branch": str(lane.get("integration_branch") or DEFAULT_INTEGRATION_BRANCH),
        "protected_branches": list(lane.get("protected_branches") or DEFAULT_PROTECTED_BRANCHES),
        "worktree_root": str(lane.get("worktree_root") or DEFAULT_WORKTREE_ROOT),
        "consecutive_green_waves": 0,
        "waves_since_human_playtest": 0,
        "paused_reason": None,
        "rc_freeze_proposed": False,
        "completed_milestones": [],
        "tickets": {},
        "approvals": {
            "art_signoff_tickets": [],
            "gate_d_signed": False,
            "rc_freeze_confirmed": False,
        },
        "history": [],
        "updated_at": _now_iso(),
    }


def load_state(project_path: str | Path) -> dict[str, Any]:
    """读取持久化状态文件，不存在则返回默认初始态。"""
    root = Path(project_path).resolve()
    gates_loaded = load_release_gates(root)
    gates_cfg = gates_loaded["raw"] if gates_loaded["configured"] else {}
    engine_cfg = load_engine_manifest(root)
    path = _state_path(root)
    if not path.is_file():
        return _default_state(gates_cfg, engine_cfg)
    data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    if not isinstance(data, dict):
        return _default_state(gates_cfg, engine_cfg)
    merged = _default_state(gates_cfg, engine_cfg)
    merged.update(data)
    return merged


def save_state(project_path: str | Path, state: Mapping[str, Any]) -> Path:
    """原子写入 `.game-agent/orchestrator/state.json`。"""
    root = Path(project_path).resolve()
    target = _state_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload["updated_at"] = _now_iso()
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix="state-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.replace(tmp_name, target)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return target


def _emit_webhook(
    gates_cfg: Mapping[str, Any],
    event: str,
    payload: Mapping[str, Any],
    webhook_sender: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    policy = gates_cfg.get("orchestrator_policy") or {}
    wh = policy.get("webhook") or {}
    allowed_events = set(wh.get("events") or ())
    if allowed_events and event not in allowed_events:
        return {"sent": False, "reason": "event_filtered"}

    body = {"event": event, "timestamp": _now_iso(), **dict(payload)}
    if webhook_sender is not None:
        webhook_sender(event, body)
        return {"sent": True, "mode": "callback"}

    if not wh.get("enabled"):
        return {"sent": False, "reason": "webhook_disabled"}
    url_env = str(wh.get("url_env") or "GAME_AGENT_WEBHOOK_URL")
    url = os.environ.get(url_env, "").strip()
    if not url:
        return {"sent": False, "reason": f"env_missing:{url_env}"}

    headers = {"Content-Type": "application/json"}
    token_env = str(wh.get("token_env") or "").strip()
    if token_env:
        token = os.environ.get(token_env, "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return {"sent": True, "mode": "http", "status_code": resp.status}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"sent": False, "reason": str(exc)[:160]}


def _coordination(root: Path) -> dict[str, Any]:
    """宿主可独立使用统筹与经验信息，不把缺少发布门禁当成执行许可。"""
    policy = user_studios()
    if policy.get("invalid"):
        return {"status": "invalid_user_studios"}
    name = str(policy.get("coordinator") or "").strip()
    if not name:
        return {}
    roster = load_roster(root)
    adapter, _ = detect_engine(root)
    packs = load_knowledge_packs({"engine": adapter.engine_id}, project_path=root)
    return {
        "coordinator": name,
        "roster_source": roster.get("source"),
        "roles": {key: {"read_only": role["read_only"], "description": role["description"]}
                  for key, role in roster["roles"].items()},
        "missing_roles": roster["missing_roles"],
        "observe_development_projects": policy.get("observe_development_projects") is True,
        "quality": quality_report("current", str(root)),
        "lessons": [entry for entry in packs if entry["name"].startswith(
            ("project-learnings", "project-rule:", "shared-rule:"))],
    }


def get_orchestrator_status(project_path: str | Path) -> dict[str, Any]:
    """只读汇总编排器当前状态、门禁快照与下波建议。"""
    root = Path(project_path).resolve()
    state = load_state(root)
    gates_eval = evaluate_release_gates(root, phase=state["phase"], run_commands=False, state=state)
    plan = plan_wave(root, phase=state["phase"], state=state)
    return {
        "ok": True,
        "coordination": _coordination(root),
        "phase": state["phase"],
        "wave_index": state["wave_index"],
        "integration_branch": state["integration_branch"],
        "consecutive_green_waves": state["consecutive_green_waves"],
        "waves_since_human_playtest": state["waves_since_human_playtest"],
        "paused_reason": state["paused_reason"],
        "rc_freeze_proposed": state["rc_freeze_proposed"],
        "approvals": state["approvals"],
        "tickets_state": state["tickets"],
        "gates": gates_eval,
        "next_wave_preview": plan,
    }


def plan_wave(
    project_path: str | Path,
    *,
    max_concurrent: int | None = None,
    phase: str | None = None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按门禁优先级与写集互斥规则规划本波可并行工单队列（零写入）。"""
    root = Path(project_path).resolve()
    gates_loaded = load_release_gates(root)
    if not gates_loaded["configured"]:
        return {
            "ok": False,
            "status": "release_gates_missing",
            "selected_tickets": [],
            "skipped_tickets": [],
        }

    gates_cfg = gates_loaded["raw"]
    policy = gates_cfg.get("orchestrator_policy") or {}
    limit = int(max_concurrent if max_concurrent is not None else policy.get("max_concurrent_worktrees", 3))
    cur_state = dict(state) if state is not None else load_state(root)
    active_phase = (phase or cur_state.get("phase") or "feature_finish").strip()
    wave_id = f"W{int(cur_state.get('wave_index', 0)) + 1}"

    roster = load_roster(root)
    store = load_experience_store(root, gates_cfg)
    shared_locks = roster.get("shared_locks") or []
    ticket_states = cur_state.get("tickets") or {}
    approved_art = set((cur_state.get("approvals") or {}).get("art_signoff_tickets") or ())

    candidates = sorted(
        store["open_tickets"],
        key=lambda t: (
            SEVERITY_RANK.get(str(t.get("severity") or "P2").upper(), 99),
            -int(t.get("ice_score") or 0),
            str(t.get("id") or ""),
        ),
    )

    selected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for ticket in candidates:
        tid = str(ticket.get("id") or "").strip()
        sev = str(ticket.get("severity") or "P2").upper()
        t_state = dict(ticket_states.get(tid) or {})
        cur_status = str(t_state.get("status") or "")

        if cur_status in _SKIP_TICKET_STATES:
            skipped.append({"id": tid, "reason": f"state:{cur_status}"})
            continue
        if active_phase == "rc_freeze" and sev not in ("P0", "P1") and not ticket.get("gate_blocker"):
            skipped.append({"id": tid, "reason": "rc_freeze_non_blocker"})
            continue

        studio_id, resolved = resolve_studio_for_ticket(roster, ticket)
        allowlist = resolved["write_allowlist"]

        if len(selected) >= limit:
            skipped.append({"id": tid, "reason": f"max_concurrent_reached:{limit}"})
            continue

        conflict_reasons: list[str] = []
        for picked in selected:
            has_conflict, reasons = check_allowlist_conflict(allowlist, picked["write_allowlist"], shared_locks)
            if has_conflict:
                conflict_reasons.extend(f"[{picked['id']}] {r}" for r in reasons)
        if conflict_reasons:
            skipped.append({"id": tid, "reason": "; ".join(conflict_reasons)})
            continue

        needs_art = ticket_requires_art_signoff(roster, studio_id, ticket) and tid not in approved_art
        roles = roster["roles"]
        role_info = roles.get(resolved["worker_role"]) or {}
        qa_name = resolved["qa_role"]
        if roster.get("source") == "user" and (
            not resolved["declared_worker"] or not allowlist or not role_info.get("prompt_body") or role_info["read_only"]
            or qa_name == resolved["worker_role"] or not roles.get(qa_name, {}).get("prompt_body")
            or not roles.get(resolved["director_role"], {}).get("prompt_body")
        ):
            skipped.append({"id": tid, "reason": "missing_write_scope_or_role"})
            continue
        selected.append(
            {
                "id": tid,
                "title": str(ticket.get("title") or ""),
                "severity": sev,
                "ice_score": int(ticket.get("ice_score") or 0),
                "owner_studio": studio_id,
                "worker_role": resolved["worker_role"],
                "director_role": resolved["director_role"],
                "qa_role": resolved["qa_role"],
                "qa_prompt": roles.get(qa_name, {}).get("prompt_body"),
                "role_read_only": bool(role_info.get("read_only", False)),
                "role_prompt": str(role_info.get("prompt_body") or "") or None,
                "write_allowlist": allowlist,
                "verify_tier": resolved["verify_tier"],
                "requires_art_signoff": needs_art,
                "raw_ticket": dict(ticket),
            }
        )

    return {
        "ok": not any(t["reason"] == "missing_write_scope_or_role" for t in skipped),
        "wave_id": wave_id,
        "phase": active_phase,
        "max_concurrent": limit,
        "selected_tickets": selected,
        "skipped_tickets": skipped,
    }


def build_independent_verifier(
    project_path: str | Path,
    *,
    step_executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    run_manifest_verify: bool = False,
    command_runner: Callable[..., dict[str, Any]] | None = None,
) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    """构造三权分立独立复验器：确定性静态 QA -> 可选离线契约命令 -> 强制只读评审。"""
    root = Path(project_path).resolve()
    manifest = load_engine_manifest(root)
    commands = manifest.get("commands") if isinstance(manifest.get("commands"), dict) else {}
    verify_cmd = str(commands.get("offline") or manifest.get("test_command") or "").strip()

    def verify(item: dict[str, Any], run_result: dict[str, Any]) -> dict[str, Any]:
        wt_raw = run_result.get("worktree_path") or (run_result.get("isolation") or {}).get("worktree_path")
        exec_root = Path(wt_raw).resolve() if wt_raw else root
        touched = [str(p) for p in (run_result.get("touched_paths") or ()) if str(p).strip()]
        qa_role = str(item.get("qa_role") or "feedback-loop-verifier").strip()

        qa_res = scan_touched_files(exec_root, touched)
        err_count = int(qa_res.get("error_count", 0))
        if not qa_res.get("ok") or err_count > 0:
            defects = list(qa_res.get("defects") or ())
            return {
                "ok": False,
                "verifier_role": qa_role,
                "qa_error_count": err_count,
                "reason": "; ".join(str(d) for d in defects[:5]) or f"静态 QA 存在 {err_count} 个错误",
            }

        if run_manifest_verify and verify_cmd:
            if command_runner is not None:
                cmd_res = command_runner(verify_cmd, exec_root)
                exit_code = int(cmd_res.get("exit_code", 1))
            else:
                proc = subprocess.run(
                    verify_cmd,
                    cwd=exec_root,
                    shell=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=900,
                    check=False,
                )
                exit_code = proc.returncode
            if exit_code != 0:
                return {
                    "ok": False,
                    "verifier_role": qa_role,
                    "qa_error_count": 0,
                    "reason": f"离线契约验证命令退出码 {exit_code}: {verify_cmd}",
                }

        if step_executor is not None:
            verify_ctx = {
                "run_id": run_result.get("run_id"),
                "engine": run_result.get("engine"),
                "task": item.get("title", ""),
                "project_root": root.as_posix(),
                "worktree_path": exec_root.as_posix() if exec_root != root else None,
                "touched_paths": touched,
                "role": qa_role,
                "role_prompt": item.get("qa_prompt"),
                "studio": item.get("owner_studio"),
                "read_only": True,
                "allowed_paths": [],
            }
            review = step_executor("verify", verify_ctx)
            approved = review.get("approved") is True and review.get("ok", True) is True
            if not approved:
                return {
                    "ok": False,
                    "verifier_role": qa_role,
                    "qa_error_count": 0,
                    "reason": str(review.get("reason") or review.get("summary") or "只读独立评审未放行"),
                }

        return {
            "ok": True,
            "verifier_role": qa_role,
            "qa_error_count": 0,
            "verify_cmd": verify_cmd if run_manifest_verify and verify_cmd else None,
        }

    return verify


def approve_action(
    project_path: str | Path,
    *,
    ticket_id: str | None = None,
    approve_art: bool = False,
    clear_escalation: bool = False,
    approve_rc_freeze: bool = False,
    resume_playtest: bool = False,
    approve_gate_d: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """记录显式人工审批动作，解除审美挂起、升级熔断、试玩暂停或切换 RC 冻结。"""
    root = Path(project_path).resolve()
    state = load_state(root)
    approvals = state.setdefault("approvals", {})
    tickets = state.setdefault("tickets", {})
    actions: list[str] = []

    if approve_art:
        if not ticket_id:
            raise ValueError("approve_art 必须指定 ticket_id")
        art_list = list(approvals.get("art_signoff_tickets") or [])
        if ticket_id not in art_list:
            art_list.append(ticket_id)
        approvals["art_signoff_tickets"] = art_list
        t_rec = dict(tickets.get(ticket_id) or {})
        if t_rec.get("status") == "awaiting_art_signoff":
            t_rec["status"] = "requeued"
            t_rec["note"] = note or "人工已批准审美源稿"
            tickets[ticket_id] = t_rec
        actions.append(f"art_approved:{ticket_id}")

    if clear_escalation:
        if not ticket_id:
            raise ValueError("clear_escalation 必须指定 ticket_id")
        t_rec = dict(tickets.get(ticket_id) or {})
        t_rec["status"] = "requeued"
        t_rec["attempts"] = 0
        t_rec["note"] = note or "人工解除升级熔断"
        tickets[ticket_id] = t_rec
        actions.append(f"escalation_cleared:{ticket_id}")

    if approve_rc_freeze:
        state["phase"] = "rc_freeze"
        state["rc_freeze_proposed"] = False
        approvals["rc_freeze_confirmed"] = True
        actions.append("phase_switched:rc_freeze")

    if resume_playtest:
        state["waves_since_human_playtest"] = 0
        if state.get("paused_reason") == "human_playtest_required":
            state["paused_reason"] = None
        actions.append("playtest_resumed")

    if approve_gate_d:
        approvals["gate_d_signed"] = True
        approvals["gate_d_note"] = note
        actions.append("gate_d_signed")

    if not actions:
        raise ValueError("未指定任何审批动作")

    state_path = save_state(root, state)
    return {"ok": True, "actions": actions, "state_path": state_path.as_posix(), "state": state}


def run_wave(
    project_path: str | Path,
    *,
    max_waves: int = 1,
    dry_run: bool = False,
    allow_local_merge: bool = False,
    step_executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    verifier: Callable[[str], dict[str, Any]] | None = None,
    independent_verifier: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    command_runner: Callable[..., dict[str, Any]] | None = None,
    webhook_sender: Callable[[str, dict[str, Any]], Any] | None = None,
    cleanup_worktrees: bool = True,
) -> dict[str, Any]:
    """执行 1~N 个多 Agent 并发波次（默认 dry_run=False 时仍要求 allow_local_merge 才合线）。"""
    root = Path(project_path).resolve()
    gates_loaded = load_release_gates(root)
    if not gates_loaded["configured"]:
        return {"ok": False, "status": "release_gates_missing", "message": "缺少 .game-agent/release-gates.yaml"}

    gates_cfg = gates_loaded["raw"]
    policy = gates_cfg.get("orchestrator_policy") or {}
    max_compile_retries = int(policy.get("max_compile_retries", 4))
    max_qa_reworks = int(policy.get("max_qa_reworks", 2))
    playtest_interval = int(policy.get("human_playtest_interval_waves", 3))
    rollback_enabled = bool(policy.get("rollback_on_gate_regression", True))

    state = load_state(root)
    if dry_run:
        plan = plan_wave(root, phase=state["phase"], state=state)
        gates_eval = evaluate_release_gates(root, phase=state["phase"], run_commands=False, state=state)
        return {
            "ok": bool(plan["ok"]),
            "status": "dry_run",
            "phase": state["phase"],
            "paused_reason": state.get("paused_reason"),
            "plan": plan,
            "gates": gates_eval,
            "allow_local_merge": allow_local_merge,
        }

    if state.get("paused_reason") == "human_playtest_required":
        return {
            "ok": False,
            "status": "paused_human_playtest",
            "message": "已达真人试玩间隔，请完成试玩后执行 `game-agent approve <project> --playtest-done` 恢复。",
            "paused_reason": state["paused_reason"],
        }

    is_git = detect_vcs(root) in ("git", "both")
    wave_reports: list[dict[str, Any]] = []
    webhook_results: list[dict[str, Any]] = []

    for _ in range(max(1, int(max_waves))):
        if state.get("paused_reason") == "human_playtest_required":
            break

        plan = plan_wave(root, phase=state["phase"], state=state)
        if not plan["ok"]:
            return {"ok": False, "status": "plan_blocked", "plan": plan, "waves": wave_reports}
        selected = plan["selected_tickets"]
        if not selected:
            break
        if step_executor is None:
            return {"ok": False, "status": "no_executor_configured", "message": "未配置 step_executor"}

        wave_id = plan["wave_id"]
        before_gates = evaluate_release_gates(
            root, phase=state["phase"], run_commands=False, state=state, command_runner=command_runner
        )
        serial_lock = threading.Lock()
        ticket_results: list[dict[str, Any]] = []
        merged_branches: list[str] = []
        wave_before_sha: str | None = None
        rolled_back = False

        # Phase 2：独立轻量 git worktree 并行改写
        def _execute_one(item: dict[str, Any]) -> dict[str, Any]:
            tid = item["id"]
            task_text = f"[{tid}] {item['title']}\n{item['raw_ticket'].get('repro', '')}".strip()
            run_res = run_autonomous_task(
                root,
                task_text,
                allowed_paths=item["write_allowlist"],
                max_compile_retries=max_compile_retries,
                max_qa_reworks=max_qa_reworks,
                isolate_git=is_git,
                isolation_mode="worktree" if is_git else "branch",
                worktree_root=str(state.get("worktree_root") or DEFAULT_WORKTREE_ROOT),
                role=item["worker_role"],
                role_prompt=item["role_prompt"],
                studio=item["owner_studio"],
                read_only_role=item["role_read_only"],
                step_executor=step_executor,
                verifier=verifier,
            )
            return {"item": item, "run_result": run_res}

        with ThreadPoolExecutor(max_workers=max(1, len(selected))) as pool:
            parallel_outputs = list(pool.map(_execute_one, selected))

        # Phase 3：单一热构建区串行独立复验与受控本地合线
        for bundle in parallel_outputs:
            item = bundle["item"]
            run_res = bundle["run_result"]
            tid = item["id"]
            iso = run_res.get("isolation") or {}
            wt_path = iso.get("worktree_path") or run_res.get("worktree_path")
            branch = iso.get("branch")
            t_rec = dict(state["tickets"].get(tid) or {"attempts": 0})

            if not run_res.get("ok"):
                attempts = int(t_rec.get("attempts", 0)) + 1
                t_rec["attempts"] = attempts
                t_rec["last_run_id"] = run_res.get("run_id")
                t_rec["last_status"] = run_res.get("status")
                if attempts >= max_qa_reworks:
                    t_rec["status"] = "escalated"
                    webhook_results.append(
                        _emit_webhook(
                            gates_cfg,
                            "ticket_escalated",
                            {"wave": wave_id, "ticket_id": tid, "attempts": attempts, "reason": run_res.get("message")},
                            webhook_sender=webhook_sender,
                        )
                    )
                else:
                    t_rec["status"] = "rework_required"
                state["tickets"][tid] = t_rec
                ticket_results.append({"id": tid, "outcome": t_rec["status"], "run_status": run_res.get("status")})
                continue

            # 分级审美卡点：产出源稿后挂起，不阻塞同波其他工单。
            if item["requires_art_signoff"]:
                t_rec["status"] = "awaiting_art_signoff"
                t_rec["last_run_id"] = run_res.get("run_id")
                t_rec["worktree_path"] = wt_path
                t_rec["branch"] = branch
                state["tickets"][tid] = t_rec
                webhook_results.append(
                    _emit_webhook(
                        gates_cfg,
                        "art_signoff_required",
                        {"wave": wave_id, "ticket_id": tid, "studio": item["owner_studio"], "branch": branch},
                        webhook_sender=webhook_sender,
                    )
                )
                ticket_results.append({"id": tid, "outcome": "awaiting_art_signoff", "branch": branch})
                continue

            with serial_lock:
                if independent_verifier is None:
                    t_rec["status"] = "pending_independent_verify"
                    t_rec["last_run_id"] = run_res.get("run_id")
                    t_rec["worktree_path"] = wt_path
                    t_rec["branch"] = branch
                    state["tickets"][tid] = t_rec
                    ticket_results.append({"id": tid, "outcome": "pending_independent_verify", "branch": branch})
                    continue

                ver_res = independent_verifier(item, run_res)
                if not bool(ver_res.get("ok")):
                    attempts = int(t_rec.get("attempts", 0)) + 1
                    t_rec["attempts"] = attempts
                    t_rec["last_status"] = "independent_verify_failed"
                    t_rec["status"] = "escalated" if attempts >= max_qa_reworks else "rework_required"
                    if t_rec["status"] == "escalated":
                        webhook_results.append(
                            _emit_webhook(
                                gates_cfg,
                                "ticket_escalated",
                                {"wave": wave_id, "ticket_id": tid, "reason": ver_res.get("reason", "独立复验未通过")},
                                webhook_sender=webhook_sender,
                            )
                        )
                    state["tickets"][tid] = t_rec
                    ticket_results.append({"id": tid, "outcome": t_rec["status"], "verify_reason": ver_res.get("reason")})
                    continue

                merge_info: dict[str, Any] = {"ok": False, "status": "no_git_or_not_authorized"}
                if is_git and wt_path and branch:
                    commit_res = commit_worktree_changes(
                        wt_path,
                        f"wave({wave_id}): {tid} {item['title']}",
                        allowed_paths=item["write_allowlist"],
                    )
                    if not commit_res.get("ok"):
                        t_rec["status"] = "escalated"
                        t_rec["last_status"] = commit_res.get("status")
                        state["tickets"][tid] = t_rec
                        ticket_results.append({"id": tid, "outcome": "escalated", "commit_error": commit_res.get("detail")})
                        continue
                    merge_info = merge_branch_to_integration(
                        root,
                        branch,
                        integration_branch=str(state.get("integration_branch") or DEFAULT_INTEGRATION_BRANCH),
                        protected_branches=list(state.get("protected_branches") or DEFAULT_PROTECTED_BRANCHES),
                        allow_local_merge=allow_local_merge,
                        worktree_root=str(state.get("worktree_root") or DEFAULT_WORKTREE_ROOT),
                    )
                    if merge_info.get("ok"):
                        if wave_before_sha is None:
                            wave_before_sha = merge_info.get("before_sha")
                        merged_branches.append(branch)
                        if cleanup_worktrees:
                            remove_worktree(
                                root,
                                wt_path,
                                branch=branch,
                                delete_branch=True,
                                protected_branches=list(state.get("protected_branches") or DEFAULT_PROTECTED_BRANCHES),
                            )

                t_rec["status"] = "verified" if (merge_info.get("ok") or not allow_local_merge or not is_git) else "merge_blocked"
                t_rec["last_run_id"] = run_res.get("run_id")
                t_rec["merge"] = merge_info
                state["tickets"][tid] = t_rec
                ticket_results.append(
                    {"id": tid, "outcome": t_rec["status"], "merge_status": merge_info.get("status")}
                )

        # Phase 4：波次结算、门禁退化自动回滚与检查点
        after_gates = evaluate_release_gates(
            root, phase=state["phase"], run_commands=False, state=state, command_runner=command_runner
        )
        regressions = detect_gate_regression(before_gates, after_gates)
        if rollback_enabled and regressions and merged_branches and wave_before_sha:
            rb_res = rollback_integration_branch(
                root,
                str(state.get("integration_branch") or DEFAULT_INTEGRATION_BRANCH),
                wave_before_sha,
                protected_branches=list(state.get("protected_branches") or DEFAULT_PROTECTED_BRANCHES),
            )
            rolled_back = bool(rb_res.get("ok"))

        state["wave_index"] = int(state.get("wave_index", 0)) + 1
        state["waves_since_human_playtest"] = int(state.get("waves_since_human_playtest", 0)) + 1

        gate_c = (after_gates.get("gates") or {}).get("gate_c_experience") or {}
        if not regressions and gate_c.get("status") in ("passed", "pending_consecutive"):
            state["consecutive_green_waves"] = int(state.get("consecutive_green_waves", 0)) + 1
        else:
            state["consecutive_green_waves"] = 0

        if state["phase"] != "rc_freeze" and after_gates.get("rc_transition_ready") and not state.get("rc_freeze_proposed"):
            state["rc_freeze_proposed"] = True
            webhook_results.append(
                _emit_webhook(
                    gates_cfg,
                    "rc_freeze_proposed",
                    {"wave": wave_id, "score": (after_gates.get("experience") or {}).get("total_score")},
                    webhook_sender=webhook_sender,
                )
            )

        if state["phase"] == "rc_freeze":
            after_re = evaluate_release_gates(root, phase="rc_freeze", run_commands=False, state=state)
            gc_after = (after_re.get("gates") or {}).get("gate_c_experience") or {}
            if gc_after.get("status") == "passed":
                webhook_results.append(
                    _emit_webhook(
                        gates_cfg,
                        "gate_d_ready",
                        {"wave": wave_id, "integration_branch": state["integration_branch"]},
                        webhook_sender=webhook_sender,
                    )
                )

        if playtest_interval > 0 and state["waves_since_human_playtest"] >= playtest_interval:
            state["paused_reason"] = "human_playtest_required"

        report = {
            "wave_id": wave_id,
            "phase": state["phase"],
            "finished_at": _now_iso(),
            "selected_count": len(selected),
            "tickets": ticket_results,
            "merged_branches": merged_branches,
            "regressions": regressions,
            "rolled_back": rolled_back,
            "paused_reason": state["paused_reason"],
            "rc_freeze_proposed": state["rc_freeze_proposed"],
            "webhooks": webhook_results,
        }
        state.setdefault("history", []).append(report)
        save_state(root, state)
        _write_wave_report(root, wave_id, report)
        webhook_results.append(
            _emit_webhook(gates_cfg, "wave_completed", report, webhook_sender=webhook_sender)
        )
        wave_reports.append(report)

    state_path = _state_path(root) if wave_reports else save_state(root, state)
    return {
        "ok": True,
        "status": "waves_completed" if wave_reports else "no_runnable_tickets",
        "phase": state["phase"],
        "paused_reason": state["paused_reason"],
        "waves": wave_reports,
        "state_path": state_path.as_posix(),
    }


def _write_wave_report(root: Path, wave_id: str, report: Mapping[str, Any]) -> None:
    out_dir = root / ".game-agent" / "orchestrator"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"wave-{wave_id}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        f"# Wave {wave_id} 战报",
        "",
        f"- **阶段**：`{report['phase']}`",
        f"- **选中工单数**：{report['selected_count']}",
        f"- **合入分支**：{', '.join(report['merged_branches']) or '无'}",
        f"- **门禁退化**：{', '.join(report['regressions']) or '无'}",
        f"- **自动回滚**：{'是' if report['rolled_back'] else '否'}",
        f"- **暂停原因**：{report['paused_reason'] or '无'}",
        "",
        "## 工单结果",
        "",
    ]
    for item in report["tickets"]:
        lines.append(f"- `{item['id']}` → `{item['outcome']}`")
    (out_dir / f"wave-{wave_id}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
