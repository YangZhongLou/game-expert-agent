"""上线门禁契约解析与机检评估（Gate A/B/C/D + RC 冻结过渡判定）。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

RELEASE_GATES_MANIFEST_REL = ".game-agent/release-gates.yaml"
OPEN_TICKET_STATUSES = frozenset({"open", "triaged", "in_progress", "fixed_pending_verify", "regressed"})


def load_release_gates(project_path: str | Path) -> dict[str, Any]:
    """读取 `<project>/.game-agent/release-gates.yaml`；缺失则返回空配置描述。"""
    root = Path(project_path).resolve()
    cfg_path = root / RELEASE_GATES_MANIFEST_REL
    if not cfg_path.is_file():
        return {"configured": False, "config_path": None, "raw": {}}
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig", errors="replace"))
    if not isinstance(raw, dict):
        raise ValueError(f"release-gates.yaml 必须为 YAML 映射对象：{cfg_path.as_posix()}")
    return {"configured": True, "config_path": cfg_path.as_posix(), "raw": raw}


def _read_jsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
    if not path.is_file():
        return [], 0
    rows: list[dict[str, Any]] = []
    malformed = 0
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            item = json.loads(cleaned)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(item, dict):
            rows.append(item)
        else:
            malformed += 1
    return rows, malformed


def load_experience_store(project_path: str | Path, gates_cfg: Mapping[str, Any]) -> dict[str, Any]:
    """读取体验台账 ledger.jsonl 与波次评分 waves.jsonl（零锁只读）。"""
    root = Path(project_path).resolve()
    policy = gates_cfg.get("orchestrator_policy") or {}
    provider = policy.get("backlog_provider") or {}
    ledger_rel = str(provider.get("ledger_path") or "Artifacts/experience-feedback/ledger.jsonl")
    waves_rel = str(provider.get("waves_path") or "Artifacts/experience-feedback/waves.jsonl")
    ledger_path = root / ledger_rel
    waves_path = root / waves_rel

    tickets, ledger_malformed = _read_jsonl(ledger_path)
    waves, waves_malformed = _read_jsonl(waves_path)
    open_tickets = [t for t in tickets if str(t.get("status") or "open") in OPEN_TICKET_STATUSES]
    open_by_severity = {"P0": 0, "P1": 0, "P2": 0}
    for t in open_tickets:
        sev = str(t.get("severity") or "P2").upper()
        open_by_severity[sev] = open_by_severity.get(sev, 0) + 1

    latest_wave = waves[-1] if waves else None
    return {
        "ledger_path": ledger_path.as_posix(),
        "waves_path": waves_path.as_posix(),
        "total_tickets": len(tickets),
        "tickets": tickets,
        "open_tickets": open_tickets,
        "open_by_severity": open_by_severity,
        "waves": waves,
        "latest_wave": latest_wave,
        "malformed_rows": ledger_malformed + waves_malformed,
    }


def _default_command_runner(cmd: str, cwd: Path, timeout_sec: int = 1800) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )
    return {
        "exit_code": proc.returncode,
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
    }


def _eval_command_check(
    check_spec: Mapping[str, Any],
    root: Path,
    *,
    phase: str,
    run_commands: bool,
    command_runner: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    req_phases = check_spec.get("required_in_phases")
    if isinstance(req_phases, list) and req_phases and phase not in req_phases:
        return {"status": "skipped_for_phase", "reason": f"仅在阶段 {req_phases} 必跑"}

    cmd = str(check_spec.get("command") or "").strip()
    if not cmd:
        return {"status": "manual_or_external", "reason": "未绑定可执行命令"}
    if not run_commands:
        return {"status": "not_run", "command": cmd, "reason": "只读模式未执行命令"}

    res = command_runner(cmd, root)
    exit_code = int(res.get("exit_code", 1))
    expect_code = int(check_spec.get("expect_exit_code", 0))
    if exit_code != expect_code:
        return {"status": "failed", "command": cmd, "exit_code": exit_code, "reason": f"退出码 {exit_code} != {expect_code}"}

    json_field = check_spec.get("expect_json_field")
    if json_field is not None:
        raw_stdout = str(res.get("stdout") or "").strip()
        try:
            payload = json.loads(raw_stdout)
        except json.JSONDecodeError:
            return {"status": "failed", "command": cmd, "reason": f"输出非合法 JSON，无法校验 {json_field}"}
        actual = payload.get(json_field)
        expect_max = check_spec.get("expect_max")
        if actual is None:
            return {"status": "failed", "command": cmd, "reason": f"JSON 缺少字段 {json_field}"}
        if expect_max is not None and float(actual) > float(expect_max):
            return {"status": "failed", "command": cmd, "reason": f"{json_field}={actual} 超过上限 {expect_max}"}
    return {"status": "passed", "command": cmd, "exit_code": exit_code}


def evaluate_release_gates(
    project_path: str | Path,
    *,
    phase: str | None = None,
    run_commands: bool = False,
    state: Mapping[str, Any] | None = None,
    command_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """机检评估 Gate A/B/C/D、RC 冻结过渡条件与总体上线就绪度。"""
    root = Path(project_path).resolve()
    loaded = load_release_gates(root)
    if not loaded["configured"]:
        return {
            "ok": False,
            "configured": False,
            "status": "release_gates_missing",
            "message": f"未找到 {RELEASE_GATES_MANIFEST_REL}",
            "gates": {},
            "rc_transition_ready": False,
            "release_ready": False,
        }

    cfg = loaded["raw"]
    phases_cfg = cfg.get("phases") or {}
    active_phase = (phase or (state or {}).get("phase") or phases_cfg.get("initial") or "feature_finish").strip()
    store = load_experience_store(root, cfg)
    runner = command_runner or _default_command_runner
    gates_cfg = cfg.get("gates") or {}
    dims_spec = cfg.get("experience_dimensions") or {}
    completed_milestones = set((state or {}).get("completed_milestones") or ())
    approvals = dict((state or {}).get("approvals") or {})
    consecutive_green = int((state or {}).get("consecutive_green_waves") or 0)

    # Gate A：工程、性能与打包
    gate_a_cfg = gates_cfg.get("gate_a_engineering") or {}
    gate_a_checks: dict[str, Any] = {}
    for ck_name, ck_spec in (gate_a_cfg.get("checks") or {}).items():
        if not isinstance(ck_spec, Mapping):
            continue
        if ck_spec.get("command"):
            gate_a_checks[ck_name] = _eval_command_check(
                ck_spec, root, phase=active_phase, run_commands=run_commands, command_runner=runner
            )
        else:
            gate_a_checks[ck_name] = {
                "status": "not_run" if not run_commands else "external_check_required",
                "automation_filter": ck_spec.get("automation_filter"),
            }
    a_statuses = [v["status"] for v in gate_a_checks.values() if v["status"] != "skipped_for_phase"]
    if any(s == "failed" for s in a_statuses):
        gate_a_status = "failed"
    elif a_statuses and all(s == "passed" for s in a_statuses):
        gate_a_status = "passed"
    else:
        gate_a_status = "not_run"

    # Gate B：玩法闭环、数值与稳定性
    gate_b_cfg = gates_cfg.get("gate_b_gameplay") or {}
    gate_b_checks: dict[str, Any] = {}
    for ck_name, ck_spec in (gate_b_cfg.get("checks") or {}).items():
        if ck_name in completed_milestones:
            gate_b_checks[ck_name] = {"status": "passed"}
            continue
        token = ck_name.replace("_", "-").lower()
        blocking_open = [
            t.get("id")
            for t in store["open_tickets"]
            if token in str(t.get("title") or "").lower() or ck_name.lower() in str(t.get("title") or "").lower()
        ]
        if blocking_open:
            gate_b_checks[ck_name] = {"status": "failed", "blocking_tickets": blocking_open}
        else:
            gate_b_checks[ck_name] = {"status": "not_run", "spec": ck_spec}
    b_statuses = [v["status"] for v in gate_b_checks.values()]
    if any(s == "failed" for s in b_statuses):
        gate_b_status = "failed"
    elif b_statuses and all(s == "passed" for s in b_statuses):
        gate_b_status = "passed"
    else:
        gate_b_status = "not_run"

    # Gate C：8 维度体验评分、单维底线与 P0/P1 清零
    gate_c_cfg = gates_cfg.get("gate_c_experience") or {}
    total_min = int(gate_c_cfg.get("total_score_min", 85))
    dim_min_ratio = float(gate_c_cfg.get("dimension_min_ratio", 0.75))
    max_open_p0 = int(gate_c_cfg.get("max_open_p0", 0))
    max_open_p1 = int(gate_c_cfg.get("max_open_p1", 0))
    req_consecutive = int(gate_c_cfg.get("require_consecutive_waves", 2))

    latest_wave = store["latest_wave"]
    total_score = int(latest_wave.get("total_score", 0)) if latest_wave else 0
    scores_map = dict(latest_wave.get("scores") or {}) if latest_wave else {}
    low_dimensions: list[dict[str, Any]] = []
    for dim_key, max_val in dims_spec.items():
        actual = int(scores_map.get(dim_key, 0))
        ratio = (actual / float(max_val)) if max_val else 0.0
        if ratio < dim_min_ratio:
            low_dimensions.append({"dimension": dim_key, "score": actual, "max": max_val, "ratio": round(ratio, 3)})

    open_p0 = int(store["open_by_severity"].get("P0", 0))
    open_p1 = int(store["open_by_severity"].get("P1", 0))
    c_score_ok = bool(latest_wave) and total_score >= total_min and not low_dimensions
    c_tickets_ok = open_p0 <= max_open_p0 and open_p1 <= max_open_p1
    if c_score_ok and c_tickets_ok and consecutive_green >= req_consecutive:
        gate_c_status = "passed"
    elif c_score_ok and c_tickets_ok:
        gate_c_status = "pending_consecutive"
    else:
        gate_c_status = "failed"

    # Gate D：真人终验与正式发行，严禁自动通过
    gate_d_cfg = gates_cfg.get("gate_d_release_human") or {}
    gate_d_signed = bool(approvals.get("gate_d_signed", False))
    gate_d_status = "passed" if gate_d_signed else "pending_human"

    # RC 冻结过渡判定
    rc_cfg = phases_cfg.get("rc_transition_criteria") or {}
    rc_total_min = int(rc_cfg.get("min_total_experience_score", 85))
    rc_dim_ratio = float(rc_cfg.get("min_dimension_ratio", 0.75))
    rc_low_dims = [
        k for k, mv in dims_spec.items() if (int(scores_map.get(k, 0)) / float(mv) if mv else 0.0) < rc_dim_ratio
    ]
    missing_milestones: list[str] = []
    for req_ms in rc_cfg.get("required_milestones_or_changes") or ():
        needle = str(req_ms).strip().lower()
        open_match = any(needle in str(t.get("title") or "").lower() for t in store["open_tickets"])
        if open_match or (req_ms not in completed_milestones and needle not in {m.lower() for m in completed_milestones}):
            missing_milestones.append(str(req_ms))
    rc_transition_ready = (
        bool(latest_wave)
        and total_score >= rc_total_min
        and not rc_low_dims
        and not missing_milestones
    )

    gates_result = {
        "gate_a_engineering": {
            "display_name": gate_a_cfg.get("display_name", "Gate A"),
            "auto_pass": bool(gate_a_cfg.get("auto_pass", True)),
            "status": gate_a_status,
            "checks": gate_a_checks,
        },
        "gate_b_gameplay": {
            "display_name": gate_b_cfg.get("display_name", "Gate B"),
            "auto_pass": bool(gate_b_cfg.get("auto_pass", True)),
            "status": gate_b_status,
            "checks": gate_b_checks,
        },
        "gate_c_experience": {
            "display_name": gate_c_cfg.get("display_name", "Gate C"),
            "auto_pass": gate_c_cfg.get("auto_pass", "conditional"),
            "status": gate_c_status,
            "total_score": total_score,
            "total_score_min": total_min,
            "low_dimensions": low_dimensions,
            "open_by_severity": dict(store["open_by_severity"]),
            "consecutive_green_waves": consecutive_green,
            "require_consecutive_waves": req_consecutive,
        },
        "gate_d_release_human": {
            "display_name": gate_d_cfg.get("display_name", "Gate D"),
            "auto_pass": False,
            "status": gate_d_status,
            "checks": list(gate_d_cfg.get("checks") or []),
        },
    }

    release_ready = (
        gate_a_status == "passed"
        and gate_b_status == "passed"
        and gate_c_status == "passed"
        and gate_d_status == "passed"
    )
    return {
        "ok": True,
        "configured": True,
        "config_path": loaded["config_path"],
        "phase": active_phase,
        "release_target": cfg.get("release_target") or {},
        "experience": {
            "latest_wave": latest_wave.get("wave") if latest_wave else None,
            "total_score": total_score,
            "open_tickets_count": len(store["open_tickets"]),
            "open_by_severity": dict(store["open_by_severity"]),
            "malformed_rows": store["malformed_rows"],
        },
        "gates": gates_result,
        "rc_transition_ready": rc_transition_ready,
        "rc_missing_milestones": missing_milestones,
        "release_ready": release_ready,
    }


def detect_gate_regression(before_eval: Mapping[str, Any], after_eval: Mapping[str, Any]) -> list[str]:
    """比较合入前后门禁结果，返回退化原因列表。"""
    reasons: list[str] = []
    before_gates = before_eval.get("gates") or {}
    after_gates = after_eval.get("gates") or {}
    for gate_key in ("gate_a_engineering", "gate_b_gameplay", "gate_c_experience"):
        b_status = (before_gates.get(gate_key) or {}).get("status")
        a_status = (after_gates.get(gate_key) or {}).get("status")
        if b_status == "passed" and a_status == "failed":
            reasons.append(f"{gate_key} 从 passed 退化为 failed")

    b_exp = before_eval.get("experience") or {}
    a_exp = after_eval.get("experience") or {}
    if int(a_exp.get("total_score", 0)) < int(b_exp.get("total_score", 0)):
        reasons.append(f"体验总分回退: {b_exp.get('total_score')} -> {a_exp.get('total_score')}")
    b_sev = b_exp.get("open_by_severity") or {}
    a_sev = a_exp.get("open_by_severity") or {}
    for sev in ("P0", "P1"):
        if int(a_sev.get(sev, 0)) > int(b_sev.get(sev, 0)):
            reasons.append(f"{sev} 未闭环工单增加: {b_sev.get(sev, 0)} -> {a_sev.get(sev, 0)}")
    return reasons
