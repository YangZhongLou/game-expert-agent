from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_agent_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离测试期间的全局埋点、公共自建目录、模型配置与插件目录，绝不污染用户真实 ~/.game-agent/。"""
    monkeypatch.setenv("GAME_AGENT_USAGE_LOG", str(tmp_path / "_test_usage.jsonl"))
    monkeypatch.setenv("GAME_AGENT_SHARED_DIR", str(tmp_path / "_test_shared"))
    monkeypatch.setenv("GAME_AGENT_MODELS_CONFIG", str(tmp_path / "_test_models.yaml"))
    monkeypatch.setenv("GAME_AGENT_EXECUTORS_DIR", str(tmp_path / "_test_executors"))
    monkeypatch.setenv("GAME_AGENT_ENGINES_DIR", str(tmp_path / "_test_engines"))
    monkeypatch.setenv("GAME_AGENT_HOSTS_DIR", str(tmp_path / "_test_hosts"))
