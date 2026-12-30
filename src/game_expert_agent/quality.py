"""真实开发任务的交付与验收台账，按本机自然周汇总。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from game_expert_agent.improve import atomic_write_text, improvement_lock
from game_expert_agent.trace import default_usage_log_path, project_key, quality_sandbox

EVENTS = ("start", "redirect", "intervene", "delivered", "accepted", "rework", "change", "uncertain", "abandoned", "takeover")
FEEDBACK_SIGNALS = ("partial_result", "conflicting_results")
_TERMINAL = {"accepted", "abandoned", "takeover"}
_DECISIONS = {"accepted", "rework"}
_INTERVENTIONS = {"redirect", "intervene", "takeover"}
_CORRECTIONS = _INTERVENTIONS | {"rework"}
_CODE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ISSUE_CODES = {
    "boundary_error": ("boundary_bug", "off_by_one", "off_by_one_error", "boundary", "boundary_condition",
                       "boundary_condition_error", "inclusive_boundary", "range_boundary", "threshold_boundary"),
    "compile": ("compile_error", "compilation_error"),
    "crash": ("runtime_crash",),
    "null_reference": ("null_reference_exception", "null_pointer", "null_pointer_exception"),
    "save_load": ("save_load_bug", "save_load_error"),
    "frame_rate": ("fps_drop", "frame_drop"),
    "layout": ("layout_bug", "layout_error", "ui_layout"),
    "input_response": ("input_unresponsive", "input_not_responding"),
    "visibility": ("not_visible", "visibility_bug"),
    "connection": ("connection_error", "connection_failure"),
    "stall": ("freeze", "hang"),
    "resource_leak": ("resource_not_released",),
    "state_sync": ("state_desync", "state_mismatch"),
}
_ISSUE_NAMES = {name: code for code, aliases in ISSUE_CODES.items() for name in (code, *aliases)}


class QualityInputError(ValueError):
    """只包含可向宿主返回的参数或状态提示。"""


def _canonical_issues(issues: list[str]) -> list[str]:
    return sorted({_ISSUE_NAMES.get(issue.lower().replace("-", "_"), issue) for issue in issues})


def _ledger_folder(root: Path | None) -> Path:
    sandbox = quality_sandbox(root) if root else None
    bound = os.environ.get("GAME_AGENT_QUALITY_TEST_PROJECT")
    if bound:
        project = Path(bound).resolve()
        if not os.environ.get("GAME_AGENT_USAGE_LOG", "").strip() or root not in (None, project):
            raise ValueError("隔离测试仅允许绑定工程和独立日志")
        sandbox = default_usage_log_path().parent / "quality"
        if (not quality_sandbox(project) or sandbox.is_relative_to(project) or not sandbox.is_dir()
                or sandbox == (Path.home() / ".game-agent/quality").resolve()):
            raise ValueError("请预建沙盘标记和工程之外的独立台账")
    if sandbox is None:
        return default_usage_log_path().parent / "quality"
    if sandbox.resolve() != sandbox:
        raise ValueError("质量沙盘不可重定向")
    return sandbox


def record_quality_event(
    project_path: str, task_id: str, event: str, evidence_id: str,
    delivery: int = 0, issues: list[str] | None = None, direction_round: int = 0, host: str = "",
    basis: str = "explicit", cause: str = "", next_delivery: int = 0, feedback_signal: str = "",
) -> dict[str, Any]:
    """主线程按真实任务登记。只保存不透明编号、证据摘要和受控类别。"""
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise QualityInputError("project_path 必须指向已有工程目录")
    if event not in EVENTS:
        raise QualityInputError("event 必须为 " + ", ".join(EVENTS))
    if not _CODE.fullmatch(task_id):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", task_id) or ".." in task_id:
            raise QualityInputError("task_id 请用 1 至 64 位小写字母、数字、短横线或下划线，以字母或数字开头")
        # 非标准短编号单独映射，避免直接转小写把两个工单误并。
        task_id = "auto-" + hashlib.sha256(task_id.encode()).hexdigest()[:24]
    if os.environ.get("GAME_AGENT_AUTO_IMPROVE", "1").lower() in ("0", "false", "off") or (
        root / ".game-agent" / "auto-improve.disabled"
    ).exists():
        raise QualityInputError("学习已关闭或工程已暂停，不记录质量事件")
    categories = _canonical_issues(issues or [])
    if not evidence_id.strip() or delivery < 0 or any(not _CODE.fullmatch(code) for code in categories):
        raise QualityInputError("需要证据编号、非负交付轮次和有效问题类别")
    if categories and event != "rework":
        raise QualityInputError("只有返工可关联问题类别")
    if host and not _CODE.fullmatch(host):
        raise QualityInputError("宿主编号格式错误")
    if direction_round < 0 or (event == "redirect") != (direction_round > 0):
        raise QualityInputError("仅方向纠偏需要从 1 开始的 direction_round")
    _validate_feedback(event, basis, cause, feedback_signal or "")
    if event == "start" and delivery == next_delivery == 1:
        delivery = 0
    if next_delivery and (basis != "explicit" or event not in {"start", "redirect", "intervene", "change", "rework"}
                          or next_delivery != delivery + 1):
        raise QualityInputError("仅真实开工、纠偏、介入、变更或返工同轮交付时传 next_delivery=delivery+1")
    folder = _ledger_folder(root)
    path = folder / f"{project_key(root)}-{task_id}.json"
    if path.resolve() != path:
        raise ValueError("质量台账不可重定向")
    evidence = hashlib.sha256(evidence_id.strip().encode()).hexdigest()[:24]
    with improvement_lock(folder / ".quality.lock") as acquired:
        if not acquired:
            raise QualityInputError("台账正在写入，请用相同证据编号重试")
        events = _load_task(path) if path.is_file() else []
        entry = {"event": event, "delivery": delivery, "issues": categories, "evidence": evidence,
                 "direction_round": direction_round, "basis": basis, "cause": cause}
        if feedback_signal:
            entry["feedback_signal"] = feedback_signal
        pending = [entry]
        if next_delivery:
            pending.append({"event": "delivered", "delivery": next_delivery, "issues": [], "evidence": evidence,
                            "direction_round": 0, "basis": "explicit", "cause": ""})
        before = len(events)
        stamp = datetime.now().astimezone().isoformat()
        for item in pending:
            if _check_transition(events, item):
                events.append({**item, "host": host, "at": stamp})
        changed = len(events) != before
        if changed:
            if next_delivery and [(e["event"], e["evidence"]) for e in events[-2:]] != [
                (event, evidence), ("delivered", evidence)
            ]:
                raise QualityInputError("同轮交付与已有记录不匹配，请核对任务和证据编号")
            atomic_write_text(path, json.dumps(events, ensure_ascii=False, indent=2))
            if _load_task(path) != events:
                raise OSError("台账回读不一致，请核对原证据编号")
    return {"recorded": changed, "duplicate": not changed, "task_id": task_id, "event": event,
            "delivery": delivery, "basis": basis, "issues": categories, "feedback_signal": feedback_signal,
            "events": [item["event"] for item in pending], "state": events[-1]["event"],
            "current_delivery": events[-1]["delivery"]}


def _validate_feedback(event: str, basis: str, cause: str, feedback_signal: str | None) -> None:
    if event == "uncertain" and feedback_signal is not None and feedback_signal not in FEEDBACK_SIGNALS:
        raise QualityInputError(
            "只问原因、规则或用法时不要登记。问句中有明确反馈时按实际事件登记。"
            "仅当用户确实反馈了结果但结论未定，才用原证据重试 uncertain，"
            "传 feedback_signal=partial_result（结果不完整）或 conflicting_results（结果矛盾）。"
        )
    if event != "uncertain" and feedback_signal:
        raise QualityInputError("仅 uncertain 使用 feedback_signal，明确反馈请去掉该字段并用原证据重试")
    if basis != "explicit" and (basis != "inferred" or event not in _DECISIONS):
        raise QualityInputError("仅验收或退回可用 inferred，歧义反馈用 uncertain")
    if cause and (cause not in ("misunderstanding", "execution") or event not in _CORRECTIONS):
        raise QualityInputError("仅纠偏、介入、退回或接管可标明需求误解或执行问题")


def _check_transition(events: list[dict[str, Any]], entry: dict[str, Any]) -> bool:
    event, delivery = entry["event"], entry["delivery"]
    for prior in events:
        if prior["evidence"] != entry["evidence"] or prior["event"] != event:
            continue
        previous_entry = {"basis": "explicit", "cause": "", **prior, "issues": _canonical_issues(prior["issues"])}
        if any(previous_entry.get(key) != value for key, value in entry.items()):
            raise QualityInputError("同一证据的事件内容冲突")
        return False
    history, combined = _feedback_views(events)
    last = history[-1] if history else {}
    state, current = last.get("event"), last.get("delivery", 0)
    working = state in ("start", "redirect", "intervene", "rework", "change")
    if event == "start":
        valid = not events and delivery == 0
    elif event == "redirect":
        previous = sum(item["event"] == "redirect" for item in history)
        if entry["direction_round"] <= previous:
            return False
        valid = working and delivery == current and entry["direction_round"] == previous + 1
    elif event == "intervene":
        valid = working and delivery == current
    elif event == "delivered":
        revised = state == "delivered" and combined[-1]["event"] == "rework"
        valid = delivery == current + 1 and (working or revised)
    elif event in _DECISIONS:
        supplement = state == event == "rework" and entry["basis"] == "explicit"
        valid = delivery == current and (state == "delivered" or supplement)
    else:
        valid = bool(history) and state not in _TERMINAL and delivery == current
    if not valid:
        raise QualityInputError(f"无效的任务状态变化：{state}/{current} → {event}/{delivery}。"
                                "开工 delivery=0，反馈沿用当前版本。同轮交付仅用 next_delivery 指定下一版。")
    return True


def _load_task(path: Path) -> list[dict[str, Any]]:
    if not re.fullmatch(r"[0-9a-f]{24}-[a-z0-9][a-z0-9_-]{0,63}", path.stem):
        raise ValueError("质量台账路径无效")
    events = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(events, list) or not events or events[0]["event"] != "start":
        raise ValueError("缺少任务起点")
    for item in events:
        if item["event"] not in EVENTS or not isinstance(item["delivery"], int):
            raise ValueError("质量事件格式错误")
        # 旧版待确认事件没有依据字段，读取时保留原记录，不为它补造证据。
        _validate_feedback(item["event"], item.get("basis", "explicit"), item.get("cause", ""),
                           item.get("feedback_signal"))
        if not isinstance(item["issues"], list) or not all(_CODE.fullmatch(code) for code in item["issues"]):
            raise ValueError("问题类别格式错误")
        if not re.fullmatch(r"[0-9a-f]{24}", item["evidence"]):
            raise ValueError("缺少证据摘要")
        if item.get("host") and not _CODE.fullmatch(item["host"]):
            raise ValueError("宿主编号格式错误")
    return events


def quality_report(week: str | None = None, project_path: str | None = None) -> dict[str, Any]:
    """按事件发生时间统计，默认上一个完整自然周。"""
    today = date.today()
    anchor = today if week == "current" else today - timedelta(days=7)
    if week and week != "current":
        anchor = date.fromisoformat(week)
    start = anchor - timedelta(days=anchor.weekday())
    folder = _ledger_folder(Path(project_path).resolve() if project_path else None)
    prefix = project_key(project_path) + "-" if project_path else ""
    tasks = {}
    unreadable = 0
    for path in folder.glob(f"{prefix}*.json"):
        try:
            if path.resolve() != path:
                raise ValueError("质量台账不可重定向")
            events = _load_task(path)
            for item in events:
                item["at"] = datetime.fromisoformat(item["at"]).astimezone()
                item["day"] = item["at"].date()
        except (ValueError, OSError, KeyError, TypeError):
            unreadable += 1
            continue
        tasks[path.stem] = events
    report = {
        "history_since": min((events[0]["day"].isoformat() for events in tasks.values()), default=None),
        "unreadable_tasks": unreadable,
        "issue_codes": list(ISSUE_CODES),
        "including_inferred": {},
    }
    for name, monday in (("week", start), ("previous", start - timedelta(days=7))):
        confirmed = {}
        combined = {}
        pending = Counter()
        end = monday + timedelta(days=7)
        for task, history in tasks.items():
            events = [item for item in history if item["day"] < end]
            if not events:
                continue
            confirmed[task], combined[task] = _feedback_views(events)
            if not _is_record(events[-1]):
                pending["uncertain" if _is_record(combined[task][-1]) else "inferred"] += 1
        report[name] = _summarize(confirmed, monday)
        report[name]["pending_inferred"] = pending["inferred"]
        report[name]["pending_uncertain"] = pending["uncertain"]
        report["including_inferred"][name] = _summarize(combined, monday)
    if project_path and week == "current":
        report["open_tasks"] = []
        for key, events in tasks.items():
            last = next(item for item in reversed(events) if _is_record(item))
            if last["event"] in _TERMINAL:
                continue
            entry = {"task_id": key[len(prefix):], "delivery": last["delivery"], "state": last["event"],
                     "direction_round": sum(item["event"] == "redirect" for item in events)}
            if not _is_record(events[-1]):
                _, combined = _feedback_views(events)
                entry["pending_feedback"] = combined[-1]["event"] if not _is_record(combined[-1]) else "uncertain"
            report["open_tasks"].append(entry)
    return report


def _is_record(item: dict[str, Any]) -> bool:
    return item.get("basis", "explicit") == "explicit" and item["event"] != "uncertain"


def _feedback_views(events: list[dict[str, Any]]) -> tuple[list, list]:
    confirmed = [item for item in events if _is_record(item)]
    decided = {item["delivery"] for item in confirmed if item["event"] in _DECISIONS}
    guesses = {}
    for item in events:
        if _is_record(item) or item["delivery"] in decided:
            continue
        guesses.setdefault(item["delivery"], set()).add(item["event"])
    usable = {version for version, kinds in guesses.items() if len(kinds) == 1 and "uncertain" not in kinds}
    combined = [item for item in events if _is_record(item) or item["delivery"] in usable]
    return confirmed, combined


def _count_first(events: list[dict[str, Any]], start: date, counts: Counter[str]) -> None:
    delivered = next((item for item in events if item["event"] == "delivered"), None)
    if not delivered:
        return
    first = next((item for item in events if item["event"] in _DECISIONS), None)
    if delivered["day"] >= start:
        counts["first_deliveries"] += 1
        counts["delivery_decisions"] += bool(first and first["delivery"] == 1)
    if not first or first["day"] < start:
        return
    before = {item["event"] for item in events[:events.index(first)]}
    if "change" in before:
        counts["excluded_changes"] += 1
        return
    if first["delivery"] != 1:
        return
    counts["decided"] += 1
    if first["event"] == "accepted":
        counts["passed"] += 1
        counts["autonomous"] += not before.intersection(_INTERVENTIONS)


def _summarize(tasks: dict[str, list[dict[str, Any]]], start: date) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    occurrences = []
    resolved = {}
    for task, events in tasks.items():
        project = task.split("-", 1)[0]
        week = [item for item in events if item["day"] >= start]
        activity = Counter(item["event"] for item in week)
        counts["started"] += events[0]["day"] >= start
        if activity and len({item["host"] for item in events if item.get("host")}) > 1:
            counts["cross_host_tasks"] += 1
        counts["changed_tasks"] += bool(activity["change"])
        counts["active_tasks"] += bool(activity["start"] or activity["delivered"] or activity["redirect"])
        counts["direction_rounds"] += activity["redirect"]
        counts["redirected_tasks"] += bool(activity["redirect"])
        counts["work_tasks"] += bool(activity.keys() & (_CORRECTIONS | {"start", "delivered"}))
        counts["intervened_tasks"] += bool(activity.keys() & _INTERVENTIONS)
        counts["misunderstood_tasks"] += any(item.get("cause") == "misunderstanding" for item in week)
        counts["unclear_cause_tasks"] += any(item["event"] in _CORRECTIONS and not item.get("cause") for item in week)
        last = next(item for item in reversed(events) if item["event"] not in ("redirect", "intervene"))
        if last["event"] in _TERMINAL:
            counts[last["event"]] += last["day"] >= start
        elif last["event"] == "delivered":
            counts["pending"] += 1
        elif last["event"] == "rework":
            counts["pending_fix"] += 1
        else:
            counts["not_delivered"] += 1
        _count_first(events, start, counts)

        rounds = {}
        classified = set()
        categories = {}
        for item in events:
            if item["event"] != "rework":
                continue
            rounds.setdefault(item["delivery"], item)
            if item["issues"]:
                classified.add(item["delivery"])
            for code in _canonical_issues(item["issues"]):
                categories.setdefault(code, item)
        weekly = [item for item in rounds.values() if item["day"] >= start]
        counts["rework_rounds"] += len(weekly)
        counts["reworked_tasks"] += bool(weekly)
        counts["uncategorized_rounds"] += sum(item["delivery"] not in classified for item in weekly)
        for code, item in categories.items():
            key = (project, code)
            if item["day"] >= start:
                occurrences.append((key, item["at"]))
            if last["event"] == "accepted":
                resolved[key] = min(resolved.get(key, last["at"]), last["at"])

    recurring = Counter(code for (project, code), when in occurrences
                        if (project, code) in resolved and resolved[project, code] < when)
    repeated = sum(recurring.values())
    return {
        "from": start.isoformat(), "through": (start + timedelta(days=6)).isoformat(),
        "first_passed": counts["passed"], "first_decided": counts["decided"],
        "first_pass_rate": counts["passed"] / counts["decided"] if counts["decided"] else None,
        "autonomous_first_passed": counts["autonomous"],
        "autonomous_first_pass_rate": counts["autonomous"] / counts["decided"] if counts["decided"] else None,
        "misunderstanding_rate": counts["misunderstood_tasks"] / counts["work_tasks"] if counts["work_tasks"] else None,
        "intervention_rate": counts["intervened_tasks"] / counts["work_tasks"] if counts["work_tasks"] else None,
        "acceptance_coverage": counts["delivery_decisions"] / counts["first_deliveries"] if counts["first_deliveries"] else None,
        "direction_rate": counts["redirected_tasks"] / counts["active_tasks"] if counts["active_tasks"] else None,
        "recurrences": repeated, "classified_issues": len(occurrences),
        "recurrence_rate": repeated / len(occurrences) if occurrences else None,
        "issue_counts": dict(Counter(key[1] for key, _ in occurrences)),
        "recurring_issues": dict(recurring),
        **{key: counts[key] for key in ("work_tasks", "misunderstood_tasks", "intervened_tasks", "unclear_cause_tasks",
            "first_deliveries", "delivery_decisions", "started", "active_tasks", "cross_host_tasks", "direction_rounds", "redirected_tasks",
            "rework_rounds", "reworked_tasks", "accepted",
            "pending", "pending_fix", "not_delivered", "abandoned", "takeover", "excluded_changes", "changed_tasks",
            "uncategorized_rounds")},
    }
