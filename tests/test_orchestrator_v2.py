"""v0.2 多 Agent 波次编排层、子目录 Unreal 探测、worktree 池与跨仓真实契约验证。"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

from game_expert_agent.cli import main as cli_main
from game_expert_agent.engines.registry import detect_engine
from game_expert_agent.executors.antigravity_sdk import build_antigravity_step_executor
from game_expert_agent.orchestrator import (
    _emit_webhook,
    approve_action,
    build_independent_verifier,
    get_orchestrator_status,
    plan_wave,
    run_wave,
)
from game_expert_agent.pipeline import _build_cli_executor_cmd
from game_expert_agent.profiler import profile_project
from game_expert_agent.release_gates import evaluate_release_gates, load_release_gates
from game_expert_agent.roster import check_allowlist_conflict, load_roster, ticket_requires_art_signoff
from game_expert_agent.worktree_pool import (
    _strip_win_extended_prefix,
    commit_worktree_changes,
    create_worktree,
    merge_branch_to_integration,
    remove_worktree,
    rollback_integration_branch,
)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "master"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def _write_sample_orchestrator_repo(repo: Path, *, tickets: list[dict[str, Any]], scores: dict[str, int]) -> None:
    _init_git_repo(repo)
    (repo / ".claude" / "agents").mkdir(parents=True)
    (repo / ".claude" / "agents" / "ui-ux-director.md").write_text(
        "---\nname: ui-ux-director\ndescription: UI director\ndisallowedTools: Edit, Write\n---\n只读审计 UI。\n",
        encoding="utf-8",
    )
    (repo / ".claude" / "agents" / "ui-hud-engineer.md").write_text(
        "---\nname: ui-hud-engineer\ndescription: UI worker\n---\n实现 HUD。\n",
        encoding="utf-8",
    )
    (repo / ".claude" / "agents" / "combat-engineer.md").write_text(
        "---\nname: combat-engineer\ndescription: Combat worker\n---\n实现战斗。\n",
        encoding="utf-8",
    )
    (repo / ".game-agent").mkdir(parents=True, exist_ok=True)
    (repo / ".game-agent" / "engine.yaml").write_text(
        yaml.safe_dump(
            {
                "base_engine": "unreal",
                "engine": "unreal-demo",
                "uproject_path": "GameSub/DemoGame.uproject",
                "warm_build_lane": {
                    "integration_branch": "release/autopilot",
                    "protected_branches": ["master", "main"],
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (repo / "GameSub" / "Source" / "DemoGame").mkdir(parents=True)
    (repo / "GameSub" / "DemoGame.uproject").write_text(
        json.dumps({"EngineAssociation": "5.8", "Modules": [{"Name": "DemoGame", "Type": "Runtime"}]}),
        encoding="utf-8",
    )
    (repo / ".game-agent" / "studios.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "agents_dir": ".claude/agents",
                "shared_locks": ["GameSub/Config/DefaultGame.ini"],
                "studios": {
                    "ui": {
                        "director": "ui-ux-director",
                        "director_read_only": True,
                        "workers": ["ui-hud-engineer"],
                        "write_allowlist": ["ui/"],
                        "art_signoff_rules": {
                            "require_signoff_for": ["整屏新 UI"],
                            "auto_pass_for": ["排版微调"],
                        },
                    },
                    "combat": {
                        "workers": ["combat-engineer"],
                        "write_allowlist": ["combat/"],
                    },
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (repo / ".game-agent" / "release-gates.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "phases": {
                    "initial": "feature_finish",
                    "rc_transition_criteria": {
                        "required_milestones_or_changes": ["core-loop-v2"],
                        "min_total_experience_score": 85,
                        "min_dimension_ratio": 0.75,
                    },
                },
                "orchestrator_policy": {
                    "max_concurrent_worktrees": 3,
                    "human_playtest_interval_waves": 3,
                    "max_compile_retries": 2,
                    "max_qa_reworks": 2,
                    "consecutive_green_waves_for_release": 2,
                    "rollback_on_gate_regression": True,
                    "backlog_provider": {
                        "ledger_path": "Artifacts/experience-feedback/ledger.jsonl",
                        "waves_path": "Artifacts/experience-feedback/waves.jsonl",
                    },
                    "webhook": {"enabled": False, "events": ["wave_completed", "ticket_escalated", "art_signoff_required", "rc_freeze_proposed"]},
                },
                "experience_dimensions": {"d1": 50, "d2": 50},
                "gates": {
                    "gate_a_engineering": {"auto_pass": True, "checks": {"echo_ok": {"command": "python -c \"print(1)\"", "expect_exit_code": 0}}},
                    "gate_b_gameplay": {"auto_pass": True, "checks": {"core_loop_v2": {"required": True}}},
                    "gate_c_experience": {"auto_pass": "conditional", "require_consecutive_waves": 2, "total_score_min": 85, "dimension_min_ratio": 0.75, "max_open_p0": 0, "max_open_p1": 0},
                    "gate_d_release_human": {"auto_pass": False, "checks": ["human_playtest"]},
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    fb_dir = repo / "Artifacts" / "experience-feedback"
    fb_dir.mkdir(parents=True)
    (fb_dir / "ledger.jsonl").write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in tickets) + "\n",
        encoding="utf-8",
    )
    (fb_dir / "waves.jsonl").write_text(
        json.dumps({"wave": "W0", "scores": scores, "total_score": sum(scores.values())}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".game-agent", ".claude", "GameSub"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "setup contracts"], cwd=repo, check=True, capture_output=True)


def test_unreal_subdir_uproject_detection_and_profile(tmp_path: Path) -> None:
    repo = tmp_path / "NestedUE"
    (repo / "MySub" / "Source" / "MyGame").mkdir(parents=True)
    (repo / "MySub" / "Config").mkdir()
    (repo / "MySub" / "MyGame.uproject").write_text(
        json.dumps({"EngineAssociation": "5.8", "Modules": [{"Name": "MyGame", "Type": "Runtime"}]}),
        encoding="utf-8",
    )
    (repo / "MySub" / "Source" / "MyGame" / "MyGame.Build.cs").write_text(
        'PublicDependencyModuleNames.AddRange(new string[] { "Core" });\n',
        encoding="utf-8",
    )
    (repo / "MySub" / "Config" / "DefaultEngine.ini").write_text("r.Nanite.ProjectEnabled=True\n", encoding="utf-8")

    adapter, det = detect_engine(repo)
    assert adapter.engine_id == "unreal"
    assert det.auto_hook is True
    assert det.reason == "MySub/MyGame.uproject"

    prof = profile_project(repo)
    assert prof["engine"] == "unreal"
    assert prof["engine_version"] == "5.8"
    assert prof["unreal"]["uproject"] == "MySub/MyGame.uproject"
    assert prof["modules"][0]["directory"] == "MySub/Source/MyGame"
    assert prof["stack"]["nanite"] is True


def test_roster_parsing_conflicts_and_art_signoff(tmp_path: Path) -> None:
    repo = tmp_path / "RosterRepo"
    _write_sample_orchestrator_repo(repo, tickets=[], scores={"d1": 40, "d2": 40})
    roster = load_roster(repo)
    assert roster["configured"] is True
    assert roster["roles"]["ui-ux-director"]["read_only"] is True
    assert roster["roles"]["ui-hud-engineer"]["read_only"] is False

    conflict, reasons = check_allowlist_conflict(["ui/hud/"], ["ui/hud/bar.cpp"], roster["shared_locks"])
    assert conflict is True and reasons

    lock_conflict, lock_reasons = check_allowlist_conflict(
        ["ui/", "GameSub/Config/DefaultGame.ini"],
        ["combat/", "GameSub/Config/DefaultGame.ini"],
        roster["shared_locks"],
    )
    assert lock_conflict is True and any("共享锁" in r for r in lock_reasons)

    assert ticket_requires_art_signoff(roster, "ui", {"title": "制作整屏新 UI 面板"}) is True
    assert ticket_requires_art_signoff(roster, "ui", {"title": "排版微调与按钮居中"}) is False


def test_user_roster_qa_veto_and_project_precedence(tmp_path: Path) -> None:
    from game_expert_agent.packs import default_shared_dir

    root = tmp_path / "project"
    folder = root / ".game-agent"
    folder.mkdir(parents=True)
    shared = default_shared_dir()
    agents = shared / "agents"
    agents.mkdir(parents=True)
    for name in ("lead", "coder", "tester"):
        (agents / f"{name}.md").write_text(f"---\nname: {name}\n---\nonly-{name}")
    (shared / "studios.yaml").write_text(
        "coordinator: lead\ndefault_studio: dev\nstudios:\n"
        "  dev: {director: lead, director_read_only: true, default_worker: coder, qa: tester, write_allowlist: [src/]}\n"
    )
    (folder / "release-gates.yaml").write_text("{}")
    ledger = root / "Artifacts/experience-feedback/ledger.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"id": "T1", "title": "probe", "allowed_paths": ["src/"]}))
    plan = plan_wave(root)
    assert plan["ok"]
    item = plan["selected_tickets"][0]
    assert item["director_role"] == "lead" and item["role_prompt"] == "only-coder"
    assert get_orchestrator_status(root)["coordination"]["roles"]["lead"]["read_only"]

    def reject(stage, ctx):
        assert stage == "verify" and ctx["read_only"] and ctx["allowed_paths"] == []
        assert ctx["role_prompt"] == "only-tester"
        return {"ok": True, "approved": False}

    assert not build_independent_verifier(root, step_executor=reject)(item, {})["ok"]
    assert run_wave(root, dry_run=False)["status"] == "no_executor_configured"
    assert not (folder / "orchestrator/state.json").exists()
    for bad_scope in (None, "src/", [""], ["../"], [".//./."], ["src/../docs"], ["docs/"]):
        ledger.write_text(json.dumps({"id": "bad", "allowed_paths": bad_scope}))
        assert not plan_wave(root)["ok"]
    ledger.write_text('\n'.join(json.dumps({"id": p, "allowed_paths": [p]}) for p in ("src/./x.py", "src/x.py")))
    conflict = plan_wave(root)
    assert len(conflict["selected_tickets"]) == 1
    assert conflict["selected_tickets"][0]["write_allowlist"] == ["src/x.py"]
    assert len(conflict["skipped_tickets"]) == 1
    ledger.write_text(json.dumps({"id": "T3", "role": "lead", "allowed_paths": ["src/"]}))
    assert not plan_wave(root)["ok"]
    ledger.write_text(json.dumps({"id": "T4", "allowed_paths": ["src/"]}))
    (agents / "coder.md").write_text("---\nname: coder\ntools: [read_file, run_command]\n---\nRead only")
    assert not plan_wave(root)["ok"]
    ledger.write_text(json.dumps({"id": "T2", "title": "probe"}))
    assert not plan_wave(root)["ok"]
    (folder / "studios.yaml").write_text("studios: {}")
    assert load_roster(root)["source"] == "project"
    assert not load_roster(root)["roles"]


def test_worktree_pool_merge_guard_and_rollback(tmp_path: Path) -> None:
    repo = tmp_path / "WtRepo"
    _init_git_repo(repo)

    wt = create_worktree(repo, "t1")
    assert wt["ok"] is True
    wt_path = Path(wt["worktree_path"])
    (wt_path / "src").mkdir()
    (wt_path / "src" / "ok.txt").write_text("hello\n", encoding="utf-8")

    # 未授权禁止合入；禁止合入 master
    assert merge_branch_to_integration(repo, wt["branch"], allow_local_merge=False)["status"] == "merge_not_authorized"
    assert merge_branch_to_integration(repo, wt["branch"], integration_branch="master", allow_local_merge=True)["status"] == "protected_branch_blocked"

    com = commit_worktree_changes(wt_path, "feat: t1", allowed_paths=["src/"])
    assert com["ok"] is True and com["commit_sha"]

    merged = merge_branch_to_integration(repo, wt["branch"], allow_local_merge=True)
    assert merged["ok"] is True and merged["before_sha"] != merged["after_sha"]

    rb = rollback_integration_branch(repo, "release/autopilot", merged["before_sha"])
    assert rb["ok"] is True
    assert remove_worktree(repo, wt_path, branch=wt["branch"], delete_branch=True)["ok"] is True


def test_worktree_extended_prefix_strip_and_parallel_create(tmp_path: Path) -> None:
    assert _strip_win_extended_prefix(r"\\?\C:\Temp\demo") == r"C:\Temp\demo"
    assert _strip_win_extended_prefix(r"\\?\UNC\srv\share\demo") == r"\\srv\share\demo"
    assert _strip_win_extended_prefix("C:/Temp/demo") == "C:/Temp/demo"

    repo = tmp_path / "ParallelWtRepo"
    _init_git_repo(repo)
    assert not (repo / ".game-agent" / "worktrees").exists()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: create_worktree(repo, f"t-{i}"), range(4)))

    assert all(r["ok"] is True for r in results), results
    for r in results:
        wt_str = str(r["worktree_path"])
        assert "//?/" not in wt_str and "\\\\?\\" not in wt_str
        assert remove_worktree(repo, wt_str, branch=r["branch"], delete_branch=True)["ok"] is True


def test_antigravity_sdk_executor_guard_and_missing_pkg(tmp_path: Path) -> None:
    proj = tmp_path / "SdkProj"
    (proj / "src").mkdir(parents=True)

    # 注入 mock runner 验证工具守卫拦截
    def mock_ok(stage: str, ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        guard = kwargs["guard"]
        assert guard("edit_file", {"Path": "src/a.cpp"})[0] is (stage != "plan")
        assert guard("edit_file", {"Path": "Content/Hero.uasset"})[0] is False
        assert guard("run_command", {"CommandLine": "git push origin --delete main"})[0] is False
        assert guard("run_command", {"CommandLine": "git branch -D feat/t1"})[0] is True
        return {"allowed_paths": ["src/"], "touched_paths": ["src/a.cpp"] if stage == "code" else []}

    exec_ok = build_antigravity_step_executor(proj, runner_fn=mock_ok)
    assert exec_ok("plan", {"project_root": proj.as_posix()})["allowed_paths"] == ["src/"]
    assert exec_ok("code", {"project_root": proj.as_posix(), "allowed_paths": ["src/"]})["touched_paths"] == ["src/a.cpp"]

    # 越权写入被二次拦截
    exec_bad = build_antigravity_step_executor(proj, runner_fn=lambda s, c, **kw: {"touched_paths": ["other/bad.cpp"]})
    with pytest.raises(PermissionError):
        exec_bad("code", {"project_root": proj.as_posix(), "allowed_paths": ["src/"]})

    # 未安装 google-antigravity 时给出清晰安装提示
    exec_real = build_antigravity_step_executor(proj)
    try:
        import google.antigravity  # noqa: F401
    except ImportError:
        with pytest.raises(RuntimeError, match="pip install google-antigravity"):
            exec_real("plan", {"project_root": proj.as_posix()})


def test_orchestrator_parallel_wave_signoff_escalation_and_cli(tmp_path: Path) -> None:
    repo = tmp_path / "OrchRepo"
    tickets = [
        {"id": "T-ART", "severity": "P0", "ice_score": 90, "owner_studio": "ui", "title": "制作整屏新 UI 界面", "status": "open"},
        {"id": "T-OK", "severity": "P1", "ice_score": 80, "owner_studio": "combat", "title": "修复战斗判定", "status": "open"},
        {"id": "T-CONF", "severity": "P2", "ice_score": 50, "owner_studio": "combat", "title": "同工作室顺延", "status": "open"},
    ]
    _write_sample_orchestrator_repo(repo, tickets=tickets, scores={"d1": 45, "d2": 45})

    events: list[str] = []

    def fake_exec(stage: str, ctx: dict[str, Any]) -> dict[str, Any]:
        if stage == "plan":
            return {"allowed_paths": ctx["allowed_paths"]}
        wt = Path(ctx["worktree_path"])
        rel_dir = ctx["allowed_paths"][0].rstrip("/")
        target = wt / rel_dir / "change.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("ok\n", encoding="utf-8")
        return {"touched_paths": [f"{rel_dir}/change.txt"]}

    dry = run_wave(repo, dry_run=True)
    assert dry["status"] == "dry_run"
    assert [t["id"] for t in dry["plan"]["selected_tickets"]] == ["T-ART", "T-OK"]
    assert any(s["id"] == "T-CONF" for s in dry["plan"]["skipped_tickets"])

    res = run_wave(
        repo,
        max_waves=1,
        allow_local_merge=True,
        step_executor=fake_exec,
        verifier=lambda _m: {"ok": True},
        independent_verifier=lambda _t, _r: {"ok": True},
        webhook_sender=lambda ev, _body: events.append(ev),
    )
    assert res["ok"] is True
    outcomes = {t["id"]: t["outcome"] for t in res["waves"][0]["tickets"]}
    assert outcomes["T-ART"] == "awaiting_art_signoff"
    assert outcomes["T-OK"] == "verified"
    assert "art_signoff_required" in events and "wave_completed" in events

    # Gate D 永不自动通过
    gates = evaluate_release_gates(repo, run_commands=False, state=get_orchestrator_status(repo))
    assert gates["gates"]["gate_d_release_human"]["status"] == "pending_human"

    # 人工批准审美后恢复队列，批准 RC 冻结与试玩完成
    app = approve_action(repo, ticket_id="T-ART", approve_art=True, approve_rc_freeze=True, resume_playtest=True)
    assert app["ok"] is True
    assert app["state"]["phase"] == "rc_freeze"
    assert app["state"]["tickets"]["T-ART"]["status"] == "requeued"

    # 新 CLI 子命令可用
    assert cli_main(["release-check", str(repo), "--json"]) == 0
    assert cli_main(["orchestrator-status", str(repo), "--json"]) == 0
    assert cli_main(["wave", str(repo), "--dry-run", "--json"]) == 0
    assert cli_main(["approve", str(repo), "--gate-d", "--json"]) == 0


def test_cli_executor_cmd_and_independent_verifier_and_webhook_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. CLI 命令构造（agy / claude / codex）与 worktree_path cwd 透传 + agy JSON 信封解包
    agy_plan = _build_cli_executor_cmd("agy", "agy.exe", "plan", "hi", stage_model="mock-planner", read_only=True)
    assert agy_plan == ["agy.exe", "-p", "hi", "--mode", "plan", "--output-format", "json", "--model", "mock-planner"]
    agy_code = _build_cli_executor_cmd("agy", "agy.exe", "code", "fix", read_only=False)
    assert agy_code == ["agy.exe", "-p", "fix", "--mode", "auto", "--output-format", "json", "--sandbox"]
    claude_cmd = _build_cli_executor_cmd("claude", "claude", "verify", "chk", stage_model="sonnet")
    assert claude_cmd == ["claude", "-p", "--output-format", "json", "--model", "sonnet"]
    codex_cmd = _build_cli_executor_cmd("codex", "codex", "code", "fix", stage_model="o3")
    assert codex_cmd == ["codex", "exec", "-", "-m", "o3"]

    from game_expert_agent.pipeline import build_preset_step_executor

    fake_bin = tmp_path / "agy.exe"
    fake_bin.write_text("", encoding="utf-8")
    fake_wt = tmp_path / "wt_sub"
    fake_wt.mkdir()
    captured_run: dict[str, Any] = {}

    class _FakeProc:
        returncode = 0
        stdout = json.dumps({"status": "SUCCESS", "response": '{"ok": true, "summary": "ok"}'})
        stderr = ""

    def fake_subproc_run(cmd: Any, **kwargs: Any) -> _FakeProc:
        captured_run["cmd"] = cmd
        captured_run["cwd"] = Path(kwargs["cwd"]).resolve()
        return _FakeProc()

    monkeypatch.setattr("game_expert_agent.pipeline.subprocess.run", fake_subproc_run)
    agy_exec = build_preset_step_executor("agy", tmp_path, binary=str(fake_bin))
    parsed_agy = agy_exec("verify", {"engine": "unreal", "worktree_path": str(fake_wt), "read_only": True})
    assert parsed_agy == {"ok": True, "summary": "ok"}
    assert captured_run["cwd"] == fake_wt.resolve()

    # 2. 独立复验器：静态 QA 通过 + 只读评审放行 / 拒绝 / 静态 QA 报错拦截
    proj = tmp_path / "VerifyProj"
    (proj / "src").mkdir(parents=True)
    (proj / "package.json").write_text(json.dumps({"dependencies": {"three": "0.170.0"}}), encoding="utf-8")
    (proj / "src" / "good.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (proj / "src" / "bad.ts").write_text("function animate() { const v = new THREE.Vector3(); }\n", encoding="utf-8")

    seen_ctx: dict[str, Any] = {}

    def approve_exec(stage: str, ctx: dict[str, Any]) -> dict[str, Any]:
        seen_ctx["stage"] = stage
        seen_ctx.update(ctx)
        return {"ok": True, "approved": True, "reason": "ok"}

    ver_ok = build_independent_verifier(proj, step_executor=approve_exec)
    res_ok = ver_ok({"qa_role": "ui-qa-inspector", "owner_studio": "ui", "title": "fix"}, {"touched_paths": ["src/good.ts"]})
    assert res_ok["ok"] is True
    assert seen_ctx["stage"] == "verify" and seen_ctx["read_only"] is True and seen_ctx["allowed_paths"] == []

    ver_reject = build_independent_verifier(proj, step_executor=lambda _s, _c: {"ok": False, "reason": "缺截图"})
    res_rej = ver_reject({"qa_role": "ui-qa-inspector", "title": "fix"}, {"touched_paths": ["src/good.ts"]})
    assert res_rej["ok"] is False and "缺截图" in res_rej["reason"]

    res_qa_fail = ver_ok({"qa_role": "ui-qa-inspector", "title": "fix"}, {"touched_paths": ["src/bad.ts"]})
    assert res_qa_fail["ok"] is False and res_qa_fail["qa_error_count"] > 0

    # 3. Webhook Bearer 鉴权头注入（mock urlopen 不触网）
    captured: dict[str, Any] = {}

    class _FakeResp:
        status = 200

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    def fake_urlopen(req: Any, timeout: int = 5) -> _FakeResp:
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        return _FakeResp()

    monkeypatch.setenv("TEST_WH_URL", "http://127.0.0.1:18080/api/orchestrator/webhook")
    monkeypatch.setenv("TEST_WH_TOKEN", "secret-tok-123")
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    wh_res = _emit_webhook(
        {
            "orchestrator_policy": {
                "webhook": {
                    "enabled": True,
                    "url_env": "TEST_WH_URL",
                    "token_env": "TEST_WH_TOKEN",
                    "events": ["wave_completed"],
                }
            }
        },
        "wave_completed",
        {"wave_id": "W1"},
    )
    assert wh_res["sent"] is True
    assert captured["auth"] == "Bearer secret-tok-123"

