"""跨引擎可复跑评测集（Benchmark）：覆盖 Unity / Unreal / Godot / Cocos / Three.js / Custom Engine。"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from game_expert_agent.pipeline import (
    available_preset_executors,
    build_preset_step_executor,
    build_shell_step_executor,
    run_autonomous_task,
)

_UNITY_RUNTIME_ASMDEF = json.dumps(
    {
        "name": "Bench.Runtime",
        "references": [],
        "includePlatforms": [],
        "excludePlatforms": [],
        "autoReferenced": True,
        "noEngineReferences": False,
    },
    indent=2,
)
_UNITY_EDITOR_TESTS_ASMDEF = json.dumps(
    {
        "name": "Bench.EditorTests",
        "references": ["Bench.Runtime", "UnityEngine.TestRunner", "UnityEditor.TestRunner"],
        "includePlatforms": ["Editor"],
        "excludePlatforms": [],
        "overrideReferences": True,
        "precompiledReferences": ["nunit.framework.dll"],
        "autoReferenced": False,
        "defineConstraints": ["UNITY_INCLUDE_TESTS"],
        "noEngineReferences": False,
    },
    indent=2,
)

_CASES: tuple[dict[str, Any], ...] = (
    # ---- Unity (4) ----
    {
        "case_id": "unity-compile-cs1002",
        "engine": "unity",
        "category": "compile_fix",
        "task": "Fix CS1002 compile error in DamageCalculator.Compute and keep armor clamped >= 0.",
        "allow_paths": ["Assets/Scripts"],
        "target_rel": "Assets/Scripts/DamageCalculator.cs",
        "test_rel": "Assets/Tests/Editor/DamageCalculatorTests.cs",
        "broken_code": (
            "using System;\n\n"
            "namespace Bench\n{\n"
            "    public static class DamageCalculator\n    {\n"
            "        public static int Compute(int baseDamage, int armor)\n        {\n"
            "            return Math.Max(0, baseDamage - armor)\n"
            "        }\n    }\n}\n"
        ),
        "reference_code": (
            "using System;\n\n"
            "namespace Bench\n{\n"
            "    public static class DamageCalculator\n    {\n"
            "        public static int Compute(int baseDamage, int armor)\n        {\n"
            "            return Math.Max(0, baseDamage - armor);\n"
            "        }\n    }\n}\n"
        ),
        "test_code": (
            "using NUnit.Framework;\n\n"
            "namespace Bench.Tests\n{\n"
            "    public class DamageCalculatorTests\n    {\n"
            "        [Test] public void Normal() { Assert.AreEqual(7, DamageCalculator.Compute(10, 3)); }\n"
            "        [Test] public void Clamp() { Assert.AreEqual(0, DamageCalculator.Compute(5, 10)); }\n"
            "    }\n}\n"
        ),
        "required_tokens": ("Math.Max(0",),
        "require_semicolon_return": True,
    },
    {
        "case_id": "unity-update-gc-hotpath",
        "engine": "unity",
        "category": "performance_qa",
        "task": "Eliminate GameObject.Find and LINQ GC allocations inside EnemyScanner.Update.",
        "allow_paths": ["Assets/Scripts"],
        "target_rel": "Assets/Scripts/EnemyScanner.cs",
        "test_rel": "Assets/Tests/Editor/EnemyScannerTests.cs",
        "broken_code": (
            "using System.Collections.Generic;\nusing System.Linq;\nusing UnityEngine;\n\n"
            "namespace Bench\n{\n"
            "    public class EnemyScanner : MonoBehaviour\n    {\n"
            "        public List<Transform> enemies = new List<Transform>();\n"
            "        void Update()\n        {\n"
            "            var p = GameObject.Find(\"Player\");\n"
            "            var a = enemies.Where(e => e != null).ToList();\n"
            "            if (p != null && a.Count > 0) { }\n"
            "        }\n    }\n}\n"
        ),
        "reference_code": (
            "using System.Collections.Generic;\nusing UnityEngine;\n\n"
            "namespace Bench\n{\n"
            "    public class EnemyScanner : MonoBehaviour\n    {\n"
            "        public List<Transform> enemies = new List<Transform>();\n"
            "        private Transform _player;\n"
            "        void Update()\n        {\n"
            "            if (_player == null) return;\n"
            "            for (int i = 0; i < enemies.Count; i++) { }\n"
            "        }\n    }\n}\n"
        ),
        "test_code": (
            "using NUnit.Framework;\n\n"
            "namespace Bench.Tests\n{\n"
            "    public class EnemyScannerTests\n    {\n"
            "        [Test] public void TypeExists() { Assert.IsNotNull(typeof(EnemyScanner)); }\n"
            "    }\n}\n"
        ),
        "required_tokens": ("void Update",),
    },
    {
        "case_id": "unity-runtime-editor-guard",
        "engine": "unity",
        "category": "module_boundary",
        "task": "Guard UnityEditor import in runtime DebugHud script.",
        "allow_paths": ["Assets/Scripts"],
        "target_rel": "Assets/Scripts/DebugHud.cs",
        "test_rel": "Assets/Tests/Editor/DebugHudTests.cs",
        "broken_code": (
            "using UnityEditor;\nusing UnityEngine;\n\n"
            "namespace Bench\n{\n    public class DebugHud : MonoBehaviour {}\n}\n"
        ),
        "reference_code": (
            "#if UNITY_EDITOR\nusing UnityEditor;\n#endif\nusing UnityEngine;\n\n"
            "namespace Bench\n{\n    public class DebugHud : MonoBehaviour {}\n}\n"
        ),
        "test_code": (
            "using NUnit.Framework;\n\n"
            "namespace Bench.Tests\n{\n"
            "    public class DebugHudTests\n    {\n"
            "        [Test] public void TypeExists() { Assert.IsNotNull(typeof(DebugHud)); }\n"
            "    }\n}\n"
        ),
        "required_tokens": ("class DebugHud",),
    },
    {
        "case_id": "unity-async-void",
        "engine": "unity",
        "category": "async_safety",
        "task": "Replace bare async void and empty catch in InventoryLoader with Task and logging.",
        "allow_paths": ["Assets/Scripts"],
        "target_rel": "Assets/Scripts/InventoryLoader.cs",
        "test_rel": "Assets/Tests/Editor/InventoryLoaderTests.cs",
        "broken_code": (
            "using System.Threading.Tasks;\n\n"
            "namespace Bench\n{\n    public class InventoryLoader\n    {\n"
            "        public async void LoadAsync() { try { await Task.Yield(); } catch {} }\n"
            "    }\n}\n"
        ),
        "reference_code": (
            "using System;\nusing System.Threading.Tasks;\nusing UnityEngine;\n\n"
            "namespace Bench\n{\n    public class InventoryLoader\n    {\n"
            "        public async Task LoadAsync() { try { await Task.Yield(); } catch (Exception ex) { Debug.LogException(ex); } }\n"
            "    }\n}\n"
        ),
        "test_code": (
            "using NUnit.Framework;\n\n"
            "namespace Bench.Tests\n{\n"
            "    public class InventoryLoaderTests\n    {\n"
            "        [Test] public void TypeExists() { Assert.IsNotNull(typeof(InventoryLoader)); }\n"
            "    }\n}\n"
        ),
        "required_tokens": ("class InventoryLoader",),
    },
    # ---- Unreal (2) ----
    {
        "case_id": "unreal-tick-hotpath",
        "engine": "unreal",
        "category": "performance_qa",
        "task": "Remove GetAllActorsOfClass from AEnemyActor::Tick and use cached pointer.",
        "allow_paths": ["Source/Bench"],
        "target_rel": "Source/Bench/EnemyActor.cpp",
        "broken_code": (
            "void AEnemyActor::Tick(float DeltaTime)\n{\n"
            "    UGameplayStatics::GetAllActorsOfClass(GetWorld(), AActor::StaticClass(), OutActors);\n"
            "}\n"
        ),
        "reference_code": (
            "void AEnemyActor::Tick(float DeltaTime)\n{\n"
            "    if (CachedTarget == nullptr) return;\n"
            "}\n"
        ),
        "required_tokens": ("Tick(",),
    },
    {
        "case_id": "unreal-runtime-editor-include",
        "engine": "unreal",
        "category": "module_boundary",
        "task": "Guard UnrealEd.h include with #if WITH_EDITOR in runtime module.",
        "allow_paths": ["Source/Bench"],
        "target_rel": "Source/Bench/HudWidget.cpp",
        "broken_code": '#include "UnrealEd.h"\nvoid DrawHud() {}\n',
        "reference_code": '#if WITH_EDITOR\n#include "UnrealEd.h"\n#endif\nvoid DrawHud() {}\n',
        "required_tokens": ("DrawHud",),
    },
    # ---- Godot (1) ----
    {
        "case_id": "godot-process-hotpath",
        "engine": "godot",
        "category": "performance_qa",
        "task": "Cache node reference via @onready instead of calling get_node inside _process.",
        "allow_paths": ["scripts"],
        "target_rel": "scripts/player.gd",
        "broken_code": (
            "extends Node2D\nfunc _process(delta):\n\tvar hp = get_node(\"HP\")\n\tif hp:\n\t\tpass\n"
        ),
        "reference_code": (
            "extends Node2D\n@onready var hp = $HP\nfunc _process(delta):\n\tif hp:\n\t\tpass\n"
        ),
        "required_tokens": ("func _process",),
    },
    # ---- Cocos Creator (1) ----
    {
        "case_id": "cocos-update-alloc",
        "engine": "cocos",
        "category": "performance_qa",
        "task": "Reuse scratch Vec3 instead of allocating new Vec3 inside Cocos update loop.",
        "allow_paths": ["assets/scripts"],
        "target_rel": "assets/scripts/Runner.ts",
        "broken_code": (
            "export class Runner {\n  update(dt: number) {\n    const v = new Vec3(0, dt, 0);\n  }\n}\n"
        ),
        "reference_code": (
            "export class Runner {\n  private _tmp = new Vec3();\n"
            "  update(dt: number) {\n    this._tmp.set(0, dt, 0);\n  }\n}\n"
        ),
        "required_tokens": ("update(",),
    },
    # ---- Three.js / R3F (2) ----
    {
        "case_id": "threejs-frame-alloc-and-gpu-leak",
        "engine": "threejs",
        "category": "gpu_safety",
        "task": "Hoist Vector3 and BoxGeometry out of animate() and dispose GPU resources.",
        "allow_paths": ["src"],
        "target_rel": "src/scene.ts",
        "broken_code": (
            "import * as THREE from 'three';\n"
            "export function animate(scene: THREE.Scene) {\n"
            "  const dir = new THREE.Vector3(0, 1, 0);\n"
            "  const geo = new THREE.BoxGeometry(1, 1, 1);\n"
            "  return { dir, geo };\n}\n"
        ),
        "reference_code": (
            "import * as THREE from 'three';\n"
            "const tmpDir = new THREE.Vector3(0, 1, 0);\n"
            "const sharedGeo = new THREE.BoxGeometry(1, 1, 1);\n"
            "export function animate() { return tmpDir; }\n"
            "export function cleanup() { sharedGeo.dispose(); }\n"
        ),
        "required_tokens": (".dispose(",),
    },
    {
        "case_id": "threejs-r3f-useframe-setstate",
        "engine": "threejs",
        "category": "render_loop_safety",
        "task": "Mutate mesh ref inside R3F useFrame instead of calling React setState.",
        "allow_paths": ["src"],
        "target_rel": "src/SpinBox.tsx",
        "broken_code": (
            "export function SpinBox(meshRef: any, setAngle: any) {\n"
            "  useFrame((_, delta) => {\n    setAngle((a: number) => a + delta);\n  });\n}\n"
        ),
        "reference_code": (
            "export function SpinBox(meshRef: any) {\n"
            "  useFrame((_, delta) => {\n    meshRef.current.rotation.y += delta;\n  });\n}\n"
        ),
        "required_tokens": ("meshRef.current",),
    },
    # ---- Generic / Custom Engine (1) ----
    {
        "case_id": "generic-custom-engine-compile",
        "engine": "generic",
        "category": "custom_engine",
        "task": "Fix syntax error in custom engine damage module and keep armor clamped >= 0.",
        "allow_paths": ["src"],
        "target_rel": "src/damage.py",
        "broken_code": "def compute_damage(base: int, armor: int) -> int\n    return max(0, base - armor)\n",
        "reference_code": "def compute_damage(base: int, armor: int) -> int:\n    return max(0, base - armor)\n",
        "required_tokens": ("compute_damage",),
    },
)
_CASE_BY_ID = {case["case_id"]: case for case in _CASES}


def list_benchmark_cases(engine: str | None = None) -> list[dict[str, str]]:
    """列出跨引擎内置评测用例元数据。"""
    needle = engine.strip().lower() if engine and engine.strip().lower() not in ("", "all") else None
    return [
        {"case_id": c["case_id"], "engine": c["engine"], "category": c["category"], "task": c["task"]}
        for c in _CASES
        if needle is None or c["engine"] == needle
    ]


def run_benchmark(
    *,
    cases: Sequence[str] | None = None,
    engine: str | None = None,
    verify_mode: str = "static",
    unity_version: str = "2022.3.62f3",
    engine_executable: str | Path | None = None,
    executor_name: str = "reference",
    agent_cmd: str | None = None,
    stage_models: Mapping[str, str] | None = None,
    models_config: str | Path | None = None,
    step_executor_factory: Callable[[Path, str], Callable[[str, dict[str, Any]], dict[str, Any]]] | None = None,
    output_dir: str | Path | None = None,
    shared_dir: str | Path | None = None,
    work_root: str | Path | None = None,
) -> dict[str, Any]:
    """在隔离临时工程上运行跨引擎评测集，输出可比对评分卡。"""
    mode = verify_mode.strip().lower()
    if mode not in ("static", "native"):
        raise ValueError(f"不支持的 verify_mode：{verify_mode}（仅支持 static / native）")

    needle = engine.strip().lower() if engine and engine.strip().lower() not in ("", "all") else None
    selected: list[dict[str, Any]] = []
    if cases:
        for cid in cases:
            if cid not in _CASE_BY_ID:
                raise ValueError(f"未知评测用例：{cid}")
            selected.append(_CASE_BY_ID[cid])
    else:
        selected = [c for c in _CASES if needle is None or c["engine"] == needle]

    if not selected:
        raise ValueError(f"未找到匹配的评测用例（engine={engine}）")

    preset_choices = available_preset_executors()
    if step_executor_factory is None and agent_cmd is None and executor_name not in ("reference", "noop", *preset_choices):
        raise ValueError(f"不支持的 executor_name：{executor_name}")

    bench_id = f"bench-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    effective_executor = "custom_cmd" if agent_cmd else executor_name

    ctx_mgr = (
        nullcontext(Path(work_root).resolve() / bench_id)
        if work_root is not None
        else tempfile.TemporaryDirectory(prefix=f"{bench_id}-", ignore_cleanup_errors=True)
    )
    case_results: list[dict[str, Any]] = []
    with ctx_mgr as temp_base:
        base_dir = Path(temp_base)
        for case in selected:
            case_dir = base_dir / case["case_id"]
            _materialize_case_project(case_dir, case, unity_version=unity_version)
            executor = _build_case_executor(
                case_dir,
                case,
                executor_name=executor_name,
                agent_cmd=agent_cmd,
                stage_models=stage_models,
                models_config=models_config,
                step_executor_factory=step_executor_factory,
            )
            case_verifier = _make_static_verifier(case_dir, case) if mode == "static" else None
            res = run_autonomous_task(
                case_dir,
                case["task"],
                engine=case["engine"],
                allowed_paths=case["allow_paths"],
                isolate_git=False,
                run_tests_mode="test",
                max_compile_retries=2,
                max_qa_reworks=2,
                engine_executable=engine_executable,
                shared_dir=shared_dir,
                step_executor=executor,
                verifier=case_verifier,
                enable_static_qa=True,
            )
            case_results.append(
                {
                    "case_id": case["case_id"],
                    "engine": case["engine"],
                    "category": case["category"],
                    "passed": bool(res["ok"]),
                    "status": res["status"],
                    "compile_retries": res["compile_retries"],
                    "qa_reworks": res["qa_reworks"],
                    "cost_usd": res["spent_usd"],
                    "duration_sec": res["duration_sec"],
                    "error_codes": res["error_codes"],
                    "rework_reasons": res["rework_reasons"],
                    "qa_rules": res.get("qa_rules", []),
                    "events_path": res.get("events_path"),
                    "test_summary": res.get("test_summary"),
                }
            )

    total = len(case_results)
    passed = sum(1 for c in case_results if c["passed"])
    by_engine: dict[str, dict[str, int]] = {}
    for c in case_results:
        bucket = by_engine.setdefault(c["engine"], {"passed": 0, "total": 0})
        bucket["total"] += 1
        if c["passed"]:
            bucket["passed"] += 1

    summary = {
        "total_cases": total,
        "passed_cases": passed,
        "failed_cases": total - passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "by_engine": by_engine,
        "avg_compile_retries": round(sum(c["compile_retries"] for c in case_results) / total, 4) if total else 0.0,
        "avg_qa_reworks": round(sum(c["qa_reworks"] for c in case_results) / total, 4) if total else 0.0,
        "total_cost_usd": round(sum(c["cost_usd"] for c in case_results), 4),
        "total_duration_sec": round(sum(c["duration_sec"] for c in case_results), 2),
    }
    report: dict[str, Any] = {
        "ok": passed == total,
        "schema_version": 2,
        "bench_id": bench_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "executor": effective_executor,
        "verify_mode": mode,
        "unity_version": unity_version,
        "engine_filter": needle or "all",
        "summary": summary,
        "cases": case_results,
    }

    if output_dir is not None:
        out_root = Path(output_dir).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        json_path = out_root / f"{bench_id}.json"
        md_path = out_root / f"{bench_id}.md"
        report["report_json_path"] = json_path.as_posix()
        report["report_md_path"] = md_path.as_posix()
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(_render_markdown(report), encoding="utf-8")
    return report


def compare_benchmark_reports(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    base_sum = baseline["summary"]
    cand_sum = candidate["summary"]
    base_cases = {c["case_id"]: bool(c["passed"]) for c in baseline.get("cases") or []}
    cand_cases = {c["case_id"]: bool(c["passed"]) for c in candidate.get("cases") or []}
    regressions = sorted(cid for cid, ok in base_cases.items() if ok and cid in cand_cases and not cand_cases[cid])
    improvements = sorted(cid for cid, ok in base_cases.items() if not ok and cand_cases.get(cid))
    delta = round(cand_sum["pass_rate"] - base_sum["pass_rate"], 4)
    regressed = bool(regressions) or delta < 0
    return {
        "ok": not regressed,
        "regressed": regressed,
        "pass_rate_delta": delta,
        "avg_retries_delta": round(cand_sum["avg_compile_retries"] - base_sum["avg_compile_retries"], 4),
        "avg_reworks_delta": round(cand_sum["avg_qa_reworks"] - base_sum["avg_qa_reworks"], 4),
        "cost_delta_usd": round(cand_sum["total_cost_usd"] - base_sum["total_cost_usd"], 4),
        "regressions": regressions,
        "improvements": improvements,
    }


def _materialize_case_project(case_dir: Path, case: dict[str, Any], *, unity_version: str = "2022.3.62f3") -> None:
    eng = case["engine"]
    if eng == "unity":
        (case_dir / "ProjectSettings").mkdir(parents=True, exist_ok=True)
        (case_dir / "Packages").mkdir(parents=True, exist_ok=True)
        (case_dir / "Assets" / "Scripts").mkdir(parents=True, exist_ok=True)
        (case_dir / "Assets" / "Tests" / "Editor").mkdir(parents=True, exist_ok=True)
        major = unity_version.split(".", 1)[0]
        tf_version = "1.8.0" if major.isdigit() and int(major) >= 6000 else "1.1.33"
        (case_dir / "ProjectSettings" / "ProjectVersion.txt").write_text(f"m_EditorVersion: {unity_version}\n", encoding="utf-8")
        (case_dir / "Packages" / "manifest.json").write_text(
            json.dumps({"dependencies": {"com.unity.test-framework": tf_version, "com.unity.ugui": "1.0.0"}}, indent=2),
            encoding="utf-8",
        )
        (case_dir / "Assets" / "Scripts" / "Bench.Runtime.asmdef").write_text(_UNITY_RUNTIME_ASMDEF, encoding="utf-8")
        (case_dir / "Assets" / "Tests" / "Editor" / "Bench.EditorTests.asmdef").write_text(
            _UNITY_EDITOR_TESTS_ASMDEF, encoding="utf-8"
        )
        if case.get("test_rel") and case.get("test_code"):
            test_file = case_dir / case["test_rel"]
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text(case["test_code"], encoding="utf-8")
    elif eng == "unreal":
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "Bench.uproject").write_text(json.dumps({"EngineAssociation": "5.4", "Modules": [{"Name": "Bench", "Type": "Runtime"}]}), encoding="utf-8")
    elif eng == "godot":
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "project.godot").write_text('[application]\nconfig/name="Bench"\nconfig/features=PackedStringArray("4.3")\n', encoding="utf-8")
    elif eng == "cocos":
        (case_dir / "assets").mkdir(parents=True, exist_ok=True)
        (case_dir / "package.json").write_text(json.dumps({"name": "bench-cocos", "creator": {"version": "3.8.2"}}), encoding="utf-8")
    elif eng == "threejs":
        case_dir.mkdir(parents=True, exist_ok=True)
        deps = {"three": "0.170.0"}
        if "r3f" in case["case_id"]:
            deps["@react-three/fiber"] = "8.17.0"
        (case_dir / "package.json").write_text(json.dumps({"name": "bench-three", "dependencies": deps}), encoding="utf-8")
    else:
        manifest_dir = case_dir / ".game-agent"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        py_exe = sys.executable
        manifest = {
            "engine": "custom-py",
            "display_name": "Bench Custom Engine",
            "compile_command": f'"{py_exe}" -m py_compile src/damage.py',
            "test_command": (
                f'"{py_exe}" -c "import sys; sys.path.insert(0, \'src\'); import damage; '
                'assert damage.compute_damage(10, 3) == 7 and damage.compute_damage(5, 10) == 0"'
            ),
        }
        (manifest_dir / "engine.yaml").write_text(
            yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )

    target = case_dir / case["target_rel"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(case["broken_code"], encoding="utf-8")


def _build_case_executor(
    case_dir: Path,
    case: dict[str, Any],
    *,
    executor_name: str,
    agent_cmd: str | None,
    stage_models: Mapping[str, str] | None,
    models_config: str | Path | None,
    step_executor_factory: Callable[[Path, str], Callable[[str, dict[str, Any]], dict[str, Any]]] | None,
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    if step_executor_factory is not None:
        return step_executor_factory(case_dir, case["case_id"])
    if agent_cmd:
        return build_shell_step_executor(agent_cmd, case_dir)
    if executor_name in available_preset_executors():
        return build_preset_step_executor(executor_name, case_dir, stage_models=stage_models, models_config=models_config)

    target_rel = case["target_rel"]

    def _oracle(stage: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        if stage == "plan":
            return {"allowed_paths": list(case["allow_paths"])}
        if executor_name == "reference":
            (case_dir / target_rel).write_text(case["reference_code"], encoding="utf-8")
        return {"touched_paths": [target_rel]}

    return _oracle


def _make_static_verifier(case_dir: Path, case: dict[str, Any]) -> Callable[[str], dict[str, Any]]:
    target = case_dir / case["target_rel"]
    required_tokens = case["required_tokens"]
    require_semi = bool(case.get("require_semicolon_return"))

    def _verify(mode: str) -> dict[str, Any]:
        if not target.is_file():
            return {"ok": False, "status": "compile_error", "diagnosis": {"compile_errors": [{"code": "ERR_MISSING", "message": "missing source"}]}}
        text = target.read_text(encoding="utf-8-sig", errors="replace")
        if mode == "compile":
            errors: list[dict[str, Any]] = []
            if target.suffix == ".py":
                try:
                    compile(text, target.name, "exec")
                except SyntaxError as exc:
                    errors.append({"code": "SYNTAX", "line": exc.lineno or 1, "message": str(exc.msg)})
            else:
                if text.count("{") != text.count("}"):
                    errors.append({"code": "SYNTAX", "message": "} expected"})
                if require_semi and re.search(r"return\s+[^;{}]+}", text):
                    errors.append({"code": "CS1002", "message": "; expected"})
            return {"ok": not errors, "status": "ok" if not errors else "compile_error", "diagnosis": {"compile_errors": errors}}

        if not all(tok in text for tok in required_tokens):
            return {"ok": False, "status": "test_failed", "test_results": {"cases": [{"name": case["case_id"], "result": "Failed"}]}}
        return {"ok": True, "status": "ok", "test_results": {"cases": [{"name": case["case_id"], "result": "Passed"}]}}

    return _verify


def _render_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"# Game Benchmark 报告（{report['bench_id']}）",
        "",
        f"- **执行器**：`{report['executor']}` / **验证模式**：`{report['verify_mode']}` / **引擎筛选**：`{report['engine_filter']}`",
        f"- **通过率**：`{s['passed_cases']}/{s['total_cases']}`（{s['pass_rate'] * 100:.1f}%）",
        f"- **平均编译重试**：{s['avg_compile_retries']} / **平均 QA 返工**：{s['avg_qa_reworks']}",
        f"- **总耗时**：{s['total_duration_sec']}s / **总费用**：${s['total_cost_usd']}",
        "",
        "| Case ID | 引擎 | 类别 | 结果 | 状态 | 编译重试 | QA 返工 |",
        "| :--- | :--- | :--- | :---: | :--- | :---: | :---: |",
    ]
    for c in report["cases"]:
        lines.append(
            f"| `{c['case_id']}` | `{c['engine']}` | `{c['category']}` | "
            f"{'PASS' if c['passed'] else 'FAIL'} | `{c['status']}` | {c['compile_retries']} | {c['qa_reworks']} |"
        )
    return "\n".join(lines) + "\n"
