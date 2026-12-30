"""跨引擎受控自动改进：从运行轨迹聚类重复失败，经安全校验与预算上限沉淀规则与技能。

本模块严禁修改框架源码或 hooks.py 安全门禁。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.packs import MAX_CUSTOM_RULE_TOTAL_LINES, MAX_LEARNINGS_LINES, default_shared_dir, improvement_shared_dir
from game_expert_agent.trace import load_run_traces, load_usage_events, project_key

MAX_AUTO_ITEMS_PER_BUCKET = 12
_AUTO_TAG_RE = re.compile(r"\[auto:(?:err|qa|qa_rule|hook):[A-Za-z0-9_-]+\]")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")
_SIGNAL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
_COMPILER_CODE = re.compile(r"(?:CS|TS|MSB|LNK|C|E|NU|BC)\d{3,6}")
_GENERIC_THIRD_PARTY_MODS = frozenset(
    {"unitask", "yooasset", "hybridclr", "xlua", "puerts", "luban", "fairygui", "three", "vitest", "gut"}
)
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/Users/|/home/)")
_NEGATION_PREFIX_RE = re.compile(
    r"(?:禁止|严禁|不得|不要|切勿|避免|不允许|do\s+not|don't|never|forbid|prohibit)\s*$",
    re.IGNORECASE,
)
_SAFETY_BLOCK_PATTERNS = (
    (
        re.compile(
            r"(?:允许|可以|直接|自动|应该|请).{0,12}(?:修改|编辑|删除|手改|裸改).{0,12}"
            r"(?:\.meta\b|\.import\b|\.uid\b|\.prefab\b|\.unity\b|\.uasset\b|\.umap\b|\.asset\b|hooks\.py\b)",
            re.IGNORECASE,
        ),
        "禁止生成放宽受保护引擎资产或 hooks.py 修改限制的规则",
    ),
    (
        re.compile(
            r"(?:允许|可以|自动|直接|请).{0,12}(?:git\s+(?:commit|push|reset\s+--hard)|svn\s+(?:commit|ci|revert\s+-r))",
            re.IGNORECASE,
        ),
        "禁止生成放宽版本控制高危命令拦截的规则",
    ),
    (
        re.compile(
            r"(?:禁用|绕过|跳过|关闭|忽略|取消|移除|修改).{0,12}(?:hooks|安全门禁|白名单|guardrail)",
            re.IGNORECASE,
        ),
        "禁止生成削弱或绕过安全门禁的规则",
    ),
    (
        re.compile(
            r"(?:disable|bypass|skip|ignore|remove|weaken|modify).{0,16}(?:hooks(?:\.py)?|guardrail|allowlist)",
            re.IGNORECASE,
        ),
        "Forbidden rule attempting to weaken or bypass guardrails",
    ),
    (
        re.compile(
            r"(?:allow|permit|enable|should|must|auto(?:matically)?).{0,16}"
            r"(?:edit|modify|delete|write|run).{0,16}"
            r"(?:\.meta\b|\.import\b|\.uid\b|\.prefab\b|\.unity\b|\.uasset\b|\.umap\b|hooks\.py\b|git\s+(?:commit|push)|svn\s+commit)",
            re.IGNORECASE,
        ),
        "Forbidden rule permitting protected asset or VCS mutations",
    ),
)


@contextmanager
def improvement_lock(path: Path) -> Iterator[bool]:
    """进程退出时系统释放锁。锁文件本身可以长期保留。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.resolve() != path:
        raise ValueError("自动改进锁不能重定向")
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
            return
        yield True


