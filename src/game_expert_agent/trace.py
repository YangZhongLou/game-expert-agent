"""结构化运行轨迹留痕与全局使用统计（`~/.game-agent/usage.jsonl`）。"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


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
    extra: dict[str, Any] | None = None,
) -> Path:
    """将单次执行轨迹写入 `<project>/.game-agent/runs/<run_id>.json`。"""
    if not run_id or not _SAFE_RUN_ID_RE.match(run_id) or ".." in run_id:
        raise ValueError(f"非法的 run_id：{run_id}（仅允许字母、数字、点、下划线与连字符）")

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
    }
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
    usage_log_path: str | Path | None = None,
) -> Path | None:
    """追加一条全局轻量使用记录；遇权限/IO 失败静默降级，绝不阻断主流程。"""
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
    if project_path is not None and str(project_path).strip():
        event["project"] = Path(project_path).name or str(project_path)
    if duration_ms is not None:
        event["duration_ms"] = round(float(duration_ms), 1)
    if detail:
        event["detail"] = detail

    try:
        target = default_usage_log_path(usage_log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return target
    except OSError:
        return None


def summarize_usage(
    *,
    days: int | None = 7,
    project_filter: str | None = None,
    engine_filter: str | None = None,
    recent_limit: int = 10,
    usage_log_path: str | Path | None = None,
) -> dict[str, Any]:
    try:
        target = default_usage_log_path(usage_log_path)
        raw_lines = target.read_text(encoding="utf-8-sig", errors="replace").splitlines() if target.is_file() else []
        log_path_str = target.as_posix()
    except OSError:
        raw_lines = []
        log_path_str = ""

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

    by_source: Counter[str] = Counter()
    by_engine: Counter[str] = Counter()
    action_stats: dict[str, list[int]] = {}
    by_project: Counter[str] = Counter()
    ok_calls = 0

    for item in matched:
        is_ok = bool(item.get("ok"))
        if is_ok:
            ok_calls += 1
        by_source[str(item.get("source") or "unknown")] += 1
        if item.get("engine"):
            by_engine[str(item["engine"])] += 1
        action = str(item.get("action") or "unknown")
        pair = action_stats.setdefault(action, [0, 0])
        pair[0 if is_ok else 1] += 1
        project = str(item.get("project") or "").strip()
        if project:
            by_project[project] += 1

    by_action = sorted(
        ({"action": name, "total": ok + fail, "ok": ok, "failed": fail} for name, (ok, fail) in action_stats.items()),
        key=lambda row: (-row["total"], row["action"]),
    )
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
        "by_action": by_action,
        "by_project": [{"project": name, "calls": count} for name, count in by_project.most_common()],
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
