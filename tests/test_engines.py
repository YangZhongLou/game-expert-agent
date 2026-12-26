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
