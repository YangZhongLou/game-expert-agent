from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from game_expert_agent.qa_static import _parse_svn_diff_stats, scan_file, scan_touched_files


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
        "  ConstructorHelpers::FObjectFinder<UStaticMesh> Mesh(TEXT(\"/Game/M\"));\n"
        "}\n"
        "void AEnemy::BeginPlay() {\n"
        "  ConstructorHelpers::FClassFinder<AActor> Cls(TEXT(\"/Game/BP\"));\n"
        "}\n"
        "AEnemy::AEnemy() {\n"
        "  ConstructorHelpers::FObjectFinder<UStaticMesh> OkMesh(TEXT(\"/Game/M\"));\n"
        "}\n",
        encoding="utf-8",
    )
    findings = scan_file(cpp, engine="unreal")
    rules = [f["rule"] for f in findings]
    assert "ue-runtime-editor-include" in rules
    assert "ue-tick-hotpath-lookup" in rules
    # 构造函数放行、BeginPlay 触发、Tick 内不重复报 ue-constructor-helper-outside-ctor
    assert rules.count("ue-constructor-helper-outside-ctor") == 1
    ctor_finding = next(f for f in findings if f["rule"] == "ue-constructor-helper-outside-ctor")
    assert ctor_finding["line"] == 7

    hdr = tmp_path / "Enemy.h"
    hdr.write_text(
        '#include "CoreMinimal.h"\n'
        '#include "Enemy.generated.h"\n'
        '// #include "CommentedOut.h"\n'
        '#include "LateInclude.h"\n'
        "class AEnemy {\n"
        "  AActor* RawTarget;\n"
        "};\n",
        encoding="utf-8",
    )
    hdr_findings = scan_file(hdr, engine="unreal")
    assert any(f["rule"] == "ue-raw-uobject-ptr" for f in hdr_findings)
    late_inc = [f for f in hdr_findings if f["rule"] == "ue-generated-include-not-last"]
    assert len(late_inc) == 1 and late_inc[0]["line"] == 4

    ok_hdr = tmp_path / "OkEnemy.h"
    ok_hdr.write_text('#include "CoreMinimal.h"\n#include "OkEnemy.generated.h"\n// #include "Ignored.h"\n', encoding="utf-8")
    assert not any(f["rule"] == "ue-generated-include-not-last" for f in scan_file(ok_hdr, engine="unreal"))

    runtime_build = tmp_path / "MyGame.Build.cs"
    runtime_build.write_text(
        "public class MyGame {\n"
        "  public MyGame() {\n"
        '    PrivateDependencyModuleNames.AddRange(new string[] { "Core", "UnrealEd" });\n'
        "    if (Target.bBuildEditor) {\n"
        '      PrivateDependencyModuleNames.Add("AssetTools");\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    bcs_findings = [f for f in scan_file(runtime_build, engine="unreal") if f["rule"] == "ue-buildcs-runtime-editor-dep"]
    assert len(bcs_findings) == 1 and bcs_findings[0]["line"] == 3

    editor_build = tmp_path / "MyGameEditor.Build.cs"
    editor_build.write_text(
        "public class MyGameEditor {\n"
        '  public MyGameEditor() { PrivateDependencyModuleNames.Add("UnrealEd"); }\n'
        "}\n",
        encoding="utf-8",
    )
    assert not any(f["rule"] == "ue-buildcs-runtime-editor-dep" for f in scan_file(editor_build, engine="unreal"))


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


def test_long_method_and_deep_nesting(tmp_path: Path) -> None:
    # C# >80 行方法触发 long-method；<=80 行不触发
    body_81 = "\n".join(f"        int v{i} = {i};" for i in range(80))
    cs_long = tmp_path / "Long.cs"
    cs_long.write_text(f"public class Long {{\n    public void Big() {{\n{body_81}\n    }}\n}}\n", encoding="utf-8")
    assert any(f["rule"] == "long-method" and f["severity"] == "warning" for f in scan_file(cs_long, engine="unity"))

    body_short = "\n".join(f"        int v{i} = {i};" for i in range(10))
    cs_short = tmp_path / "Short.cs"
    cs_short.write_text(f"public class Short {{\n    public void Small() {{\n{body_short}\n    }}\n}}\n", encoding="utf-8")
    assert scan_file(cs_short, engine="unity") == []

    # C# K&R 与 Allman 4 层控制流嵌套触发 deep-nesting；3 层 + 多行对象初始化器不误报
    cs_kr = tmp_path / "NestKr.cs"
    cs_kr.write_text(
        "public class NestKr {\n"
        "  public void Run(bool a, bool b, bool c, bool d) {\n"
        "    if (a) {\n"
        "      if (b) {\n"
        "        if (c) {\n"
        "          if (d) { return; }\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    assert any(f["rule"] == "deep-nesting" for f in scan_file(cs_kr, engine="unity"))

    cs_allman = tmp_path / "NestAllman.cs"
    cs_allman.write_text(
        "public class NestAllman\n{\n"
        "  public void Run(bool a, bool b, bool c, bool d)\n  {\n"
        "    if (a)\n    {\n"
        "      if (b)\n      {\n"
        "        if (c)\n        {\n"
        "          if (d) // game-agent:ignore\n          {\n"
        "            return;\n"
        "          }\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    # 忽略标记挂在 Allman 风格控制头行时应准确抑制
    assert not any(f["rule"] == "deep-nesting" for f in scan_file(cs_allman, engine="unity"))
    cs_allman_no_ign = tmp_path / "NestAllman2.cs"
    cs_allman_no_ign.write_text(cs_allman.read_text(encoding="utf-8").replace(" // game-agent:ignore", ""), encoding="utf-8")
    assert any(f["rule"] == "deep-nesting" for f in scan_file(cs_allman_no_ign, engine="unity"))

    cs_init = tmp_path / "InitOk.cs"
    cs_init.write_text(
        "public class InitOk {\n"
        "  public void Run(bool a, bool b, bool c) {\n"
        "    if (a) {\n"
        "      if (b) {\n"
        "        if (c) {\n"
        "          var obj = new Item {\n"
        "            Id = 1,\n"
        "          };\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    assert not any(f["rule"] == "deep-nesting" for f in scan_file(cs_init, engine="unity"))

    # Python 多行签名 >80 行函数与 4 层嵌套
    py_body = "\n".join(f"    v{i} = {i}" for i in range(80))
    py_long = tmp_path / "long_mod.py"
    py_long.write_text(
        "def big(\n"
        "    a: int,\n"
        "    b: int,\n"
        ") -> int:\n"
        f"{py_body}\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    assert any(f["rule"] == "long-method" for f in scan_file(py_long, engine="generic"))

    py_nest = tmp_path / "nest.py"
    py_nest.write_text(
        "def deep(a, b, c, d):\n"
        "    if a:\n"
        "        if b:\n"
        "            if c:\n"
        "                if d:\n"
        "                    return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    assert any(f["rule"] == "deep-nesting" for f in scan_file(py_nest, engine="generic"))

    py_ok = tmp_path / "ok.py"
    py_ok.write_text(
        "def ok(a, b, c):\n"
        "    if a:\n"
        "        if b:\n"
        "            if c:\n"
        "                return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    assert not any(f["rule"] == "deep-nesting" for f in scan_file(py_ok, engine="generic"))


def test_commented_out_code_and_dead_branch(tmp_path: Path) -> None:
    cs = tmp_path / "Old.cs"
    cs.write_text(
        "public class Old {\n"
        "  /// <summary>\n"
        "  /// 说明文档第一行\n"
        "  /// 说明文档第二行\n"
        "  /// 说明文档第三行\n"
        "  /// 说明文档第四行\n"
        "  /// </summary>\n"
        "  public void Demo() {\n"
        "    // var a = 1;\n"
        "    // var b = 2;\n"
        "    // if (a < b) {\n"
        "    //   DoOld(a);\n"
        "    // }\n"
        "    if (false) { DoOld(0); }\n"
        "    while (true) { break; }\n"
        "  }\n"
        "  private void DoOld(int x) {}\n"
        "}\n",
        encoding="utf-8",
    )
    rules = [f["rule"] for f in scan_file(cs, engine="unity")]
    assert rules.count("commented-out-code") == 1
    assert rules.count("dead-branch") == 1

    # 纯说明性中文/英文注释不应触发 commented-out-code
    prose = tmp_path / "Prose.cs"
    prose.write_text(
        "// 这里是一段业务背景说明，解释为什么采用缓存策略\n"
        "// 当场景切换时对象池会自动清空不需要手动回收\n"
        "// 注意不要在初始化之前访问单例对象否则可能为空\n"
        "// 如果后续需要支持多场景叠加可以扩展生命周期钩子\n"
        "// 参考文档 https://example.com/design\n"
        "// 以上说明仅用于团队交接\n"
        "public class Prose {}\n",
        encoding="utf-8",
    )
    assert scan_file(prose, engine="unity") == []

    # Python dead-branch（while True 与 #if 0 不误报）
    py = tmp_path / "dead.py"
    py.write_text("if False:\n    x = 1\nwhile True:\n    break\n", encoding="utf-8")
    assert [f["rule"] for f in scan_file(py, engine="generic")] == ["dead-branch"]

    cpp = tmp_path / "pp.cpp"
    cpp.write_text("#if 0\nint x = 1;\n#endif\n", encoding="utf-8")
    assert not any(f["rule"] == "dead-branch" for f in scan_file(cpp, engine="unreal"))


def test_unused_private_method_respects_engine_callbacks(tmp_path: Path) -> None:
    cs = tmp_path / "Hero.cs"
    cs.write_text(
        "public class Hero {\n"
        "  private Hero() {}\n"
        "  private void Awake() { UsedHelper(); }\n"
        "  private void Start() { StartCoroutine(\"CoroName\"); }\n"
        "  private void Update() {}\n"
        "  private void OnDestroy() {}\n"
        "  private void OnTriggerEnter(object other) {}\n"
        "  [ContextMenu(\"Debug\")]\n"
        "  private void EditorAction() {}\n"
        "  private void UsedHelper() {}\n"
        "  private void CoroName() {}\n"
        "  private void DeadPrivate() {}\n"
        "}\n",
        encoding="utf-8",
    )
    unused = [f for f in scan_file(cs, engine="unity") if f["rule"] == "unused-private-method"]
    assert len(unused) == 1
    assert "DeadPrivate" in unused[0]["message"]

    # partial class 整文件跳过，防止跨文件误报
    partial_cs = tmp_path / "PartialHero.cs"
    partial_cs.write_text("public partial class Hero {\n  private void OnlyInOtherPart() {}\n}\n", encoding="utf-8")
    assert not any(f["rule"] == "unused-private-method" for f in scan_file(partial_cs, engine="unity"))

    # TypeScript 孤立 private 方法告警，带装饰器与已引用方法放行
    ts = tmp_path / "Comp.ts"
    ts.write_text(
        "class Comp {\n"
        "  private used() {}\n"
        "  @Bound\n"
        "  private decorated() {}\n"
        "  private orphan() {}\n"
        "  run() { this.used(); }\n"
        "}\n",
        encoding="utf-8",
    )
    ts_unused = [f for f in scan_file(ts, engine="cocos") if f["rule"] == "unused-private-method"]
    assert len(ts_unused) == 1
    assert "orphan" in ts_unused[0]["message"]


def test_scan_touched_files_tracks_ignored_rules_and_git_diff_stats(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "DiffGame"
    (repo / "src").mkdir(parents=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", repo.as_posix())
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)

    cs = repo / "src" / "EventHost.cs"
    cs.write_text("public class EventHost {\n  public void OldLine() {}\n}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # 修改已有文件并忽略行级 + 文件级事件订阅告警
    cs.write_text(
        "public class EventHost {\n"
        "  void Update() {\n"
        "    var p = GameObject.Find(\"P\"); // game-agent:ignore\n"
        "  }\n"
        "  void Hook() {\n"
        "    OnChanged += Handle; // game-agent:ignore\n"
        "  }\n"
        "  void Handle() {}\n"
        "}\n",
        encoding="utf-8",
    )
    # 新增未跟踪 Three.js 文件并忽略 three-missing-dispose
    ts = repo / "src" / "extra.ts"
    ts.write_text("export const geo = new THREE.BoxGeometry(1, 1, 1); // game-agent:ignore\n", encoding="utf-8")

    res_cs = scan_touched_files(repo, ["src/EventHost.cs"], engine="unity")
    assert res_cs["ok"] is True
    assert "update-hotpath-lookup" in res_cs["ignored_rules"]
    assert "unmatched-event-subscribe" in res_cs["ignored_rules"]
    assert res_cs["ignored_count"] == 2
    assert res_cs["diff_stats"] is not None
    assert res_cs["diff_stats"]["vcs"] == "git"
    assert res_cs["diff_stats"]["added"] > 0
    assert res_cs["diff_stats"]["deleted"] > 0

    res_ts = scan_touched_files(repo, ["src/EventHost.cs", "src/extra.ts"], engine="threejs")
    assert "three-missing-dispose" in res_ts["ignored_rules"]
    assert res_ts["diff_stats"] is not None
    files = {row["file"]: row for row in res_ts["diff_stats"]["files"]}
    assert files["src/extra.ts"]["added"] == 1
    assert files["src/extra.ts"]["deleted"] == 0

    # SVN diff 文本解析单元测试（不依赖本机安装 svn）
    svn_diff = (
        "Index: Assets/Scripts/Foo.cs\n"
        "===================================================================\n"
        "--- Assets/Scripts/Foo.cs\t(revision 10)\n"
        "+++ Assets/Scripts/Foo.cs\t(working copy)\n"
        "@@ -1,3 +1,4 @@\n"
        " public class Foo {\n"
        "-  int oldVal = 1;\n"
        "+  int newVal = 2;\n"
        "+  int extra = 3;\n"
        " }\n"
    )
    parsed = _parse_svn_diff_stats(svn_diff)
    assert parsed == {
        "vcs": "svn",
        "added": 2,
        "deleted": 1,
        "net": 1,
        "files": [{"file": "Assets/Scripts/Foo.cs", "added": 2, "deleted": 1, "net": 1}],
    }
