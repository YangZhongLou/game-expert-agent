"""项目级多 Agent 工作室角色库发现、写集冲突检测与分级审美签字判定。"""

from __future__ import annotations

import logging
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

import yaml

from game_expert_agent.packs import default_shared_dir

STUDIOS_MANIFEST_REL = ".game-agent/studios.yaml"
_WRITE_TOOL_NAMES = frozenset({"edit", "write", "notebookedit", "edit_file", "write_file"})
_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)


def normalize_rel_path(path_str: str) -> str:
    """归一化相对路径为小写 POSIX 形式，适配 Windows 大小写不敏感。"""
    cleaned = str(path_str or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/").lower()


def paths_overlap(path_a: str, path_b: str) -> bool:
    """判断两个相对路径（文件或目录前缀）是否相等或存在父子包含关系。"""
    a = normalize_rel_path(path_a)
    b = normalize_rel_path(path_b)
    if not a or not b:
        return False
    return a == b or a.startswith(f"{b}/") or b.startswith(f"{a}/")


def check_allowlist_conflict(
    paths_a: Sequence[str],
    paths_b: Sequence[str],
    shared_locks: Sequence[str] = (),
) -> tuple[bool, list[str]]:
    """检测两个工单写集是否存在路径重叠或同时触碰 shared_locks 共享关键文件。"""
    reasons: list[str] = []
    for pa in paths_a:
        for pb in paths_b:
            if paths_overlap(pa, pb):
                msg = f"写集路径冲突: {pa} <-> {pb}"
                if msg not in reasons:
                    reasons.append(msg)

    locks_a = [lk for lk in shared_locks if any(paths_overlap(pa, lk) for pa in paths_a)]
    locks_b = [lk for lk in shared_locks if any(paths_overlap(pb, lk) for pb in paths_b)]
    if locks_a and locks_b:
        joined = ", ".join(dict.fromkeys([*locks_a, *locks_b]))
        reasons.append(f"共享锁冲突（每波最多 1 单）: {joined}")

    return bool(reasons), reasons


def _parse_disallowed_tools(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return []


def parse_agent_markdown(md_path: Path, *, force_read_only: bool = False) -> dict[str, Any]:
    """解析角色 Markdown 文件的 YAML frontmatter 与正文。"""
    text = md_path.read_text(encoding="utf-8-sig", errors="replace")
    meta: dict[str, Any] = {}
    body = text.strip()
    match = _FRONTMATTER_RE.match(text)
    if match:
        try:
            loaded = yaml.safe_load(match.group(1))
            if isinstance(loaded, dict):
                meta = loaded
        except yaml.YAMLError:
            meta = {"read_only": True}
        body = text[match.end() :].strip()

    disallowed = _parse_disallowed_tools(meta.get("disallowedTools") or meta.get("disallowed_tools"))
    denied_write = any(item.lower() in _WRITE_TOOL_NAMES for item in disallowed)
    if "tools" in meta:
        denied_write |= not any(t.lower() in _WRITE_TOOL_NAMES for t in _parse_disallowed_tools(meta["tools"]))
    if text.startswith("---") and (not match or not meta):
        denied_write = True
    return {
        "name": str(meta.get("name") or md_path.stem).strip(),
        "description": str(meta.get("description") or "").strip(),
        "disallowed_tools": disallowed,
        "read_only": bool(force_read_only or denied_write or meta.get("read_only")),
        "prompt_body": body,
        "source_path": md_path.as_posix(),
    }


def _collect_studio_roles(studio: Mapping[str, Any]) -> dict[str, bool]:
    refs: dict[str, bool] = {}

    def _add(name: Any, read_only: bool) -> None:
        cleaned = str(name or "").strip()
        if cleaned:
            refs[cleaned] = refs.get(cleaned, False) or read_only

    director_ro = bool(studio.get("director_read_only", False))
    critics_ro = bool(studio.get("critics_read_only", False))
    _add(studio.get("director"), director_ro)
    for worker in studio.get("workers") or ():
        _add(worker, False)
    _add(studio.get("worker"), False)
    _add(studio.get("default_worker"), False)
    for critic in studio.get("critics") or ():
        _add(critic, critics_ro)
    _add(studio.get("qa"), False)
    _add(studio.get("verifier"), False)
    return refs


def user_studios() -> dict[str, Any]:
    """跨项目统筹策略只接受用户配置，项目清单不能开启全局学习。"""
    path = default_shared_dir() / "studios.yaml"
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, yaml.YAMLError):
        logging.warning("用户角色清单读取失败，暂停用户角色派发")
        return {"invalid": True}
    if not isinstance(data, dict):
        logging.warning("用户角色清单须为 YAML 映射，暂停用户角色派发")
        return {"invalid": True}
    return data


def load_roster(project_path: str | Path) -> dict[str, Any]:
    """项目角色库优先。没有项目清单时，可用用户共享角色库。"""
    root = Path(project_path).resolve()
    manifest_path = root / STUDIOS_MANIFEST_REL
    local = manifest_path.is_file()
    if local:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8-sig", errors="replace"))
        if not isinstance(raw, dict):
            raise ValueError(f"studios.yaml 必须为 YAML 映射对象：{manifest_path.as_posix()}")
    else:
        root = default_shared_dir()
        manifest_path = root / "studios.yaml"
        raw = user_studios()
    if not local and not raw:
        return {
            "configured": False,
            "manifest_path": None,
            "agents_dir": None,
            "default_runtime": {},
            "shared_locks": [],
            "studios": {},
            "roles": {},
            "missing_roles": [],
        }

    agents_rel = str(raw.get("agents_dir") or (".claude/agents" if local else "agents")).strip()
    agents_dir = (root / agents_rel).resolve()
    studios_raw = raw.get("studios") if isinstance(raw.get("studios"), dict) else {}
    shared_locks = [str(p).strip() for p in (raw.get("shared_locks") or ()) if str(p).strip()]
    default_runtime = dict(raw.get("default_runtime") or {}) if isinstance(raw.get("default_runtime"), dict) else {}

    studios: dict[str, dict[str, Any]] = {}
    roles: dict[str, dict[str, Any]] = {}
    missing_roles: list[str] = []

    for studio_id, studio_data in studios_raw.items():
        if not isinstance(studio_data, dict):
            continue
        sid = str(studio_id).strip()
        studios[sid] = dict(studio_data)
        for role_name, force_ro in _collect_studio_roles(studio_data).items():
            if role_name in roles:
                if force_ro:
                    roles[role_name]["read_only"] = True
                continue
            md_path = agents_dir / f"{role_name}.md"
            if not md_path.is_file():
                if role_name not in missing_roles:
                    missing_roles.append(role_name)
                continue
            parsed = parse_agent_markdown(md_path, force_read_only=force_ro)
            parsed["studio"] = sid
            roles[role_name] = parsed

    return {
        "configured": True,
        "source": "project" if local else "user",
        "default_studio": str(raw.get("default_studio") or ""),
        "manifest_path": manifest_path.as_posix(),
        "agents_dir": agents_dir.as_posix(),
        "default_runtime": default_runtime,
        "shared_locks": shared_locks,
        "studios": studios,
        "roles": roles,
        "missing_roles": missing_roles,
    }


def _user_write_scope(requested: Any, limits: Any) -> list[str]:
    """用户级清单不能给任意工单默认写权限。限定了范围时工单只能收窄。"""
    if not isinstance(requested, list) or not isinstance(limits, list):
        return []
    normalized: list[str] = []
    for value in requested + limits:
        if not isinstance(value, str) or value != value.strip() or not value:
            return []
        path = PurePosixPath(value.replace("\\", "/"))
        if not path.parts or path.is_absolute() or ":" in value:
            return []
        if any(part.endswith((".", " ")) for part in path.parts):
            return []
        normalized.append(path.as_posix())
    paths = normalized[:len(requested)]
    bounds = tuple(p + "/" for p in normalized[len(requested):])
    if bounds and any(not (p + "/").startswith(bounds) for p in paths):
        return []
    return paths


def resolve_studio_for_ticket(roster: Mapping[str, Any], ticket: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """根据工单 owner_studio 解析工作室配置与默认执行角色名。"""
    studios = roster.get("studios") or {}
    studio_id = str(ticket.get("owner_studio") or ticket.get("studio") or roster.get("default_studio") or "").strip()
    studio = dict(studios.get(studio_id) or {})
    workers = [str(w).strip() for w in (studio.get("workers") or ()) if str(w).strip()]
    workers.extend(str(studio[k]).strip() for k in ("worker", "default_worker") if studio.get(k))
    worker_name = (
        str(ticket.get("role") or "").strip()
        or (workers[0] if workers else "")
        or "game-client-engineer"
    )
    if roster.get("source") == "user":
        paths = _user_write_scope(ticket.get("allowed_paths"), studio.get("write_allowlist", []))
    else:
        paths = list(ticket.get("allowed_paths") or studio.get("write_allowlist") or [])
    return studio_id, {
        "studio_id": studio_id,
        "studio": studio,
        "worker_role": worker_name,
        "declared_worker": worker_name in workers,
        "director_role": str(studio.get("director") or "").strip() or None,
        "qa_role": str(studio.get("qa") or studio.get("verifier") or "").strip() or None,
        "write_allowlist": paths,
        "verify_tier": str(studio.get("verify_tier") or "automation"),
    }


def ticket_requires_art_signoff(
    roster: Mapping[str, Any],
    studio_id: str,
    ticket: Mapping[str, Any],
) -> bool:
    """按分级放行规则判断工单是否需要人工审美拍板后才可入库 Content/。"""
    if ticket.get("requires_art_signoff") is True:
        return True
    if ticket.get("requires_art_signoff") is False:
        return False

    studios = roster.get("studios") or {}
    studio = studios.get(studio_id) or {}
    rules = studio.get("art_signoff_rules")
    if not isinstance(rules, Mapping):
        return False

    text = " ".join(
        str(ticket.get(k) or "") for k in ("title", "repro", "description", "note")
    ).strip().lower()
    if not text:
        return False

    # 命中自动放行关键词时优先放行（如排版微调、响度修整、遗留大资产清理）。
    for keyword in rules.get("auto_pass_for") or ():
        kw = str(keyword).strip().lower()
        if kw and _matches_rule_phrase(text, kw):
            return False

    for keyword in rules.get("require_signoff_for") or ():
        kw = str(keyword).strip().lower()
        if kw and _matches_rule_phrase(text, kw):
            return True
    return False


def _matches_rule_phrase(text: str, phrase: str) -> bool:
    if phrase in text:
        return True
    # 支持中文长短语的紧凑核心词片段匹配，降低工单标题表述差异造成的漏判。
    segments = [seg.strip() for seg in re.split(r"[与或及、/（）()\s]+", phrase) if len(seg.strip()) >= 2]
    return bool(segments) and all(seg in text for seg in segments[:2])
