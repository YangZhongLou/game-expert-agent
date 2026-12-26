from __future__ import annotations

from pathlib import Path

from game_expert_agent.qa_static import scan_file


def test_unity_qa_rules_and_ignore_markers(tmp_path: Path) -> None:
    cs = tmp_path / "Tick.cs"
    cs.write_text(
        "using UnityEditor;\n"
        "public class Tick {\n"
        "  public async void Go() {}\n"
        "  void Update() { var p = GameObject.Find(\"P\"); var l = items.ToList(); }\n"
        "}\n",
        encoding="utf-8",
    )
    rules = {f["rule"] for f in scan_file(cs, engine="unity")}
    assert {"runtime-using-unityeditor", "bare-async-void", "update-hotpath-lookup", "update-hotpath-gc"} <= rules

    # #if UNITY_EDITOR 与 game-agent:ignore 应放行
    cs.write_text(
        "#if UNITY_EDITOR\nusing UnityEditor;\n#endif\n"
        "public class Tick {\n"
        "  void Update() {\n"
        "    var p = GameObject.Find(\"P\"); // game-agent:ignore\n"
        "    // var x = GameObject.Find(\"comment\");\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    assert scan_file(cs, engine="unity") == []


def test_unreal_qa_rules(tmp_path: Path) -> None:
    cpp = tmp_path / "Enemy.cpp"
    cpp.write_text(
        '#include "UnrealEd.h"\n'
        "void AEnemy::Tick(float DeltaTime) {\n"
        "  UGameplayStatics::GetAllActorsOfClass(GetWorld(), AActor::StaticClass(), Actors);\n"
        "}\n",
        encoding="utf-8",
    )
    rules = {f["rule"] for f in scan_file(cpp, engine="unreal")}
    assert {"ue-runtime-editor-include", "ue-tick-hotpath-lookup"} <= rules

    hdr = tmp_path / "Enemy.h"
    hdr.write_text("class AEnemy {\n  AActor* RawTarget;\n};\n", encoding="utf-8")
    assert any(f["rule"] == "ue-raw-uobject-ptr" for f in scan_file(hdr, engine="unreal"))


def test_godot_and_cocos_qa_rules(tmp_path: Path) -> None:
    gd = tmp_path / "player.gd"
    gd.write_text("extends Node\nfunc _process(delta):\n\tvar n = get_node(\"A\")\n", encoding="utf-8")
    assert {f["rule"] for f in scan_file(gd, engine="godot")} == {"godot-process-hotpath-lookup"}

    ts = tmp_path / "Runner.ts"
    ts.write_text("export class Runner { update(dt: number) { const v = new Vec3(); find(\"A\"); } }\n", encoding="utf-8")
    rules = {f["rule"] for f in scan_file(ts, engine="cocos")}
    assert {"cocos-update-hotpath-alloc", "cocos-update-hotpath-lookup"} <= rules


def test_threejs_and_r3f_qa_rules(tmp_path: Path) -> None:
    scene = tmp_path / "scene.ts"
    scene.write_text(
        "import * as THREE from 'three';\n"
        "function animate() {\n"
        "  const v = new THREE.Vector3();\n"
        "  const g = new THREE.BoxGeometry(1,1,1);\n"
        "  scene.traverse(() => {});\n"
        "}\n",
        encoding="utf-8",
    )
    rules = {f["rule"] for f in scan_file(scene, engine="threejs")}
    assert {"three-hotpath-alloc", "three-hotpath-gpu-alloc", "three-hotpath-lookup", "three-missing-dispose"} <= rules

    r3f = tmp_path / "Spin.tsx"
    r3f.write_text(
        "export function Spin() { useFrame((_, d) => { setAngle((a) => a + d); }); }\n",
        encoding="utf-8",
    )
    assert any(f["rule"] == "r3f-useframe-setstate" for f in scan_file(r3f, engine="threejs"))


def test_generic_python_and_empty_catch(tmp_path: Path) -> None:
    py = tmp_path / "tool.py"
    py.write_text("try:\n    x = 1\nexcept:\n    pass\n", encoding="utf-8")
    assert any(f["rule"] == "python-bare-except-pass" for f in scan_file(py, engine="generic"))
