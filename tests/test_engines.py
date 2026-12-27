from __future__ import annotations

import json
from pathlib import Path

import pytest

from game_expert_agent.engines import (
    detect_engine,
    get_engine_adapter,
    list_engines,
    write_engine_manifest_template,
)
from game_expert_agent.engines.base import parse_generic_build_log
from game_expert_agent.profiler import profile_project, write_profile_yaml


def test_detect_and_profile_all_builtin_engines(tmp_path: Path) -> None:
    # Unity (must win over Cocos even on case-insensitive Windows filesystems)
    u = tmp_path / "UnityGame"
    (u / "Assets" / "Scripts").mkdir(parents=True)
    (u / "ProjectSettings").mkdir()
    (u / "Packages").mkdir()
    (u / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.62f3\n", encoding="utf-8")
    (u / "Packages" / "manifest.json").write_text(
        json.dumps({"dependencies": {"com.unity.ugui": "1.0.0", "com.unity.render-pipelines.universal": "14.0.0"}}),
        encoding="utf-8",
    )
    (u / "Assets" / "Scripts" / "Game.Runtime.asmdef").write_text(
        json.dumps({"name": "Game.Runtime", "references": [], "includePlatforms": []}), encoding="utf-8"
    )
    (u / "Assets" / "Scripts" / "Hero.cs").write_text("public class Hero {}\n", encoding="utf-8")
    (u / "settings").mkdir()  # 即使存在同名 settings/ 也绝不能误判成 Cocos

    prof_u = profile_project(u)
    assert prof_u["engine"] == "unity"
    assert prof_u["engine_version"] == "2022.3.62f3"
    assert prof_u["stack"]["render_pipeline"] == "urp"
    assert prof_u["detection"]["auto_hook"] is True
    assert prof_u["modules"][0]["name"] == "Game.Runtime"
    assert write_profile_yaml(prof_u, u).is_file()

    # Unreal
    ue = tmp_path / "UnrealGame"
    (ue / "Source" / "MyGame").mkdir(parents=True)
    (ue / "Config").mkdir()
    (ue / "MyGame.uproject").write_text(
        json.dumps({"EngineAssociation": "5.4", "Modules": [{"Name": "MyGame", "Type": "Runtime"}], "Plugins": [{"Name": "UnrealMCP", "Enabled": True}]}),
        encoding="utf-8",
    )
    (ue / "Source" / "MyGame" / "MyGame.Build.cs").write_text(
        'PublicDependencyModuleNames.AddRange(new string[] { "Core", "Engine" });\n', encoding="utf-8"
    )
    (ue / "Config" / "DefaultEngine.ini").write_text("r.DynamicGlobalIlluminationMethod=1\nr.Nanite.ProjectEnabled=True\n", encoding="utf-8")
    prof_ue = profile_project(ue)
    assert prof_ue["engine"] == "unreal"
    assert prof_ue["engine_version"] == "5.4"
    assert prof_ue["stack"]["nanite"] is True
    assert prof_ue["default_verify_channel"] == "L1_MCP"
    assert prof_ue["modules"][0]["references"] == ["Core", "Engine"]

    # Godot
    gd = tmp_path / "GodotGame"
    (gd / "addons" / "gut").mkdir(parents=True)
    (gd / "addons" / "gut" / "plugin.cfg").write_text("[plugin]\nname=\"GUT\"\n", encoding="utf-8")
    (gd / "project.godot").write_text(
        '[application]\nconfig/name="SpaceRun"\nconfig/features=PackedStringArray("4.3", "Forward Plus")\n[rendering]\nrenderer/rendering_method="forward_plus"\n',
        encoding="utf-8",
    )
    prof_gd = profile_project(gd)
    assert prof_gd["engine"] == "godot"
    assert prof_gd["engine_version"] == "4.3"
    assert "gut" in prof_gd["stack"]["test_runners"]

    # Cocos Creator
    cc = tmp_path / "CocosGame"
    (cc / "assets" / "scripts").mkdir(parents=True)
    (cc / "package.json").write_text(
        json.dumps({"name": "cocos-demo", "creator": {"version": "3.8.3"}, "scripts": {"build": "echo ok"}}),
        encoding="utf-8",
    )
    (cc / "tsconfig.json").write_text("{}", encoding="utf-8")
    (cc / "assets" / "scripts" / "main.ts").write_text("export const x = 1;\n", encoding="utf-8")
    prof_cc = profile_project(cc)
    assert prof_cc["engine"] == "cocos"
    assert prof_cc["engine_version"] == "3.8.3"
    assert prof_cc["cocos"]["major"] == "3.x"

    # Three.js / R3F
    th = tmp_path / "ThreeGame"
    (th / "src").mkdir(parents=True)
    (th / "package.json").write_text(
        json.dumps(
            {
                "name": "r3f-demo",
                "dependencies": {"three": "^0.170.0", "@react-three/fiber": "^8.17.0", "@dimforge/rapier3d": "^0.14.0"},
                "devDependencies": {"vite": "^6.0.0", "vitest": "^2.0.0", "typescript": "^5.7.0"},
            }
        ),
        encoding="utf-8",
    )
    (th / "src" / "main.tsx").write_text("export const ok = true;\n", encoding="utf-8")
    (th / "src" / "glow.frag").write_text("void main() {}\n", encoding="utf-8")
    prof_th = profile_project(th)
    assert prof_th["engine"] == "threejs"
    assert prof_th["sub_engine"] == "react-three-fiber"
    assert "rapier" in prof_th["stack"]["physics"]
    assert prof_th["stack"]["bundler"] == "vite"
    assert prof_th["threejs"]["shader_count"] == 1


def test_generic_sub_engines_and_plain_repo(tmp_path: Path) -> None:
    bevy = tmp_path / "BevyGame"
    bevy.mkdir()
    (bevy / "Cargo.toml").write_text('[dependencies]\nbevy = "0.14"\n', encoding="utf-8")
    prof_bevy = profile_project(bevy)
    assert prof_bevy["engine"] == "generic"
    assert prof_bevy["sub_engine"] == "bevy"
    assert prof_bevy["detection"]["auto_hook"] is True
    assert prof_bevy["generic"]["build_system"] == "cargo"

    defold = tmp_path / "DefoldGame"
    defold.mkdir()
    (defold / "game.project").write_text("[project]\ntitle = Demo\n", encoding="utf-8")
    _, det_defold = detect_engine(defold)
    assert det_defold.sub_engine == "defold"
    assert det_defold.auto_hook is True

    plain = tmp_path / "PlainPythonApp"
    plain.mkdir()
    (plain / "README.md").write_text("not a game\n", encoding="utf-8")
    _, det_plain = detect_engine(plain)
    assert det_plain.engine_id == "generic"
    assert det_plain.auto_hook is False


def test_custom_engine_manifest_and_external_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proj = tmp_path / "CustomEngineProj"
    proj.mkdir()
    manifest_path = write_engine_manifest_template(proj, template="cpp")
    assert manifest_path.is_file()
    with pytest.raises(FileExistsError):
        write_engine_manifest_template(proj, template="cpp")

    adapter, det = detect_engine(proj)
    assert adapter.engine_id == "generic"
    assert det.auto_hook is True
    assert det.sub_engine == "cpp-custom"

    # 测试本地自定义引擎插件加载
    ext_dir = tmp_path / "ext_engines"
    ext_dir.mkdir()
    (ext_dir / "my_engine.py").write_text(
        "from game_expert_agent.engines.base import EngineDetection, GuardrailSpec\n"
        "class MyEngineAdapter:\n"
        "    engine_id = 'myengine'\n"
        "    display_name = 'My Engine'\n"
        "    priority = 99\n"
        "    def detect(self, root):\n"
        "        ok = (root / 'myengine.cfg').is_file()\n"
        "        return EngineDetection(matched=ok, engine_id=self.engine_id, confidence=1.0 if ok else 0.0, auto_hook=ok)\n"
        "    def guardrail_spec(self, root): return GuardrailSpec()\n"
        "    def profile(self, root, **kw): return {'engine': 'myengine', 'engine_display_name': 'My Engine', 'engine_version': '1.0', 'project_root': root.as_posix(), 'project_name': root.name, 'executable': None, 'stack': {}, 'vcs': 'none', 'l1_mcp': [], 'default_verify_channel': 'L0_BATCHMODE', 'modules': [], 'stats': {'total_source_files': 0, 'module_count': 0, 'scan_duration_ms': 0.0}}\n"
        "    def inspect_lock(self, root): return {'status': 'free'}\n"
        "    def diagnose_log(self, root, log_path=None, max_errors=50): return {'ok': True, 'status': 'ok', 'compile_errors': [], 'warning_count': 0, 'log_path': None}\n"
        "    def batch_check(self, root, mode='compile', **kw): return {'ok': True, 'status': 'ok'}\n"
        "    def qa_scan(self, root, files, **kw): return {'ok': True, 'error_count': 0, 'warning_count': 0, 'findings': [], 'defects': []}\n"
        "    def select_packs(self, profile): return ['common/core']\n"
        "ENGINE_ADAPTERS = {'myengine': MyEngineAdapter}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GAME_AGENT_ENGINES_DIR", str(ext_dir))
    ids = {e["engine_id"] for e in list_engines()}
    assert {"unity", "unreal", "godot", "cocos", "threejs", "generic", "myengine"} <= ids

    custom_proj = tmp_path / "MyEngGame"
    custom_proj.mkdir()
    (custom_proj / "myengine.cfg").write_text("ok=1\n", encoding="utf-8")
    assert detect_engine(custom_proj)[0].engine_id == "myengine"
    assert get_engine_adapter("myengine").display_name == "My Engine"


def test_parse_generic_build_log_multi_compiler() -> None:
    log = "\n".join(
        [
            "Assets/Bug.cs(2,3): error CS1002: ; expected",
            "Source/Foo.cpp(12): error C2065: 'x': undeclared identifier",
            "src/render.cpp:44:9: error: expected ';' before '}'",
            "src/scene.ts:10:5 - error TS2322: Type 'string' is not assignable to type 'number'.",
            "error[E0308]: mismatched types",
            " --> src/main.rs:8:12",
            "SCRIPT ERROR: Invalid get index 'hp'",
            "   at: res://scripts/player.gd:15",
            "warning: unused variable",
        ]
    )
    res = parse_generic_build_log(log)
    assert res["ok"] is False
    assert res["status"] == "compile_error"
    codes = {e["code"] for e in res["compile_errors"]}
    assert {"CS1002", "C2065", "ERROR", "TS2322", "E0308", "GODOT"} <= codes
    assert res["warning_count"] >= 1

    crash = parse_generic_build_log("Caught fatal signal - signo:11 code:1\nSIGSEGV\n")
    assert crash["status"] == "native_crash"


def test_unity_log_reload_clears_prior_errors_and_licensing() -> None:
    from game_expert_agent.engines.unity import parse_editor_log_text

    recovered = parse_editor_log_text(
        "Initialize engine version: 2022.3.62f3\n"
        "Assets/A.cs(1,1): error CS1002: ; expected\n"
        "Completed reload, in  1.234 seconds\n"
    )
    assert recovered["ok"] is True
    assert recovered["resolved_earlier_errors"] is True

    lic = parse_editor_log_text("IPC channel to LicensingClient doesn't exist (return code 199)")
    assert lic["ok"] is False
    assert lic["status"] == "licensing_error"


def test_threejs_batch_check_missing_toolchain_returns_engine_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    three = tmp_path / "ThreeNoNode"
    three.mkdir()
    (three / "package.json").write_text(
        json.dumps({"dependencies": {"three": "0.170.0"}, "scripts": {"build": "vite build"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("game_expert_agent.engines.threejs.shutil.which", lambda _name: None)
    res = get_engine_adapter("threejs").batch_check(three, mode="compile")
    assert res["ok"] is False
    assert res["status"] == "engine_not_found"


def test_parse_generic_build_log_ue_linker_uht_and_clang_fatal() -> None:
    log = "\n".join(
        [
            "MyActor.cpp.obj : error LNK2019: unresolved external symbol \"void Foo(void)\" (?Foo@@YAXXZ)",
            "LINK : fatal error LNK1120: 1 unresolved externals",
            "D:/Proj/Source/MyGame/MyActor.h(25): Error: Unrecognized type 'UFakeType'",
            "Source/Foo.cpp(12,5): error C2065: 'x': undeclared identifier",
            "src/foo.cpp:1:10: fatal error: 'bar.h' file not found",
        ]
    )
    res = parse_generic_build_log(log)
    assert res["ok"] is False
    assert res["status"] == "compile_error"
    assert res["native_crash_lines"] == []
    by_code = {e["code"]: e for e in res["compile_errors"]}
    assert {"LNK2019", "LNK1120", "UHT", "C2065", "ERROR"} <= set(by_code.keys())
    assert by_code["UHT"]["line"] == 25
    assert by_code["C2065"]["column"] == 5

    ue_fatal = parse_generic_build_log("Fatal error: [File:D:/UE/Engine/Source/Runtime/Core/Public/HAL/MallocBinned2.h]\n")
    assert ue_fatal["status"] == "native_crash"


def test_unreal_root_discovery_priority_and_exe_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from game_expert_agent.engines import unreal as ue_mod

    monkeypatch.delenv("UNREAL_ENGINE_DIR", raising=False)
    monkeypatch.setattr(ue_mod, "_read_windows_ue_registry_builds", lambda: {})

    # 1. LauncherInstalled.dat
    launcher_root = tmp_path / "LauncherUE54"
    (launcher_root / "Engine" / "Build" / "BatchFiles").mkdir(parents=True)
    dat_file = tmp_path / "LauncherInstalled.dat"
    dat_file.write_text(
        json.dumps({"InstallationList": [{"AppName": "UE_5.4", "InstallLocation": str(launcher_root)}]}),
        encoding="utf-8",
    )
    assert ue_mod._read_launcher_installed_engines(dat_file)["5.4"] == str(launcher_root)
    assert ue_mod._find_unreal_root("5.4", launcher_dat=dat_file) == launcher_root

    # 2. 注册表 GUID 优先于 Launcher
    reg_root = tmp_path / "SourceBuildGUID"
    (reg_root / "Engine" / "Build" / "BatchFiles").mkdir(parents=True)
    monkeypatch.setattr(ue_mod, "_read_windows_ue_registry_builds", lambda: {"{AAA-BBB}": str(reg_root)})
    assert ue_mod._find_unreal_root("{aaa-bbb}", launcher_dat=dat_file) == reg_root

    # 3. 源码版祖先目录优先于注册表
    src_root = tmp_path / "UESourceRepo"
    (src_root / "Engine" / "Build" / "BatchFiles").mkdir(parents=True)
    nested_proj = src_root / "Games" / "Demo"
    nested_proj.mkdir(parents=True)
    assert ue_mod._find_unreal_root("{aaa-bbb}", project_root=nested_proj, launcher_dat=dat_file) == src_root

    # 4. 环境变量 UNREAL_ENGINE_DIR 最高优先级 + exe 路径归一化
    env_root = tmp_path / "EnvUE"
    exe_file = env_root / "Engine" / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe"
    exe_file.parent.mkdir(parents=True)
    exe_file.write_text("", encoding="utf-8")
    assert ue_mod._resolve_ue_root_from_executable(exe_file) == env_root
    monkeypatch.setenv("UNREAL_ENGINE_DIR", str(exe_file))
    assert ue_mod._find_unreal_root("{aaa-bbb}", project_root=nested_proj, launcher_dat=dat_file) == env_root


def test_unreal_ue4_ue5_targets_stack_packs_and_runtime_is_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from game_expert_agent.engines import unreal as ue_mod

    monkeypatch.delenv("UNREAL_ENGINE_DIR", raising=False)
    monkeypatch.setattr(ue_mod, "_read_windows_ue_registry_builds", lambda: {})
    monkeypatch.setattr(ue_mod, "_read_launcher_installed_engines", lambda _dat=None: {})

    ue4_root = tmp_path / "UE4_27"
    ue4_cmd = ue4_root / "Engine" / "Binaries" / "Win64" / "UE4Editor-Cmd.exe"
    ue5_root = tmp_path / "UE5_4"
    ue5_cmd = ue5_root / "Engine" / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe"
    if __import__("sys").platform == "darwin":
        ue4_cmd = ue4_root / "Engine" / "Binaries" / "Mac" / "UE4Editor-Cmd"
        ue5_cmd = ue5_root / "Engine" / "Binaries" / "Mac" / "UnrealEditor-Cmd"
    elif __import__("sys").platform != "win32":
        ue4_cmd = ue4_root / "Engine" / "Binaries" / "Linux" / "UE4Editor-Cmd"
        ue5_cmd = ue5_root / "Engine" / "Binaries" / "Linux" / "UnrealEditor-Cmd"
    ue4_cmd.parent.mkdir(parents=True)
    ue4_cmd.write_text("", encoding="utf-8")
    ue5_cmd.parent.mkdir(parents=True)
    ue5_cmd.write_text("", encoding="utf-8")
    assert ue_mod._resolve_editor_cmd(ue4_root) == ue4_cmd
    assert ue_mod._resolve_editor_cmd(ue5_root) == ue5_cmd

    proj = tmp_path / "RealUE"
    (proj / "Source" / "RealGame").mkdir(parents=True)
    (proj / "Plugins" / "UnLua").mkdir(parents=True)
    (proj / "Config").mkdir(parents=True)
    (proj / "RealUE.uproject").write_text(
        json.dumps(
            {
                "EngineAssociation": "5.4",
                "Modules": [{"Name": "RealGame", "Type": "Runtime"}],
                "Plugins": [
                    {"Name": "GameplayAbilities", "Enabled": True},
                    {"Name": "EnhancedInput", "Enabled": True},
                    {"Name": "UnLua", "Enabled": True},
                ],
            }
        ),
        encoding="utf-8",
    )
    (proj / "Source" / "CustomGameEditor.Target.cs").write_text("public class CustomGameEditorTarget {}\n", encoding="utf-8")
    (proj / "Source" / "CustomGameServer.Target.cs").write_text("public class CustomGameServerTarget {}\n", encoding="utf-8")
    (proj / "Source" / "RealGame" / "RealGame.Build.cs").write_text(
        'public class RealGame {\n  void f() {\n    if (Target.bBuildEditor) { PrivateDependencyModuleNames.AddRange(new string[] { "UnrealEd", "Niagara" }); }\n  }\n}\n',
        encoding="utf-8",
    )
    (proj / "Config" / "DefaultEngine.ini").write_text(
        "[/Script/LiveCoding.LiveCodingSettings]\nbEnabled=True\n",
        encoding="utf-8",
    )

    prof = profile_project(proj)
    assert prof["unreal"]["targets"] == ["CustomGameEditor", "CustomGameServer"]
    assert prof["unreal"]["editor_target"] == "CustomGameEditor"
    assert prof["unreal"]["live_coding_enabled"] is True
    assert prof["stack"]["gas"] is True
    assert prof["stack"]["enhanced_input"] is True
    assert prof["stack"]["niagara"] is True
    assert prof["stack"]["networking"] is True
    assert prof["stack"]["scripting_plugins"] == ["unlua"]
    # Runtime 模块即使在 bBuildEditor 下引用 UnrealEd，也必须保持 is_editor=False
    real_mod = next(m for m in prof["modules"] if m["name"] == "RealGame")
    assert real_mod["is_editor"] is False

    adapter = get_engine_adapter("unreal")
    assert adapter.select_packs(prof) == [
        "common/core",
        "unreal/core",
        "unreal/gas-network",
        "unreal/scripting",
    ]


def test_unreal_automation_results_and_batch_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from game_expert_agent.engines import unreal as ue_mod

    # 1. index.json 解析
    report_dir = tmp_path / "ue_report"
    report_dir.mkdir()
    (report_dir / "index.json").write_text(
        json.dumps(
            {
                "totalDuration": 1.25,
                "tests": [
                    {"fullTestPath": "Project.Combat.Pass", "testDisplayName": "Pass", "state": "Success", "duration": 0.5, "entries": []},
                    {
                        "fullTestPath": "Project.Combat.Fail",
                        "testDisplayName": "Fail",
                        "state": "Fail",
                        "duration": 0.75,
                        "entries": [
                            {"event": {"type": "Error", "message": "Expected 10 got 5"}, "filename": "CombatTest.cpp", "lineNumber": 42}
                        ],
                    },
                    {"fullTestPath": "Project.Combat.Skip", "testDisplayName": "Skip", "state": "Skipped", "duration": 0.0, "entries": []},
                ],
            }
        ),
        encoding="utf-8",
    )
    parsed = ue_mod.parse_unreal_automation_results(report_dir=report_dir)
    assert parsed["ok"] is True
    assert parsed["status"] == "test_failed"
    assert parsed["summary"] == {"total": 3, "passed": 1, "failed": 1, "skipped": 1, "duration_sec": 1.25}
    fail_case = next(c for c in parsed["cases"] if c["name"] == "Fail")
    assert fail_case["result"] == "Failed"
    assert "CombatTest.cpp:42" in fail_case["message"]

    # 2. 日志回退解析 + 缺失状态
    fallback_log = tmp_path / "ue_test.log"
    fallback_log.write_text(
        "Test Completed. Result={Success} Name={Smoke} Path={Project.Smoke}\n"
        "Test Completed. Result={Failed} Name={Dmg} Path={Project.Dmg}\n",
        encoding="utf-8",
    )
    fb = ue_mod.parse_unreal_automation_results(report_dir=tmp_path / "empty_dir", log_path=fallback_log)
    assert fb["ok"] is True and fb["summary"]["passed"] == 1 and fb["summary"]["failed"] == 1
    assert ue_mod.parse_unreal_automation_results(report_dir=tmp_path / "empty_dir")["status"] == "results_missing"

    # 3. batch_check 编辑器运行拦截、allow_running_editor 放行、compile 目标与 test 报告
    proj = tmp_path / "BatchUE"
    (proj / "Source").mkdir(parents=True)
    (proj / "Config").mkdir(parents=True)
    (proj / "BatchUE.uproject").write_text(json.dumps({"EngineAssociation": "5.4"}), encoding="utf-8")
    (proj / "Source" / "RealTargetEditor.Target.cs").write_text("", encoding="utf-8")
    (proj / "Config" / "DefaultEngine.ini").write_text(
        "[/Script/LiveCoding.LiveCodingSettings]\nbEnabled=True\n", encoding="utf-8"
    )
    ue_root = tmp_path / "FakeUE54"
    ubt = ue_mod._resolve_ubt_script(ue_root)
    editor_cmd = ue_mod._resolve_editor_cmd(ue_root)
    ubt.parent.mkdir(parents=True, exist_ok=True)
    ubt.write_text("", encoding="utf-8")
    editor_cmd.parent.mkdir(parents=True, exist_ok=True)
    editor_cmd.write_text("", encoding="utf-8")

    monkeypatch.setattr(ue_mod, "list_process_pids", lambda names: [1234] if any("editor" in n.lower() for n in names) else [])
    adapter = get_engine_adapter("unreal")
    blocked = adapter.batch_check(proj, mode="compile", executable=ue_root)
    assert blocked["ok"] is False
    assert blocked["status"] == "blocked_by_running_editor"
    assert "Live Coding" in blocked["recommendation"]

    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str] | str, _cwd: Path, _timeout: int, **_kw: Any) -> tuple[int, bool, float, str, str]:
        assert isinstance(cmd, list)
        captured_cmds.append(cmd)
        for arg in cmd:
            if arg.startswith("-ReportExportPath="):
                out_dir = Path(arg.split("=", 1)[1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "index.json").write_text(
                    json.dumps(
                        {
                            "tests": [
                                {"fullTestPath": "Project.A", "testDisplayName": "A", "state": "Fail", "duration": 0.1, "entries": []}
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
        return 0, False, 0.2, "", ""

    monkeypatch.setattr(ue_mod, "run_subprocess", fake_run)
    (proj / ".game-agent").mkdir(parents=True, exist_ok=True)
    (proj / ".game-agent" / "engine.yaml").write_text("allow_running_editor: true\n", encoding="utf-8")

    comp = adapter.batch_check(proj, mode="compile", executable=ue_root)
    assert comp["ok"] is True
    assert captured_cmds[0][1] == "RealTargetEditor"

    test_res = adapter.batch_check(proj, mode="test", executable=ue_root, test_filter="Project.Combat")
    assert test_res["ok"] is False
    assert test_res["status"] == "test_failed"
    assert any(a.startswith("-ReportExportPath=") for a in captured_cmds[1])
    assert test_res["test_results"]["summary"]["failed"] == 1
