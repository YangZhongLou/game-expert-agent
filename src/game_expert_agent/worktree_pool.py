"""多轻量 git worktree 并行池与受控本地集成分支合入/回滚工具。

安全边界：绝不执行 git push，绝不修改或删除受保护分支（如 master/main），
仅允许由确定性编排器在显式 allow_local_merge=True 时合入本地集成分支。
"""

from __future__ import annotations

import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any, Sequence

from game_expert_agent.hooks import check_write_path

DEFAULT_WORKTREE_ROOT = ".game-agent/worktrees"
DEFAULT_INTEGRATION_BRANCH = "release/autopilot"
DEFAULT_PROTECTED_BRANCHES = ("master", "main")
_WORKTREE_LOCK = threading.Lock()


def _run_git(cmd: Sequence[str], cwd: Path, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *cmd],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _strip_win_extended_prefix(raw: str) -> str:
    """剥离 Windows 扩展长路径前缀，避免 Git for Windows 报 Invalid argument。"""
    if raw.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[8:]
    if raw.startswith("\\\\?\\"):
        return raw[4:]
    return raw


def _normalize_worktree_path(path: Path) -> Path:
    return Path(_strip_win_extended_prefix(str(path.resolve())))


def _is_protected(branch: str, protected_branches: Sequence[str]) -> bool:
    needle = branch.strip().lower()
    return needle in {b.strip().lower() for b in protected_branches if b.strip()}


def list_worktrees(repo_root: str | Path) -> list[dict[str, Any]]:
    """解析 `git worktree list --porcelain` 返回活跃工作树列表。"""
    root = Path(repo_root).resolve()
    proc = _run_git(["worktree", "list", "--porcelain"], root)
    if proc.returncode != 0:
        return []
    items: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if current:
                items.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            raw_branch = line[len("branch ") :].strip()
            current["branch"] = raw_branch.removeprefix("refs/heads/")
        elif line.strip() == "detached":
            current["detached"] = True
    if current:
        items.append(current)
    return items


def create_worktree(
    repo_root: str | Path,
    worktree_id: str,
    *,
    base_ref: str = "HEAD",
    worktree_root: str = DEFAULT_WORKTREE_ROOT,
    branch_prefix: str = "game-agent/wt",
) -> dict[str, Any]:
    """为单个工单创建独立轻量 git worktree 与专属分支。"""
    root = _normalize_worktree_path(Path(repo_root))
    safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in worktree_id.strip())
    if not safe_id:
        raise ValueError("worktree_id 不能为空")

    wt_base = Path(worktree_root)
    parent_dir = wt_base if wt_base.is_absolute() else (root / wt_base)
    branch = f"{branch_prefix.rstrip('/')}/{safe_id}"

    # 串行化目录创建、路径解析与 .git/worktrees 锁操作，防止 Windows 并发 resolve 返回长路径前缀。
    with _WORKTREE_LOCK:
        parent_dir.mkdir(parents=True, exist_ok=True)
        wt_dir = _normalize_worktree_path(parent_dir / safe_id)
        proc = _run_git(["worktree", "add", "-b", branch, str(wt_dir), base_ref], root)
    if proc.returncode != 0:
        return {
            "ok": False,
            "isolated": False,
            "status": "worktree_create_failed",
            "branch": branch,
            "worktree_path": wt_dir.as_posix(),
            "detail": (proc.stderr or proc.stdout).strip(),
        }

    return {
        "ok": True,
        "isolated": True,
        "status": "worktree_created",
        "branch": branch,
        "worktree_path": wt_dir.as_posix(),
    }


