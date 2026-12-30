"""结构化运行轨迹留痕、分阶段事件流水与全局使用统计（`~/.game-agent/usage.jsonl`）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

MAX_USAGE_LOG_BYTES = 10 * 1024 * 1024
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_USAGE_LOG_LOCK = threading.Lock()


def _validate_run_id(run_id: str) -> None:
    if not run_id or not _SAFE_RUN_ID_RE.match(run_id) or ".." in run_id:
        raise ValueError(f"非法的 run_id：{run_id}（仅允许字母、数字、点、下划线与连字符）")


def append_run_event(
    project_path: str | Path,
    *,
    run_id: str,
    stage: str,
    event: str,
    ok: bool = True,
    duration_ms: float | None = None,
    cost_usd: float | None = None,
    detail: str | None = None,
    data: dict[str, Any] | None = None,
) -> Path | None:
    """向 `<project>/.game-agent/runs/<run_id>.events.jsonl` 追加单条阶段事件；IO 失败静默降级。"""
    _validate_run_id(run_id)
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "stage": stage,
        "event": event,
        "ok": bool(ok),
    }
    if duration_ms is not None:
        record["duration_ms"] = round(float(duration_ms), 1)
    if cost_usd is not None and cost_usd != 0:
        record["cost_usd"] = round(float(cost_usd), 6)
    if detail:
        record["detail"] = detail[:300]
    if data:
        record["data"] = data

    try:
        target = Path(project_path).resolve() / ".game-agent" / "runs" / f"{run_id}.events.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return target
    except OSError:
        return None


def load_run_events(project_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    """读取指定运行 ID 的阶段事件流水（跳过损坏行）。"""
    _validate_run_id(run_id)
    target = Path(project_path).resolve() / ".game-agent" / "runs" / f"{run_id}.events.jsonl"
    if not target.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        raw_lines = target.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def record_run_trace(
    project_path: str | Path,
    *,
    run_id: str,
    task: str,
    outcome: str,
    stage: str,
    engine: str = "generic",
    compile_retries: int = 0,
    qa_reworks: int = 0,
    duration_sec: float = 0.0,
    error_codes: Sequence[str] = (),
    rework_reasons: Sequence[str] = (),
    touched_paths: Sequence[str] = (),
    qa_rules: Sequence[str] = (),
    stage_timings_sec: dict[str, float] | None = None,
    stage_costs_usd: dict[str, float] | None = None,
    loaded_packs: Sequence[str] = (),
    events_path: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """将单次执行轨迹写入 `<project>/.game-agent/runs/<run_id>.json`。"""
    _validate_run_id(run_id)
    runs_dir = Path(project_path).resolve() / ".game-agent" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    target = runs_dir / f"{run_id}.json"

    payload: dict[str, Any] = {
        "schema_version": 2,
        "run_id": run_id,
        "engine": engine,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "task": task,
        "outcome": outcome,
        "stage": stage,
        "compile_retries": compile_retries,
        "qa_reworks": qa_reworks,
        "duration_sec": round(float(duration_sec), 2),
        "error_codes": list(error_codes),
        "rework_reasons": list(rework_reasons),
        "touched_paths": list(touched_paths),
        "qa_rules": list(qa_rules),
        "stage_timings_sec": dict(stage_timings_sec) if stage_timings_sec else {},
        "stage_costs_usd": dict(stage_costs_usd) if stage_costs_usd else {},
        "loaded_packs": list(loaded_packs),
    }
    if events_path:
        payload["events_path"] = events_path
    if extra:
        payload["extra"] = extra

    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_run_traces(project_path: str | Path, limit: int = 100) -> list[dict[str, Any]]:
    """读取项目下最近的运行轨迹（按时间倒序，跳过损坏 JSON）。"""
    runs_dir = Path(project_path).resolve() / ".game-agent" / "runs"
    if not runs_dir.is_dir() or limit <= 0:
        return []

    records: list[tuple[str, float, dict[str, Any]]] = []
    for trace_file in runs_dir.glob("*.json"):
        try:
            data = json.loads(trace_file.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        records.append((str(data.get("timestamp") or ""), trace_file.stat().st_mtime, data))

    records.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in records[:limit]]


def default_usage_log_path(usage_log_path: str | Path | None = None) -> Path:
    if usage_log_path is not None:
        return Path(usage_log_path).resolve()
    env_path = os.environ.get("GAME_AGENT_USAGE_LOG", "").strip()
    if env_path:
        return Path(env_path).resolve()
    return (Path.home() / ".game-agent" / "usage.jsonl").resolve()


def quality_sandbox(project_root: Path) -> Path | None:
    folder = project_root / ".game-agent" / "quality-sandbox"
    return folder if folder.is_dir() or folder.is_symlink() else None


def project_key(project_path: str | Path) -> str:
    """同名工程独立归集，使用日志不记录绝对目录。"""
    canonical = os.path.normcase(str(Path(project_path).resolve()))
    return hashlib.sha256(os.fsencode(canonical)).hexdigest()[:24]


def improvement_dir(project_path: str | Path) -> Path:
    from game_expert_agent.packs import improvement_shared_dir

    return improvement_shared_dir().parent / "auto-improve" / project_key(project_path)


def _append_usage(target: Path, event: dict[str, Any], max_bytes: int) -> None:
    with _USAGE_LOG_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        if max_bytes > 0 and target.is_file() and target.stat().st_size >= max_bytes:
            os.replace(target, target.with_name(target.name + ".1"))
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _record_improvement_signal(project: str | Path, event: dict[str, Any]) -> None:
    """只向已启动观察的工程分发必要信号，不复制路径、命令或自由文本。"""
    action = event["action"]
    if action in ("diagnose-log", "batch-check", "game_diagnose_log", "game_batch_check"):
        field = "error_codes"
    elif action in ("qa-scan", "game_qa_scan"):
        field = "qa_rules"
    elif event["source"] == "hook" and not event["ok"]:
        field = "block_category"
    else:
        return
    value = (event.get("meta") or {}).get(field)
    if not value:
        return
    folder = improvement_dir(project)
    if folder.is_dir() and folder.resolve() == folder:
        signal = {k: event[k] for k in ("timestamp", "source", "action", "project", "project_key", "ok")}
        signal["meta"] = {field: value}
        sources = event["meta"].get("source_keys")
        if sources:
            signal["meta"]["source_keys"] = sources
        _append_usage(folder / "signals.jsonl", signal, MAX_USAGE_LOG_BYTES)


def extract_result_meta(action: str, result: Any, project_path: str | Path | None = None) -> dict[str, Any]:
    """从 MCP/CLI/Pipeline 结构化返回值中提取紧凑、脱敏的改进信号。"""
    if not isinstance(result, dict):
        return {}
    meta: dict[str, Any] = {}

    sources: dict[str, set[str]] = {}

    def add_source(code: str, item: dict[str, Any]) -> None:
        if item.get("file"):
            filename = os.path.normcase(os.path.normpath(os.path.join(project_path or "", str(item["file"]))))
            sources.setdefault(code, set()).add(hashlib.sha256(os.fsencode(filename)).hexdigest()[:24])

    error_codes: list[str] = []
    for err in result.get("compile_errors") or (result.get("diagnosis") or {}).get("compile_errors") or ():
        if isinstance(err, dict) and err.get("code"):
            code = str(err["code"]).strip()
            error_codes.append(code)
            add_source(code, err)
    for code in result.get("error_codes") or ():
        cleaned = str(code).strip()
        if cleaned:
            error_codes.append(cleaned)
    if error_codes:
        meta["error_codes"] = list(dict.fromkeys(error_codes))[:20]

    qa_rules: list[str] = []
    warning_rules: list[str] = []
    for item in result.get("findings") or ():
        if not isinstance(item, dict) or not item.get("rule"):
            continue
        rule = str(item["rule"]).strip()
        if item.get("severity") == "error":
            qa_rules.append(rule)
            add_source(rule, item)
        else:
            warning_rules.append(rule)
    if qa_rules:
        meta["qa_rules"] = list(dict.fromkeys(qa_rules))[:20]
    if sources:
        meta["source_keys"] = {
            code: sorted(sources[code])[:20]
            for code in meta.get("error_codes", []) + meta.get("qa_rules", []) if code in sources
        }
    if warning_rules:
        meta["warning_rules"] = list(dict.fromkeys(warning_rules))[:20]

    ignored_rules = [str(r).strip() for r in (result.get("ignored_rules") or ()) if str(r).strip()]
    if ignored_rules:
        meta["ignored_rules"] = list(dict.fromkeys(ignored_rules))[:20]
    if isinstance(result.get("ignored_count"), int) and result["ignored_count"] > 0:
        meta["ignored_count"] = result["ignored_count"]

    diff_stats = result.get("diff_stats")
    if isinstance(diff_stats, dict):
        for src_key, dst_key in (("added", "diff_added"), ("deleted", "diff_deleted"), ("net", "diff_net")):
            if isinstance(diff_stats.get(src_key), int):
                meta[dst_key] = diff_stats[src_key]

    for int_key in ("error_count", "warning_count", "compile_retries", "qa_reworks"):
        if isinstance(result.get(int_key), int):
            meta[int_key] = result[int_key]

    if action in ("profile", "game_profile_project"):
        detection = result.get("detection") or {}
        if isinstance(detection, dict):
            if detection.get("sub_engine"):
                meta["sub_engine"] = str(detection["sub_engine"])
            if detection.get("reason"):
                meta["detection_reason"] = str(detection["reason"])[:120]
            if isinstance(detection.get("auto_hook"), bool):
                meta["auto_hook"] = detection["auto_hook"]
        if result.get("default_verify_channel"):
            meta["verify_channel"] = str(result["default_verify_channel"])
        module_count = (result.get("stats") or {}).get("module_count")
        if isinstance(module_count, int):
            meta["module_count"] = module_count

    lock_status = (result.get("lock") or {}).get("status") if isinstance(result.get("lock"), dict) else None
    if lock_status:
        meta["lock_status"] = str(lock_status)

    if result.get("stage"):
        meta["stage"] = str(result["stage"])
    if isinstance(result.get("spent_usd"), (int, float)):
        meta["spent_usd"] = round(float(result["spent_usd"]), 4)

    summary = result.get("summary")
    if action in ("bench", "benchmark") and isinstance(summary, dict):
        for key in ("executor", "verify_mode"):
            if result.get(key):
                meta[key] = str(result[key])
        for key in ("pass_rate", "passed_cases", "total_cases"):
            if isinstance(summary.get(key), (int, float)):
                meta[key] = summary[key]

    return meta


def record_usage_event(
    *,
    source: str,
    action: str,
    ok: bool,
    project_path: str | Path | None = None,
    engine: str | None = None,
    status: str | None = None,
    duration_ms: float | None = None,
    detail: str | None = None,
    meta: dict[str, Any] | None = None,
    usage_log_path: str | Path | None = None,
    max_bytes: int = MAX_USAGE_LOG_BYTES,
) -> Path | None:
    """追加一条全局轻量使用记录（超限自动轮转到 `.1`）；IO 失败静默降级。"""
    event: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "action": action,
        "ok": bool(ok),
    }
    if engine:
        event["engine"] = engine
    if status:
        event["status"] = status
    if duration_ms is not None:
        event["duration_ms"] = round(float(duration_ms), 1)
    if detail:
        event["detail"] = detail
    if meta:
        event["meta"] = meta

    if project_path is not None and str(project_path).strip():
        try:
            root = Path(project_path).resolve()
            if source in ("cli", "mcp") and quality_sandbox(root):
                return None
            event["project"] = root.name
            event["project_key"] = project_key(root)
            _record_improvement_signal(root, event)
        except (OSError, RuntimeError, ValueError):
            pass  # 观察任务不能影响正常埋点、MCP 或门禁返回。
    try:
        target = default_usage_log_path(usage_log_path)
        _append_usage(target, event, max_bytes)
        return target
    except OSError:
        return None


def record_hook_heartbeat(
    *,
    project_path: str | Path,
    engine: str,
    tool_name: str | None = None,
    usage_log_path: str | Path | None = None,
) -> bool:
    """按工程+引擎每日记录一次 PreToolUse 放行心跳，消除门禁“静默盲区”。"""
    proj_name = Path(project_path).name or str(project_path)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry_key = f"{proj_name}:{engine}"
    try:
        log_path = default_usage_log_path(usage_log_path)
        state_file = log_path.with_name("hook_heartbeat.json")
        seen_today: list[str] = []
        if state_file.is_file():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8-sig", errors="replace"))
            except json.JSONDecodeError:
                loaded = {}
            if isinstance(loaded, dict) and isinstance(loaded.get(today), list):
                seen_today = [str(x) for x in loaded[today]]
        if entry_key in seen_today:
            return False
        seen_today.append(entry_key)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        # 仅保留当天条目，避免状态文件持续增长。
        state_file.write_text(json.dumps({today: seen_today}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        return False

    record_usage_event(
        source="hook",
        action="pretool_active",
        ok=True,
        project_path=project_path,
        engine=engine,
        status="active",
        meta={"tool_name": tool_name} if tool_name else None,
        usage_log_path=usage_log_path,
    )
    return True


def load_usage_events(
    *,
    days: int | None = 30,
    project_filter: str | None = None,
    engine_filter: str | None = None,
    usage_log_path: str | Path | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """加载并按时间窗/工程/引擎过滤全局使用记录。"""
    try:
        target = default_usage_log_path(usage_log_path)
        raw_lines = target.read_text(encoding="utf-8-sig", errors="replace").splitlines() if target.is_file() else []
        log_path_str = target.as_posix()
    except OSError:
        return [], ""

    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days is not None and days > 0 else None
    proj_needle = project_filter.strip().lower() if project_filter and project_filter.strip() else None
    eng_needle = engine_filter.strip().lower() if engine_filter and engine_filter.strip() else None

    matched: list[dict[str, Any]] = []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if cutoff is not None:
            parsed_ts = _parse_utc_timestamp(str(item.get("timestamp") or ""))
            if parsed_ts is not None and parsed_ts < cutoff:
                continue
        if proj_needle and proj_needle not in str(item.get("project") or "").lower():
            continue
        if eng_needle and eng_needle != str(item.get("engine") or "").lower():
            continue
        matched.append(item)
    return matched, log_path_str


def summarize_usage(
    *,
    days: int | None = 7,
    project_filter: str | None = None,
    engine_filter: str | None = None,
    recent_limit: int = 10,
    usage_log_path: str | Path | None = None,
) -> dict[str, Any]:
    matched, log_path_str = load_usage_events(
        days=days,
        project_filter=project_filter,
        engine_filter=engine_filter,
        usage_log_path=usage_log_path,
    )

    by_source: Counter[str] = Counter()
    by_engine: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    action_stats: dict[str, list[int]] = {}
    latency_stats: dict[str, list[float]] = {}
    by_project: Counter[str] = Counter()
    error_codes: Counter[str] = Counter()
    qa_rules: Counter[str] = Counter()
    warning_rules: Counter[str] = Counter()
    ignored_rules: Counter[str] = Counter()
    hook_denies: Counter[tuple[str, str]] = Counter()
    hook_active: dict[tuple[str, str], dict[str, Any]] = {}
    generic_fallbacks: Counter[tuple[str, str, str]] = Counter()
    ok_calls = 0

    for item in matched:
        is_ok = bool(item.get("ok"))
        if is_ok:
            ok_calls += 1
        source = str(item.get("source") or "unknown")
        action = str(item.get("action") or "unknown")
        engine = str(item.get("engine") or "").strip()
        project = str(item.get("project") or "").strip()
        status = str(item.get("status") or ("ok" if is_ok else "failed"))
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}

        by_source[source] += 1
        by_status[status] += 1
        if engine:
            by_engine[engine] += 1
        pair = action_stats.setdefault(action, [0, 0])
        pair[0 if is_ok else 1] += 1
        if isinstance(item.get("duration_ms"), (int, float)):
            latency_stats.setdefault(action, []).append(float(item["duration_ms"]))
        if project:
            by_project[project] += 1

        for code in meta.get("error_codes") or ():
            cleaned = str(code).strip().upper()
            if cleaned:
                error_codes[cleaned] += 1
        for rule in meta.get("qa_rules") or ():
            cleaned = str(rule).strip()
            if cleaned:
                qa_rules[cleaned] += 1
        for rule in meta.get("warning_rules") or ():
            cleaned = str(rule).strip()
            if cleaned:
                warning_rules[cleaned] += 1
        for rule in meta.get("ignored_rules") or ():
            cleaned = str(rule).strip()
            if cleaned:
                ignored_rules[cleaned] += 1
        if source == "hook" and action in ("pretool_active", "session_start"):
            key = (project or "-", engine or "unknown")
            ts = str(item.get("timestamp") or "")
            entry = hook_active.setdefault(key, {"project": key[0], "engine": key[1], "last_seen": ts, "count": 0})
            entry["count"] += 1
            if ts > entry["last_seen"]:
                entry["last_seen"] = ts
        elif source == "hook" and not is_ok:
            cat = str(meta.get("block_category") or "other")
            detail = str(item.get("detail") or "")[:120]
            hook_denies[(cat, detail)] += 1
        if engine == "generic" and action in ("profile", "game_profile_project"):
            sub_eng = str(meta.get("sub_engine") or "generic")
            reason = str(meta.get("detection_reason") or "generic_fallback")
            generic_fallbacks[(project or "-", sub_eng, reason)] += 1

    by_action = sorted(
        ({"action": name, "total": ok + fail, "ok": ok, "failed": fail} for name, (ok, fail) in action_stats.items()),
        key=lambda row: (-row["total"], row["action"]),
    )
    slow_actions = sorted(
        (
            {
                "action": name,
                "avg_ms": round(sum(vals) / len(vals), 1),
                "max_ms": round(max(vals), 1),
                "count": len(vals),
            }
            for name, vals in latency_stats.items()
            if vals
        ),
        key=lambda row: (-row["avg_ms"], row["action"]),
    )[:8]

    total = len(matched)
    return {
        "log_path": log_path_str,
        "days": days,
        "project_filter": project_filter,
        "engine_filter": engine_filter,
        "total_calls": total,
        "ok_calls": ok_calls,
        "failed_calls": total - ok_calls,
        "by_source": dict(by_source),
        "by_engine": dict(by_engine),
        "by_status": dict(by_status),
        "by_action": by_action,
        "by_project": [{"project": name, "calls": count} for name, count in by_project.most_common()],
        "top_error_codes": [{"code": c, "count": n} for c, n in error_codes.most_common(10)],
        "top_qa_rules": [{"rule": r, "count": n} for r, n in qa_rules.most_common(10)],
        "top_warning_rules": [{"rule": r, "count": n} for r, n in warning_rules.most_common(10)],
        "top_ignored_rules": [{"rule": r, "count": n} for r, n in ignored_rules.most_common(10)],
        "top_hook_denies": [
            {"category": cat, "detail": detail, "count": n} for (cat, detail), n in hook_denies.most_common(10)
        ],
        "hook_active_projects": sorted(hook_active.values(), key=lambda row: row["last_seen"], reverse=True),
        "generic_fallbacks": [
            {"project": proj, "sub_engine": sub, "reason": reason, "count": n}
            for (proj, sub, reason), n in generic_fallbacks.most_common(10)
        ],
        "slow_actions": slow_actions,
        "recent": sorted(matched, key=lambda row: str(row.get("timestamp") or ""), reverse=True)[:recent_limit],
    }


def _parse_utc_timestamp(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