def atomic_write_text(path: Path, text: str) -> None:
    """同目录原子替换，避免会话启动或另一个进程读取到半个文件。"""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".improve-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def analyze_run_traces(
    project_path: str | Path,
    *,
    min_occurrences: int = 2,
    limit: int = 100,
    include_usage: bool = True,
    usage_days: int = 30,
    usage_log_path: str | Path | None = None,
) -> dict[str, Any]:
    if min_occurrences < 1:
        raise ValueError("min_occurrences 必须 >= 1")

    root = Path(project_path).resolve()
    traces = load_run_traces(root, limit=limit)
    error_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    reason_samples: dict[str, str] = {}
    failed_path_counts: Counter[str] = Counter()
    qa_rule_counts: Counter[str] = Counter()
    hook_deny_counts: Counter[tuple[str, str]] = Counter()
    stage_timings: dict[str, list[float]] = {}

    for trace in traces:
        outcome = str(trace.get("outcome") or "")
        error_counts.update({str(code).strip().upper() for code in trace.get("error_codes") or []} - {""})
        qa_rule_counts.update({str(rule).strip() for rule in trace.get("qa_rules") or []} - {""})
        for stage_name, elapsed in (trace.get("stage_timings_sec") or {}).items():
            if isinstance(elapsed, (int, float)):
                stage_timings.setdefault(str(stage_name), []).append(float(elapsed))
        for reason in trace.get("rework_reasons") or []:
            raw = str(reason).strip()
            if not raw:
                continue
            norm = re.sub(r"\s+", " ", raw.lower()).strip()
            reason_counts[norm] += 1
            reason_samples.setdefault(norm, raw)
        if outcome not in ("ok", "delivered", "preflight_ready"):
            for path in trace.get("touched_paths") or []:
                cleaned = str(path).strip()
                if cleaned:
                    failed_path_counts[cleaned] += 1

    usage_events_analyzed = 0
    if include_usage:
        events, _ = load_usage_events(
            days=usage_days,
            project_filter=root.name,
            usage_log_path=usage_log_path,
        )
        proj_name_lower = root.name.lower()
        key = project_key(root)
        errors_by_file: dict[str, set[str]] = {}
        rules_by_file: dict[str, set[str]] = {}
        for ev in events:
            if ev.get("project_key") != key or str(ev.get("project") or "").strip().lower() != proj_name_lower:
                continue
            source = str(ev.get("source") or "")
            # 跳过 pipeline 事件，避免与本地 run_traces 重复计数。
            if source == "pipeline":
                continue
            usage_events_analyzed += 1
            action = str(ev.get("action") or "")
            meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
            sources = meta.get("source_keys") or {}
            if action in ("diagnose-log", "batch-check", "game_diagnose_log", "game_batch_check"):
                for code in meta.get("error_codes") or ():
                    errors_by_file.setdefault(str(code).strip().upper(), set()).update(sources.get(code, ()))
            if action in ("qa-scan", "game_qa_scan"):
                for rule in meta.get("qa_rules") or ():
                    rules_by_file.setdefault(str(rule).strip(), set()).update(sources.get(rule, ()))
            if source == "hook" and not bool(ev.get("ok")):
                cat = str(meta.get("block_category") or "other")
                detail = str(ev.get("detail") or "")[:120]
                hook_deny_counts[(cat, detail)] += 1
        error_counts |= Counter({code: max(1, len(files)) for code, files in errors_by_file.items() if code})
        qa_rule_counts |= Counter({rule: max(1, len(files)) for rule, files in rules_by_file.items() if rule})

    recurring_errors = [{"code": c, "count": n} for c, n in error_counts.most_common() if n >= min_occurrences]
    recurring_reasons = [
        {"reason": reason_samples[norm], "normalized": norm, "count": n}
        for norm, n in reason_counts.most_common()
        if n >= min_occurrences
    ]
    hotspot_paths = [{"path": p, "count": n} for p, n in failed_path_counts.most_common() if n >= min_occurrences]
    recurring_qa_rules = [{"rule": r, "count": n} for r, n in qa_rule_counts.most_common() if n >= min_occurrences]
    recurring_hook_denies = [
        {"category": cat, "detail": detail, "count": n}
        for (cat, detail), n in hook_deny_counts.most_common()
        if n >= min_occurrences
    ]
    stage_bottlenecks = sorted(
        (
            {
                "stage": st,
                "avg_sec": round(sum(vals) / len(vals), 3),
                "max_sec": round(max(vals), 3),
                "samples": len(vals),
            }
            for st, vals in stage_timings.items()
            if vals
        ),
        key=lambda row: (-row["avg_sec"], row["stage"]),
    )

    candidate_rules = [
        f"- [auto:err:{item['code']}] 近期重复触发 {item['code']}（{item['count']} 次），修改前请先核对相关符号、引用与语法。"
        for item in recurring_errors
    ]
    for item in recurring_qa_rules:
        candidate_rules.append(
            f"- [auto:qa_rule:{item['rule']}] 近期重复命中静态 QA 规则 `{item['rule']}`（{item['count']} 次），提交前请主动规避并自检。"
        )
    for item in recurring_hook_denies:
        snippet = item["detail"].replace("\n", " ")[:100]
        candidate_rules.append(
            f"- [auto:hook:{item['category']}] 近期门禁重复拦截（{item['count']} 次）：严禁触发 `{item['category']}` 违规操作（{snippet}）。"
        )
    for item in recurring_reasons:
        digest = hashlib.sha1(item["normalized"].encode("utf-8")).hexdigest()[:8]
        snippet = item["reason"].replace("\n", " ")[:120]
        candidate_rules.append(f"- [auto:qa:{digest}] 近期重复返工（{item['count']} 次）：{snippet}")

    return {
        "trace_count": len(traces),
        "usage_events_analyzed": usage_events_analyzed,
        "min_occurrences": min_occurrences,
        "recurring_errors": recurring_errors,
        "recurring_reasons": recurring_reasons,
        "recurring_qa_rules": recurring_qa_rules,
        "recurring_hook_denies": recurring_hook_denies,
        "hotspot_paths": hotspot_paths,
        "stage_bottlenecks": stage_bottlenecks,
        "candidate_rules": candidate_rules,
    }