def remove_worktree(
    repo_root: str | Path,
    worktree_path: str | Path,
    *,
    branch: str | None = None,
    delete_branch: bool = False,
    protected_branches: Sequence[str] = DEFAULT_PROTECTED_BRANCHES,
) -> dict[str, Any]:
    """安全移除指定 worktree，可选删除临时分支（严禁删除受保护分支）。"""
    root = _normalize_worktree_path(Path(repo_root))
    wt = _normalize_worktree_path(Path(worktree_path))
    with _WORKTREE_LOCK:
        proc = _run_git(["worktree", "remove", "--force", str(wt)], root)
        _run_git(["worktree", "prune"], root)

    branch_deleted = False
    branch_error = ""
    if delete_branch and branch:
        if _is_protected(branch, protected_branches):
            branch_error = f"拒绝删除受保护分支: {branch}"
        else:
            del_proc = _run_git(["branch", "-D", branch], root)
            if del_proc.returncode == 0:
                branch_deleted = True
            else:
                branch_error = (del_proc.stderr or del_proc.stdout).strip()

    ok = proc.returncode == 0 and not branch_error
    return {
        "ok": ok,
        "removed": proc.returncode == 0,
        "branch_deleted": branch_deleted,
        "detail": branch_error or (proc.stderr or proc.stdout).strip(),
    }


