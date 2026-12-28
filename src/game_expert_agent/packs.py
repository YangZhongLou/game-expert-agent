"""按项目画像与引擎 ID 动态装配知识包、learnings.md、公共/项目自建规则与技能索引。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.engines.registry import get_engine_adapter

MAX_LEARNINGS_LINES = 80
MAX_CUSTOM_RULE_TOTAL_LINES = 240
_DEFAULT_PACKS_DIR = Path(__file__).resolve().parent / "knowledge_packs"
_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)


def default_shared_dir(shared_dir: str | Path | None = None) -> Path:
    """解析跨项目公共自建技能/规则目录。"""
    if shared_dir is not None:
        return Path(shared_dir).resolve()
    env_dir = os.environ.get("GAME_AGENT_SHARED_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".game-agent" / "shared").resolve()


def improvement_shared_dir() -> Path:
    """源码安装的跨工程经验留在 agent 仓库。显式配置和普通 wheel 沿用原有位置。"""
    checkout = Path(__file__).resolve().parents[2]
    if not os.environ.get("GAME_AGENT_SHARED_DIR", "").strip() and (
        checkout / "src" / "game_expert_agent" / "packs.py"
    ) == Path(__file__).resolve():
        return checkout / ".game-agent" / "shared"
    return default_shared_dir()


def select_pack_names(profile: dict[str, Any]) -> list[str]:
    """根据 profile 字典调用对应引擎适配器选择内置知识包。"""
    engine_id = str(profile.get("engine") or "generic").strip().lower()
    try:
        adapter = get_engine_adapter(engine_id)
        return adapter.select_packs(profile)
    except ValueError:
        return ["common/core", "generic/core"]


def list_skill_summaries(
    project_path: str | Path | None = None,
    shared_dir: str | Path | None = None,
    *,
    engine: str | None = None,
) -> list[dict[str, str]]:
    """枚举公共目录与当前项目中自建的 SKILL.md 摘要（按 engine 过滤公共技能）。"""
    roots: list[tuple[str, Path]] = []
    if _should_probe_shared_dir(shared_dir):
        roots.append(("shared", default_shared_dir(shared_dir) / "skills"))
    if project_path is not None:
        roots.append(("project", Path(project_path).resolve() / ".game-agent" / "skills"))

    target_engine = engine.strip().lower() if engine else None
    summaries: list[dict[str, str]] = []
    for scope, skills_root in roots:
        if not _safe_is_dir(skills_root):
            continue
        try:
            skill_dirs = sorted(skills_root.iterdir())
        except OSError:
            continue
        for skill_dir in skill_dirs:
            if not _safe_is_dir(skill_dir):
                continue
            skill_file = skill_dir / "SKILL.md"
            if not _safe_is_file(skill_file):
                continue
            try:
                text = skill_file.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            meta = _parse_frontmatter(text)
            asset_engine = (meta.get("engine") or "common").strip().lower()
            if scope == "shared" and target_engine and asset_engine not in ("common", "", target_engine):
                continue
            summaries.append(
                {
                    "name": meta.get("name") or skill_dir.name,
                    "scope": scope,
                    "engine": asset_engine,
                    "description": meta.get("description") or _first_heading(text) or skill_dir.name,
                    "path": skill_file.as_posix(),
                }
            )
    return summaries


def load_knowledge_packs(
    profile: dict[str, Any],
    project_path: str | Path | None = None,
    packs_dir: str | Path | None = None,
    shared_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """加载内置知识包、learnings.md、公共/项目自建规则（总预算 <= 240 行）及技能索引。"""
    base_dir = Path(packs_dir) if packs_dir is not None else _DEFAULT_PACKS_DIR
    engine_id = str(profile.get("engine") or "generic").strip().lower()
    loaded: list[dict[str, Any]] = []

    for name in select_pack_names(profile):
        pack_file = base_dir / f"{name}.md"
        if not pack_file.is_file():
            continue
        loaded.append(_read_pack_file(name, pack_file, max_lines=None))

    if project_path is not None:
        learnings_file = Path(project_path).resolve() / ".game-agent" / "learnings.md"
        if _safe_is_file(learnings_file):
            entry = _read_pack_file("project-learnings", learnings_file, max_lines=MAX_LEARNINGS_LINES)
            if entry["content"]:
                loaded.append(entry)

    # 自定义规则共享 240 行总预算，且公共规则按 engine 标签过滤防跨引擎误导。
    remaining_budget = MAX_CUSTOM_RULE_TOTAL_LINES
    rule_sources: list[tuple[str, Path, bool]] = []
    if project_path is not None:
        rule_sources.append(("project-rule", Path(project_path).resolve() / ".game-agent" / "rules", False))
    if shared_dir is None and improvement_shared_dir() != default_shared_dir():
        rule_sources.append(("shared-rule", improvement_shared_dir() / "rules", True))
    if _should_probe_shared_dir(shared_dir):
        rule_sources.append(("shared-rule", default_shared_dir(shared_dir) / "rules", True))

    for prefix, rules_dir, filter_by_engine in rule_sources:
        if remaining_budget <= 0 or not _safe_is_dir(rules_dir):
            continue
        try:
            rule_files = sorted(rules_dir.glob("*.md"))
        except OSError:
            continue
        for rule_file in rule_files:
            if remaining_budget <= 0:
                break
            try:
                if filter_by_engine:
                    raw_text = rule_file.read_text(encoding="utf-8-sig", errors="replace")
                    asset_engine = (_parse_frontmatter(raw_text).get("engine") or "common").strip().lower()
                    if asset_engine not in ("common", "", engine_id):
                        continue
                cap = min(MAX_LEARNINGS_LINES, remaining_budget)
                entry = _read_pack_file(f"{prefix}:{rule_file.stem}", rule_file, max_lines=cap)
            except OSError:
                continue
            if not entry["content"]:
                continue
            loaded.append(entry)
            remaining_budget -= entry["line_count"]

    summaries = list_skill_summaries(project_path=project_path, shared_dir=shared_dir, engine=engine_id)
    if summaries:
        index_lines = [
            f"- [{item['scope']}:{item['engine']}] `{item['name']}`: {item['description']} ({item['path']})"
            for item in summaries
        ]
        loaded.append(
            {
                "name": "custom-skills-index",
                "path": "",
                "content": "\n".join(index_lines),
                "line_count": len(index_lines),
                "truncated": False,
            }
        )

    return loaded


def render_packs_prompt(packs: Sequence[dict[str, Any]]) -> str:
    sections = [
        f"## Knowledge Pack: {pack['name']}\n\n{pack['content']}"
        for pack in packs
        if pack.get("content")
    ]
    return "\n\n".join(sections)


def _should_probe_shared_dir(shared_dir: str | Path | None) -> bool:
    if shared_dir is not None or os.environ.get("GAME_AGENT_SHARED_DIR", "").strip():
        return True
    try:
        return (Path.home() / ".game-agent" / "shared").is_dir()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _read_pack_file(name: str, path: Path, max_lines: int | None) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    lines = raw.splitlines()
    truncated = False
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    return {
        "name": name,
        "path": path.as_posix(),
        "content": "\n".join(lines).strip(),
        "line_count": len(lines),
        "truncated": truncated,
    }


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip('"').strip("'")
    return meta


def _first_heading(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
    return ""