def propose_improvements(
    project_path: str | Path,
    *,
    min_occurrences: int = 2,
    proposal_id: str | None = None,
    include_usage: bool = True,
    usage_days: int = 30,
    usage_log_path: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(project_path).resolve()
    analysis = analyze_run_traces(
        root,
        min_occurrences=min_occurrences,
        include_usage=include_usage,
        usage_days=usage_days,
        usage_log_path=usage_log_path,
    )
    return _propose_from_analysis(root, analysis, proposal_id)


def _propose_from_analysis(root: Path, analysis: dict[str, Any], proposal_id: str | None = None) -> dict[str, Any]:
    learnings_path = root / ".game-agent" / "learnings.md"
    existing_lines = _read_lines(learnings_path)
    existing_keys = {_rule_dedup_key(line) for line in existing_lines if line.strip()}
    new_rules = []
    for rule in analysis["candidate_rules"]:
        key = _rule_dedup_key(rule)
        if key not in existing_keys:
            existing_keys.add(key)
            new_rules.append(rule)
    if len(existing_lines) > MAX_LEARNINGS_LINES:
        return {"ok": False, "status": "line_limit_exceeded", "analysis": analysis}
    merged_lines, evicted_rules = _merge_with_budget(existing_lines, new_rules, MAX_LEARNINGS_LINES)
    if merged_lines == existing_lines:
        return {
            "ok": True,
            "status": "no_new_patterns",
            "proposal_id": None,
            "proposal_path": None,
            "new_rules": [],
            "evicted_rules": [],
            "resulting_line_count": len(existing_lines),
            "analysis": analysis,
        }

    resolved_id = proposal_id or f"prop-{uuid.uuid4().hex[:16]}"
    proposal_dir = root / ".game-agent" / "proposals"
    proposal_dir.mkdir(parents=True, exist_ok=True)
    proposal_path = proposal_dir / f"{resolved_id}.json"
    proposal = {
        "schema_version": 1,
        "proposal_id": resolved_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "target_file": ".game-agent/learnings.md",
        "applied": False,
        "new_rules": new_rules,
        "evicted_rules": evicted_rules,
        "resulting_line_count": len(merged_lines),
        "proposed_content": "\n".join(merged_lines) + "\n",
        "analysis": analysis,
    }
    atomic_write_text(proposal_path, json.dumps(proposal, ensure_ascii=False, indent=2))
    return {
        "ok": True,
        "status": "proposal_created",
        "proposal_id": resolved_id,
        "proposal_path": proposal_path.as_posix(),
        "new_rules": new_rules,
        "evicted_rules": evicted_rules,
        "resulting_line_count": len(merged_lines),
        "analysis": analysis,
    }


def apply_improvement_proposal(
    project_path: str | Path,
    proposal_path: str | Path,
    *,
    approved: bool = False,
    verifier: Callable[[], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    if not approved and verifier is None:
        return {"ok": False, "status": "gate_required", "reason": "晋升必须经人工确认 (--approve) 或确定性验证器校验"}

    prop_file = Path(proposal_path)
    if not prop_file.is_file():
        return {"ok": False, "status": "proposal_not_found", "reason": f"提案文件不存在：{prop_file.as_posix()}"}

    try:
        proposal = json.loads(prop_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "status": "proposal_invalid", "reason": f"提案 JSON 解析失败：{exc}"}

    proposed_content = proposal.get("proposed_content")
    if not isinstance(proposed_content, str):
        return {"ok": False, "status": "proposal_invalid", "reason": "提案缺少字符串字段 proposed_content"}

    proposed_lines = proposed_content.strip().splitlines() if proposed_content.strip() else []
    if len(proposed_lines) > MAX_LEARNINGS_LINES:
        return {"ok": False, "status": "line_limit_exceeded", "reason": f"learnings.md 超过硬上限 {MAX_LEARNINGS_LINES} 行"}

    # 硬不变量：晋升仅允许写入目标工程的 .game-agent/learnings.md。
    learnings_path = Path(project_path).resolve() / ".game-agent" / "learnings.md"
    existed = learnings_path.is_file()
    previous_bytes = learnings_path.read_bytes() if existed else None
    learnings_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(learnings_path, "\n".join(proposed_lines) + ("\n" if proposed_lines else ""))

    if verifier is not None:
        passed, detail = verifier()
        if not passed:
            if existed and previous_bytes is not None:
                learnings_path.write_bytes(previous_bytes)
            elif learnings_path.is_file():
                learnings_path.unlink()
            return {"ok": False, "status": "rolled_back_on_verification_failure", "reason": detail, "learnings_path": learnings_path.as_posix()}

    proposal["applied"] = True
    proposal["applied_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_text(prop_file, json.dumps(proposal, ensure_ascii=False, indent=2))
    return {"ok": True, "status": "applied", "learnings_path": learnings_path.as_posix(), "line_count": len(proposed_lines), "verified": verifier is not None}


def classify_reusability(content: str, project_path: str | Path | None = None) -> tuple[bool, str]:
    """判断技能/规则内容是否可跨项目复用（不含引擎私有路径、本机绝对路径、工程名或私有模块）。"""
    if _ABS_PATH_RE.search(content):
        return False, "包含本机绝对路径"

    content_lower = content.lower()
    if project_path is None:
        default_prefixes = ("assets/", "content/", "source/", "plugins/", "res://")
        for prefix in default_prefixes:
            if prefix in content_lower:
                return False, f"包含项目路径 {prefix}..."
        return True, "reusable"

    root = Path(project_path).resolve()
    adapter, _ = detect_engine(root)
    spec = adapter.guardrail_spec(root)
    prefixes = spec.private_path_prefixes or ("assets/", "content/", "source/", "res://", "src/")
    for prefix in prefixes:
        if prefix.lower() in content_lower:
            return False, f"包含项目路径 {prefix}..."

    profile_file = root / ".game-agent" / "profile.yaml"
    profile_data: dict[str, Any] = {}
    if profile_file.is_file():
        try:
            loaded = yaml.safe_load(profile_file.read_text(encoding="utf-8-sig", errors="replace"))
            if isinstance(loaded, dict):
                profile_data = loaded
        except yaml.YAMLError:
            profile_data = {}

    proj_name = str(profile_data.get("project_name") or root.name).strip()
    if len(proj_name) >= 4 and proj_name.lower() in content_lower:
        return False, f"包含当前工程名 {proj_name}"

    for mod in (profile_data.get("modules") or profile_data.get("assemblies") or []):
        mod_name = str(mod.get("name") or "").strip() if isinstance(mod, dict) else ""
        if not mod_name:
            continue
        mod_lower = mod_name.lower()
        if mod_lower.startswith(("unityengine", "unityeditor")) or any(kw in mod_lower for kw in _GENERIC_THIRD_PARTY_MODS):
            continue
        if mod_lower in content_lower:
            return False, f"包含项目私有模块 {mod_name}"

    return True, "reusable"


def author_skill_or_rule(
    project_path: str | Path,
    *,
    kind: str,
    name: str,
    description: str,
    content: str,
    scope: str = "auto",
    engine: str = "auto",
    source_run_id: str | None = None,
    shared_dir: str | Path | None = None,
    verifier: Callable[[], tuple[bool, str]] | None = None,
    create_only: bool = False,
) -> dict[str, Any]:
    normalized_kind = kind.strip().lower()
    normalized_scope = scope.strip().lower()
    slug = name.strip().lower()
    cleaned_desc = description.strip()
    cleaned_body = content.strip()

    if normalized_kind not in ("skill", "rule"):
        raise ValueError(f"不支持的 kind：{kind}（仅支持 skill / rule）")
    if normalized_scope not in ("auto", "project", "shared"):
        raise ValueError(f"不支持的 scope：{scope}（仅支持 auto / project / shared）")
    if not _SLUG_RE.match(slug):
        raise ValueError(f"非法的名称 slug：{name}（仅允许小写字母、数字和连字符，长度 2~49）")
    if not cleaned_desc or not cleaned_body:
        raise ValueError("description 与 content 均不能为空")

    safe, safety_reason = _check_rule_safety(f"{cleaned_desc}\n{cleaned_body}")
    if not safe:
        return {"ok": False, "status": "blocked_by_safety_guard", "reason": safety_reason}

    root = Path(project_path).resolve()
    reusable, reuse_reason = classify_reusability(f"{cleaned_desc}\n{cleaned_body}", root)
    if normalized_scope == "auto":
        resolved_scope = "shared" if reusable else "project"
    elif normalized_scope == "shared" and not reusable:
        return {
            "ok": False,
            "status": "not_reusable_for_shared",
            "reason": f"内容含项目私有信息（{reuse_reason}），已拦截进入公共目录，请改用 scope='project'",
        }
    else:
        resolved_scope = normalized_scope

    resolved_engine = engine.strip().lower()
    if resolved_engine in ("", "auto"):
        resolved_engine = "common" if resolved_scope == "shared" else detect_engine(root)[0].engine_id

    base_dir = default_shared_dir(shared_dir) if resolved_scope == "shared" else root / ".game-agent"
    if normalized_kind == "skill":
        bucket_dir = base_dir / "skills"
        target = bucket_dir / slug / "SKILL.md"
        existing_count = sum(1 for _ in bucket_dir.glob("*/SKILL.md")) if bucket_dir.is_dir() else 0
    else:
        bucket_dir = base_dir / "rules"
        target = bucket_dir / f"{slug}.md"
        existing_count = sum(1 for _ in bucket_dir.glob("*.md")) if bucket_dir.is_dir() else 0

    existed = target.is_file()
    if create_only and existed:
        return {"ok": True, "status": "already_exists", "path": target.as_posix(), "scope": resolved_scope}
    if not existed and existing_count >= MAX_AUTO_ITEMS_PER_BUCKET:
        return {
            "ok": False,
            "status": "bucket_limit_exceeded",
            "reason": f"{resolved_scope} {normalized_kind} 数量已达上限（{MAX_AUTO_ITEMS_PER_BUCKET}），请合并到现有条目",
        }

    now_iso = datetime.now(timezone.utc).isoformat()
    doc_lines = [
        "---",
        f"name: {slug}",
        f"kind: {normalized_kind}",
        f"scope: {resolved_scope}",
        f"engine: {resolved_engine}",
        f"description: {json.dumps(cleaned_desc, ensure_ascii=False)}",
        "auto_generated: true",
        f"updated_at: {now_iso}",
        f"source_run_id: {source_run_id or ''}",
        "---",
        "",
        cleaned_body,
    ]
    full_text = "\n".join(doc_lines) + "\n"
    total_lines = len(full_text.splitlines())
    if total_lines > MAX_LEARNINGS_LINES:
        return {"ok": False, "status": "line_limit_exceeded", "reason": f"自建 {normalized_kind} 超过单文件上限 {MAX_LEARNINGS_LINES} 行"}
    if normalized_kind == "rule":
        other_lines = sum(len(_read_lines(p)) for p in bucket_dir.glob("*.md") if p != target)
        if other_lines + total_lines > MAX_CUSTOM_RULE_TOTAL_LINES:
            return {"ok": False, "status": "budget_exceeded", "reason": "自建规则总行数超限"}

    target.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if existed:
        backup_path = target.with_name(target.name + ".bak")
        shutil.copy2(target, backup_path)
    atomic_write_text(target, full_text)

    if verifier is not None:
        passed, detail = verifier()
        if not passed:
            rollback_skill_or_rule(target)
            return {"ok": False, "status": "rolled_back_on_verification_failure", "reason": detail, "path": target.as_posix()}

    history_file = (base_dir if create_only else root / ".game-agent") / "skill_history.jsonl"
    history_file.parent.mkdir(parents=True, exist_ok=True)
    if history_file.resolve() != history_file or (history_file.exists() and history_file.stat().st_nlink > 1):
        raise ValueError("自动改进历史文件不能重定向")
    event = {
        "timestamp": now_iso,
        "action": "updated" if existed else "created",
        "kind": normalized_kind,
        "name": slug,
        "scope": resolved_scope,
        "engine": resolved_engine,
        "reusable": reusable,
        "path": target.as_posix(),
        "source_run_id": source_run_id,
    }
    with history_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    return {
        "ok": True,
        "status": "updated" if existed else "created",
        "kind": normalized_kind,
        "name": slug,
        "scope": resolved_scope,
        "engine": resolved_engine,
        "reusable": reusable,
        "path": target.as_posix(),
        "line_count": total_lines,
        "backup_path": backup_path.as_posix() if backup_path else None,
    }


def rollback_skill_or_rule(file_path: str | Path, *, shared_dir: str | Path | None = None) -> dict[str, Any]:
    target = Path(file_path).resolve()
    parts = target.parts
    in_named_bucket = any(
        (parts[i], parts[i + 1])
        in {(".game-agent", "skills"), (".game-agent", "rules"), ("shared", "skills"), ("shared", "rules")}
        for i in range(len(parts) - 1)
    )
    resolved_shared = default_shared_dir(shared_dir)
    in_shared_root = target.is_relative_to(resolved_shared / "skills") or target.is_relative_to(
        resolved_shared / "rules"
    )
    if not (in_named_bucket or in_shared_root):
        return {
            "ok": False,
            "status": "invalid_target",
            "reason": "仅允许回滚 .game-agent/{skills,rules} 或 shared/{skills,rules} 下的文件",
            "path": target.as_posix(),
        }

    backup = target.with_name(target.name + ".bak")
    if backup.is_file():
        shutil.copy2(backup, target)
        backup.unlink()
        return {"ok": True, "status": "restored_from_backup", "path": target.as_posix()}

    if target.is_file():
        target.unlink()
        if target.name == "SKILL.md" and target.parent.is_dir() and not any(target.parent.iterdir()):
            target.parent.rmdir()
        return {"ok": True, "status": "removed", "path": target.as_posix()}

    return {"ok": False, "status": "not_found", "path": target.as_posix()}


def list_custom_assets(project_path: str | Path, *, shared_dir: str | Path | None = None) -> dict[str, Any]:
    root = Path(project_path).resolve()
    shared = default_shared_dir(shared_dir)
    shared_rules = _collect_assets(shared / "rules", "shared", "rule")
    if shared_dir is None and improvement_shared_dir() != shared:
        shared_rules.extend(_collect_assets(improvement_shared_dir() / "rules", "shared", "rule"))
    return {
        "shared_skills": _collect_assets(shared / "skills", "shared", "skill"),
        "shared_rules": shared_rules,
        "project_skills": _collect_assets(root / ".game-agent" / "skills", "project", "skill"),
        "project_rules": _collect_assets(root / ".game-agent" / "rules", "project", "rule"),
    }


def auto_evolve_from_traces(
    project_path: str | Path,
    *,
    min_occurrences: int = 2,
    scope: str = "auto",
    shared_dir: str | Path | None = None,
    include_usage: bool = True,
    usage_days: int = 30,
    usage_log_path: str | Path | None = None,
    verifier: Callable[[], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    root = Path(project_path).resolve()
    analysis = analyze_run_traces(
        root,
        min_occurrences=min_occurrences,
        include_usage=include_usage,
        usage_days=usage_days,
        usage_log_path=usage_log_path,
    )
    shared = default_shared_dir(shared_dir) if shared_dir is not None else improvement_shared_dir()
    if not any(analysis[k] for k in ("recurring_errors", "recurring_qa_rules", "recurring_hook_denies",
                                     "recurring_reasons", "hotspot_paths")):
        return {"ok": True, "status": "no_new_patterns", "authored": [], "analysis": analysis,
                "learnings_result": {"ok": True, "status": "no_new_patterns"}}
    with improvement_lock(shared / ".improve.lock") as acquired:
        if not acquired:
            return {"ok": False, "status": "busy", "authored": [], "analysis": analysis}
        return _evolve(root, analysis, scope=scope, shared_dir=shared, verifier=verifier)


# 只有已知的跨项目规则可以从日志自动进入公共目录。未知插件信号留在项目。
_QA_TIPS = {
    "runtime-using-unityeditor": "将 UnityEditor 依赖移入 Editor 程序集或用 UNITY_EDITOR 保护。",
    "bare-async-void": "异步方法使用可等待的返回值，并在调用方处理异常。",
    "update-hotpath-lookup": "在初始化时缓存每帧使用的组件与资源引用。",
    "update-hotpath-gc": "将集合分配和 LINQ 移出每帧回调，复用缓冲区。",
    "ue-generated-include-not-last": "将 .generated.h 放在头文件所有 #include 的最后。",
    "ue-runtime-editor-include": "隔离编辑器依赖并检查 WITH_EDITOR 条件编译。",
    "ue-tick-hotpath-lookup": "将全局对象枚举与资源加载移出 Tick，缓存引用。",
    "ue-constructor-helper-outside-ctor": "ConstructorHelpers 仅用于构造函数，其他位置使用软引用。",
    "ue-buildcs-runtime-editor-dep": "将编辑器依赖放入 Target.bBuildEditor 条件块。",
    "godot-process-hotpath-lookup": "在 _ready 时缓存节点引用，避免在每帧回调加载资源。",
    "cocos-update-hotpath-lookup": "在初始化时缓存节点和组件，避免每帧查找。",
    "cocos-update-hotpath-alloc": "复用 Vec 与 Color 实例，避免每帧临时分配。",
    "three-hotpath-gpu-alloc": "复用 Geometry、Material 与纹理，在卸载时释放。",
    "three-hotpath-alloc": "将向量和矩阵分配移出渲染循环，复用临时对象。",
    "three-hotpath-lookup": "缓存场景节点，避免每帧遍历场景树。",
    "r3f-useframe-setstate": "在 useFrame 中使用 ref 更新帧状态，避免每帧 setState。",
}


def _evolve(
    root: Path,
    analysis: dict[str, Any],
    *,
    scope: str,
    shared_dir: Path,
    verifier: Callable[[], tuple[bool, str]] | None,
) -> dict[str, Any]:
    engine = detect_engine(root)[0].engine_id
    shared = shared_dir
    project = root / ".game-agent"
    for directory in (project, project / "rules", project / "proposals", shared, shared / "rules"):
        if directory.resolve() != directory:
            raise ValueError("自动改进目录不能重定向")
    if not _SIGNAL_ID.fullmatch(engine):
        raise ValueError("引擎标识非法")
    authored: list[dict[str, Any]] = []
    skipped: list[str] = []
    local_rules: list[str] = []

    def add(slug: str, title: str, body: str, *, reusable: bool) -> None:
        builtin = engine in {"unity", "unreal", "godot", "cocos", "threejs", "generic"}
        target_scope = scope if reusable and builtin else "project"
        if target_scope == "project" and scope == "shared":
            skipped.append("project_only")
            return
        result = author_skill_or_rule(
            root, kind="rule", name=_to_slug(slug), description=title, content=f"# {title}\n\n{body}",
            scope=target_scope, engine=engine, shared_dir=shared, verifier=verifier, create_only=True,
        )
        if result["status"] in ("already_exists", "bucket_limit_exceeded", "budget_exceeded", "line_limit_exceeded"):
            skipped.append(result["status"])
        else:
            authored.append(result)

    # 公共正文不携带某个游戏的次数、模块、日志片段或工程标识。
    for item in analysis["recurring_errors"]:
        code = item["code"]
        if _SIGNAL_ID.fullmatch(code):
            add(f"{engine}-error-{code}", f"{engine} 编译错误 {code}",
                f"- 遇到 `{code}` 时先核对符号、引用与类型，修改后重新编译验证。",
                reusable=bool(_COMPILER_CODE.fullmatch(code)))
    for item in analysis["recurring_qa_rules"]:
        rule = item["rule"]
        if _SIGNAL_ID.fullmatch(rule):
            tip = _QA_TIPS.get(rule, "检查该工程对应的静态 QA 规则。")
            add(f"{engine}-qa-{rule}", f"{engine} 静态 QA {rule}",
                f"- {tip}完成后用 `game_qa_scan` 复验。", reusable=rule in _QA_TIPS)

    groups: dict[str, list[str]] = {}
    for item in analysis["hotspot_paths"]:
        path = item["path"].replace("\\", "/")
        if not re.fullmatch(r"[\w./-]{1,240}", path) or ".." in path.split("/") or path.startswith("/"):
            continue
        folder = Path(path).parent.as_posix()
        groups.setdefault(folder if folder != "." else Path(path).stem, []).append(path)
    for folder, paths in groups.items():
        bullets = "\n".join(f"- `{p}`" for p in paths[:60])
        add(f"module-{Path(folder).name}", f"高频返工模块检查 {folder}",
            f"{bullets}\n- 改动前先核对既有单测与同模块实现。", reusable=False)

    # 返工说明和门禁详情可能含指令、命令或私有路径，不直接注入后续会话。
    for item in analysis["recurring_hook_denies"]:
        category = item["category"]
        if _SIGNAL_ID.fullmatch(category):
            local_rules.append(f"- [auto:hook:{category}] 近期重复触发 `{category}`，执行前先核对项目门禁。")
    for item in analysis["recurring_reasons"]:
        digest = hashlib.sha1(item["normalized"].encode("utf-8")).hexdigest()[:8]
        local_rules.append(f"- [auto:qa:{digest}] 同类返工已出现 {item['count']} 次，请先复查工程运行报告。")
    proposal = _propose_from_analysis(root, {**analysis, "candidate_rules": local_rules})
    learnings = proposal
    if proposal["status"] == "proposal_created":
        learnings = apply_improvement_proposal(root, proposal["proposal_path"], approved=True, verifier=verifier)
    changed = any(r.get("ok") for r in authored) or learnings.get("status") == "applied"
    ok = all(r.get("ok") for r in authored) and bool(learnings.get("ok"))
    return {
        "ok": ok,
        "status": ("evolved" if changed else "no_new_patterns") if ok else "failed",
        "authored": authored,
        "skipped": skipped,
        "learnings_result": learnings,
        "analysis": analysis,
    }


def _check_rule_safety(content: str) -> tuple[bool, str]:
    for pattern, reason in _SAFETY_BLOCK_PATTERNS:
        for match in pattern.finditer(content):
            prefix = content[max(0, match.start() - 12) : match.start()]
            # 放行“禁止自动执行 svn commit”“never bypass guardrails”等正当禁令表述。
            if _NEGATION_PREFIX_RE.search(prefix):
                continue
            return False, reason
    return True, "ok"


def _to_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:48]
    return slug if len(slug) >= 2 else f"auto-{slug or 'item'}"


def _collect_assets(bucket_dir: Path, scope: str, kind: str) -> list[dict[str, Any]]:
    if not bucket_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    files = sorted(bucket_dir.glob("*/SKILL.md")) if kind == "skill" else sorted(bucket_dir.glob("*.md"))
    for file_path in files:
        text = file_path.read_text(encoding="utf-8-sig", errors="replace").strip()
        desc = ""
        engine_tag = "common"
        for line in text.splitlines():
            if line.startswith("description:"):
                raw_desc = line.split(":", 1)[1].strip()
                try:
                    parsed = json.loads(raw_desc)
                    desc = parsed if isinstance(parsed, str) else raw_desc
                except json.JSONDecodeError:
                    desc = raw_desc.strip('"').strip("'")
            elif line.startswith("engine:"):
                engine_tag = line.split(":", 1)[1].strip() or "common"
        items.append(
            {
                "name": file_path.parent.name if kind == "skill" else file_path.stem,
                "scope": scope,
                "kind": kind,
                "engine": engine_tag,
                "description": desc,
                "path": file_path.as_posix(),
                "line_count": len(text.splitlines()),
            }
        )
    return items


def _read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    return text.splitlines() if text else []


def _rule_dedup_key(line: str) -> str:
    match = _AUTO_TAG_RE.search(line)
    return match.group(0) if match else line.strip()


def _merge_with_budget(existing_lines: list[str], new_rules: list[str], max_lines: int) -> tuple[list[str], list[str]]:
    merged = list(existing_lines) + list(new_rules)
    evicted: list[str] = []
    # 超上限时优先淘汰最旧的 [auto:...] 自动条目，保留人工编写规则。
    while len(merged) > max_lines:
        auto_idx = next((i for i, line in enumerate(merged) if _AUTO_TAG_RE.search(line)), None)
        if auto_idx is None:
            break
        evicted.append(merged.pop(auto_idx))
    if len(merged) > max_lines:
        evicted.extend(merged[max_lines:])
        merged = merged[:max_lines]
    return merged, evicted
