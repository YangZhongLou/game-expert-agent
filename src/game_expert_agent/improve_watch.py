"""按工程持续消费新轨迹和诊断信号。后台部分不输出 stdout，不启动模型或构建。"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from game_expert_agent.engines.base import is_lockfile_held
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.improve import atomic_write_text, auto_evolve_from_traces, improvement_lock
from game_expert_agent.roster import user_studios
from game_expert_agent.session_hook import find_development_root, find_game_root
from game_expert_agent.trace import improvement_dir, quality_sandbox

DEFAULT_INTERVAL = 60


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_state(folder: Path) -> dict[str, Any]:
    try:
        data = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, UnicodeError):
        return {}


def watch_status(project: str | Path) -> dict[str, Any]:
    folder = improvement_dir(project)
    lock = folder / "watch.lock"
    try:
        state = _load_state(folder)
        running = lock.is_file() and is_lockfile_held(lock)
        checked = datetime.fromtimestamp(lock.stat().st_mtime, timezone.utc).isoformat() if running else None
    except OSError:
        return {"status": "unavailable", "running": False}
    state.pop("fingerprint", None)
    return {"status": "not_started", **state, "running": running, "last_check": checked}


def _fingerprint(root: Path, signals: Path) -> str:
    # 在分析前取快照。此后到达的新信号一定会在下一轮再检查。
    digest = hashlib.sha256()
    files = sorted((root / ".game-agent" / "runs").glob("*.json"))
    if signals.is_file():
        files.append(signals)
    for path in files:
        stat = path.stat()
        digest.update(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def _check(root: Path, folder: Path, interval: int) -> dict[str, Any]:
    previous = _load_state(folder)
    signals = folder / "signals.jsonl"
    state = {"pid": os.getpid(), "interval_sec": interval, "last_attempt": _now()}
    if previous.get("last_change"):
        state["last_change"] = previous["last_change"]
    try:
        if not root.is_dir():
            raise FileNotFoundError("工程不可用")
        if (root / ".game-agent" / "auto-improve.disabled").exists():
            state.update(status="disabled", ok=True)
        else:
            fingerprint = _fingerprint(root, signals)
            if previous.get("fingerprint") == fingerprint:
                if previous.get("pid") == os.getpid() and previous.get("interval_sec") == interval:
                    return previous
                state = {**previous, "pid": os.getpid(), "interval_sec": interval}
            else:
                result = auto_evolve_from_traces(root, usage_log_path=signals)
                analysis = result["analysis"]
                state.update(
                    ok=result["ok"], status=result["status"], traces=analysis["trace_count"],
                    signals=analysis["usage_events_analyzed"], rules_created=sum(r["ok"] for r in result["authored"]),
                    learnings=(result.get("learnings_result") or {}).get("status"),
                    skipped=result.get("skipped", []),
                )
                if result["ok"]:
                    state["fingerprint"] = fingerprint
                if result["status"] == "evolved":
                    state["last_change"] = _now()
    except Exception as exc:
        # 不持久化原始异常中的工程信息，失败不推进指纹，下一轮重试。
        state.update(ok=False, status="failed", error=type(exc).__name__)
    atomic_write_text(folder / "state.json", json.dumps(state, ensure_ascii=False, indent=2))
    return state


def watch_project(
    project: str | Path, *, interval: int = DEFAULT_INTERVAL, once: bool = False,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    root = Path(project).resolve()
    if interval < 1:
        raise ValueError("检查间隔必须至少为 1 秒")
    if not root.is_dir():
        raise ValueError("工程目录不存在")
    folder = improvement_dir(root)
    if folder.resolve() != folder:
        raise ValueError("自动改进状态目录不能重定向")
    lock = folder / "watch.lock"
    stop = stop or threading.Event()
    with improvement_lock(lock) as acquired:
        if not acquired:
            return {"ok": True, "status": "already_running"}
        while True:
            try:
                result = _check(root, folder, interval)
                os.utime(lock)
            except OSError as exc:
                result = {"ok": False, "status": "failed", "error": type(exc).__name__}
            if once or stop.is_set():
                return result
            stop.wait(interval)  # 关闭前再处理一次，覆盖短会话最后一批事件。


class McpWatchers:
    """服务关闭时唤醒休眠线程，外部常驻任务已有锁时不启动第二个写入者。"""

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.threads: dict[Path, threading.Thread] = {}
        self.lock = threading.Lock()

    def observe(self, project: str | None = None) -> None:
        if os.environ.get("GAME_AGENT_AUTO_IMPROVE", "1").lower() in ("0", "false", "off"):
            return
        try:
            if project is None:
                found = find_game_root([Path.cwd()])
                root = found[0] if found else find_development_root([Path.cwd()])
                if root is None:
                    return
            else:
                root = Path(project).resolve()
                if not root.is_dir():
                    return
                if not detect_engine(root)[1].auto_hook and user_studios().get("observe_development_projects") is not True:
                    return
            if quality_sandbox(root):
                return
            with self.lock:
                existing = self.threads.get(root)
                if existing and existing.is_alive():
                    return
                improvement_dir(root).mkdir(parents=True, exist_ok=True)
                worker = threading.Thread(target=self._watch, args=(root,), daemon=True)
                self.threads[root] = worker
                worker.start()
        except (OSError, ValueError, RuntimeError) as exc:
            logging.warning("无法启动工程观察：%s", exc)

    def _watch(self, root: Path) -> None:
        while not self.stop.is_set():
            try:
                result = watch_project(root, stop=self.stop)
            except (OSError, ValueError) as exc:
                logging.warning("工程观察已中断：%s", exc)
                return
            if result["status"] != "already_running":
                return
            self.stop.wait(DEFAULT_INTERVAL)

    def close(self) -> None:
        self.stop.set()
        for thread in self.threads.values():
            thread.join(timeout=1)


def add_watch_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project_path")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="只检查一轮")
    mode.add_argument("--status", action="store_true", help="只读查询进程和最后一次分析")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="检查间隔秒数，默认 60")


def watch_command(args: argparse.Namespace) -> int:
    try:
        if args.status:
            result = watch_status(args.project_path)
        else:
            result = watch_project(args.project_path, interval=args.interval, once=args.once)
    except (ValueError, OSError) as exc:
        result = {"ok": False, "status": "failed", "error": str(exc)}
    except KeyboardInterrupt:
        return 0
    if sys.stdout is not None:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    add_watch_arguments(parser)
    parser.add_argument("--builtins-only", action="store_true", help="在独立后台进程中禁用用户引擎插件")
    args = parser.parse_args()
    if args.builtins_only:
        os.environ["GAME_AGENT_BUILTINS_ONLY"] = "1"
    raise SystemExit(watch_command(args))