def commit_worktree_changes(
    worktree_path: str | Path,
    message: str,
    *,
    allowed_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """由确定性编排器在独立 worktree 分支按明确路径暂存并提交（先过白名单复核）。"""
    wt = Path(worktree_path).resolve()
    status_proc = _run_git(["status", "--porcelain", "-uall"], wt)
    if status_proc.returncode != 0:
        return {"ok": False, "status": "git_status_failed", "detail": status_proc.stderr.strip(), "changed_files": []}

    changed_files: list[str] = []
    for raw_line in status_proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        rel = raw_line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        if rel:
            changed_files.append(rel.replace("\\", "/"))

    if not changed_files:
        head_proc = _run_git(["rev-parse", "HEAD"], wt)
        return {
            "ok": True,
            "status": "no_changes",
            "commit_sha": head_proc.stdout.strip() if head_proc.returncode == 0 else None,
            "changed_files": [],
        }

    # 在提交前用不可变 hooks.check_write_path 做二次白名单硬复核。
    for rel in changed_files:
        allowed, reason = check_write_path(wt, rel, allowed_paths=allowed_paths)
        if not allowed:
            return {
                "ok": False,
                "status": "guardrail_violation",
                "detail": reason,
                "changed_files": changed_files,
            }

    add_proc = _run_git(["add", "--", *changed_files], wt)
    if add_proc.returncode != 0:
        return {
            "ok": False,
            "status": "git_add_failed",
            "detail": (add_proc.stderr or add_proc.stdout).strip(),
            "changed_files": changed_files,
        }

    commit_proc = _run_git(["commit", "-m", message], wt)
    if commit_proc.returncode != 0:
        return {
            "ok": False,
            "status": "git_commit_failed",
            "detail": (commit_proc.stderr or commit_proc.stdout).strip(),
            "changed_files": changed_files,
        }

    head_proc = _run_git(["rev-parse", "HEAD"], wt)
    return {
        "ok": True,
        "status": "committed",
        "commit_sha": head_proc.stdout.strip() if head_proc.returncode == 0 else None,
        "changed_files": changed_files,
    }


def _branch_exists(repo_root: Path, branch: str) -> str | None:
    proc = _run_git(["rev-parse", "--verify", f"refs/heads/{branch}"], repo_root)
    if proc.returncode == 0:
        return proc.stdout.strip()
    return None


def merge_branch_to_integration(
    repo_root: str | Path,
    source_branch: str,
    *,
    integration_branch: str = DEFAULT_INTEGRATION_BRANCH,
    protected_branches: Sequence[str] = DEFAULT_PROTECTED_BRANCHES,
    allow_local_merge: bool = False,
    base_ref: str = "HEAD",
    worktree_root: str = DEFAULT_WORKTREE_ROOT,
) -> dict[str, Any]:
    """在独立临时 worktree 将源分支合入本地集成分支（绝不动 master/main，绝不 push）。"""
    if not allow_local_merge:
        return {
            "ok": False,
            "status": "merge_not_authorized",
            "conflict": False,
            "before_sha": None,
            "after_sha": None,
            "detail": "未显式授权 allow_local_merge=True，已阻止自动合线。",
        }
    if _is_protected(integration_branch, protected_branches):
        return {
            "ok": False,
            "status": "protected_branch_blocked",
            "conflict": False,
            "before_sha": None,
            "after_sha": None,
            "detail": f"禁止自动合入受保护分支: {integration_branch}",
        }

    root = _normalize_worktree_path(Path(repo_root))
    before_sha = _branch_exists(root, integration_branch)
    if before_sha is None:
        create_proc = _run_git(["branch", integration_branch, base_ref], root)
        if create_proc.returncode != 0:
            return {
                "ok": False,
                "status": "integration_branch_create_failed",
                "conflict": False,
                "before_sha": None,
                "after_sha": None,
                "detail": (create_proc.stderr or create_proc.stdout).strip(),
            }
        before_sha = _branch_exists(root, integration_branch)

    # 独立临时合线工作树，避免污染用户主工作区或热构建区。
    wt_base = Path(worktree_root)
    merge_parent = wt_base if wt_base.is_absolute() else (root / wt_base)
    wt_dir_added = False
    with _WORKTREE_LOCK:
        merge_parent.mkdir(parents=True, exist_ok=True)
        merge_wt = _normalize_worktree_path(merge_parent / f"_merge_{uuid.uuid4().hex[:8]}")
        add_proc = _run_git(["worktree", "add", str(merge_wt), integration_branch], root)
        wt_dir_added = add_proc.returncode == 0
    if not wt_dir_added:
        return {
            "ok": False,
            "status": "merge_worktree_failed",
            "conflict": False,
            "before_sha": before_sha,
            "after_sha": before_sha,
            "detail": (add_proc.stderr or add_proc.stdout).strip(),
        }

    try:
        merge_proc = _run_git(["merge", "--no-ff", "--no-edit", source_branch], merge_wt)
        if merge_proc.returncode != 0:
            _run_git(["merge", "--abort"], merge_wt)
            return {
                "ok": False,
                "status": "merge_conflict",
                "conflict": True,
                "before_sha": before_sha,
                "after_sha": before_sha,
                "detail": (merge_proc.stderr or merge_proc.stdout).strip(),
            }
        head_proc = _run_git(["rev-parse", "HEAD"], merge_wt)
        after_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else before_sha
        return {
            "ok": True,
            "status": "merged",
            "conflict": False,
            "integration_branch": integration_branch,
            "source_branch": source_branch,
            "before_sha": before_sha,
            "after_sha": after_sha,
        }
    finally:
        with _WORKTREE_LOCK:
            _run_git(["worktree", "remove", "--force", str(merge_wt)], root)
            _run_git(["worktree", "prune"], root)


def rollback_integration_branch(
    repo_root: str | Path,
    integration_branch: str,
    target_sha: str,
    *,
    protected_branches: Sequence[str] = DEFAULT_PROTECTED_BRANCHES,
) -> dict[str, Any]:
    """门禁退化时将本地非受保护集成分支回退至指定 SHA。"""
    if _is_protected(integration_branch, protected_branches):
        return {
            "ok": False,
            "status": "protected_branch_blocked",
            "detail": f"禁止回滚受保护分支: {integration_branch}",
        }
    root = Path(repo_root).resolve()
    cur_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root)
    if cur_proc.returncode == 0 and cur_proc.stdout.strip() == integration_branch:
        return {
            "ok": False,
            "status": "integration_branch_checked_out",
            "detail": f"主工作区当前正检出 {integration_branch}，拒绝强制移动分支指针。",
        }
    proc = _run_git(["branch", "-f", integration_branch, target_sha], root)
    if proc.returncode != 0:
        return {
            "ok": False,
            "status": "rollback_failed",
            "detail": (proc.stderr or proc.stdout).strip(),
        }
    return {
        "ok": True,
        "status": "rolled_back",
        "integration_branch": integration_branch,
        "target_sha": target_sha,
    }
