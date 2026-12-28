# game-expert-agent

面向**全引擎游戏项目**（Unity、Unreal Engine、Godot、Cocos Creator、Three.js / R3F，以及 Bevy / Defold / LÖVE / Phaser / Babylon.js / 自研引擎）的**薄底座工程化外骨骼（Autonomous Engineering Harness）**、**伴生 L0 救援 MCP** 与 **跨 IDE 一键安装套件**（v0.2.0，新增多 Agent 波次编排层）。

它基于 `unity-expert-agent` 的成熟工程实践泛化而来，采用 **“1 套引擎无关核心 + 薄引擎适配器注册表 + 声明式 `.game-agent/engine.yaml` 兜底 + 本机 Python 插件扩展”** 架构：

- **5 个内置一等公民引擎适配器**：Unity、Unreal Engine（UE4/UE5）、Godot（3.x/4.x）、Cocos Creator（2.x/3.x）、Three.js / WebGL / React Three Fiber。
- **任意自研/小众引擎**：自动探测常见框架（Bevy / Defold / LÖVE / Phaser / Babylon.js / PixiJS / PlayCanvas / Pygame）与构建系统（CMake / Cargo / dotnet / npm / xmake / scons / make / Python），并支持 `.game-agent/engine.yaml` 零代码声明构建命令、日志路径、错误正则与额外资产保护红线。
- **只增不减的安全红线**：自定义 `engine.yaml` 只能**追加**受保护目录/后缀/核心目录，绝不允许削弱基础保护或 `hooks.py` 不可变门禁；`PreToolUse` 仅对游戏工程或含 `.game-agent/engine.yaml` 的目录生效，不误伤普通非游戏代码仓。

## 安装与环境

需要 Python 3.10+（推荐 `uv`）：

```bash
uv sync --extra dev
game-agent --version
game-agent engines
```

> Windows 若系统 `PATH` 存在失效的 Microsoft Store `python` 别名，请直接使用 `.venv\Scripts\python.exe` / `.venv\Scripts\game-agent.exe`。

## 跨引擎支持矩阵

| 引擎 | 自动识别特征 | 默认元数据/资产红线 | 静态 QA 重点 | 离线构建/测试 |
| :--- | :--- | :--- | :--- | :--- |
| **Unity** | `Assets/` + `ProjectSettings/` | `.meta`、`.unity`/`.prefab`/`.asset`/`.controller`/`.mat` | `Update` GC/查找、裸 `async void`、Runtime 误引 `UnityEditor` | `Unity -batchmode`（编译/`EditMode`/`PlayMode`） |
| **Unreal** | `*.uproject` | `.uasset`/`.umap`/`.ubulk`/`.uexp`、`Binaries/`/`Intermediate/`/`Saved/` | `Tick` `GetAllActorsOfClass`/`LoadObject`、`#include "UnrealEd.h"`、裸 `UObject*` | UBT / `UnrealEditor-Cmd`（或 `engine.yaml`） |
| **Godot** | `project.godot` | `.import`/`.uid`、`.scn`/`.res`、`.godot/` | `_process` `get_node`/`load()`、C# `async void` | `godot --headless` / GUT / `dotnet test` |
| **Cocos Creator** | `assets/` + (`creator` / `project.json` / `settings/`)且排除 Unity | `.meta`、`.scene`/`.fire`/`.prefab`/`.mtl`、`library/`/`temp/` | `update` 查找节点/组件、`new Vec3/Color/Node` | `npm run build` / `npx tsc --noEmit` |
| **Three.js / R3F** | `package.json` 含 `three` / `@react-three/fiber` 等 | `.glb`/`.fbx`/`.ktx2`/`.wasm`、`node_modules/`/`dist/` | 渲染循环 `new Vector3`/GPU 对象/`traverse`、R3F `useFrame` `setState`、缺 `.dispose()` | `typecheck` / `tsc --noEmit` / `build` / `vitest` |
| **Generic / 自研** | Bevy/Defold/LÖVE/Phaser/Babylon/Pixi/PlayCanvas 或 `.game-agent/engine.yaml` | 构建产物目录 + `engine.yaml` 追加项 | 空 `catch`、Python `except: pass`、C# `async void` | `engine.yaml` 命令或自动探测（CMake/Cargo/dotnet/npm 等） |

## 接入自研或小众引擎（零代码）

```bash
game-agent init-engine <project> --template cpp   # 可选：custom | cpp | rust | lua | web
```

这会生成 `.game-agent/engine.yaml`：

```yaml
engine: cpp-custom
display_name: Custom C++ Game Engine
compile_command: cmake --build build --config Debug
test_command: ctest --test-dir build --output-on-failure
log_paths:
  - build/build.log
protected_dirs: [build, out, bin]
protected_extensions: [.pak, .level]
protected_wipe_roots: [src, assets, content]
```

如需深度定制，可将实现 `ENGINE_ADAPTERS` 的 Python 模块放到 `~/.game-agent/engines/*.py`（或通过 `GAME_AGENT_ENGINES_DIR` 指定）。

## 伴生 L0 与编排 MCP 工具（10 个）

服务名固定为 `game_expert_agent`（Stdio 模式，通过 `game-agent mcp-serve` 启动）：

| 工具名 | 只读 | 说明 |
| :--- | :---: | :--- |
| `game_profile_project` | 否 | 自动探测引擎并扫描画像，可选写出 `.game-agent/profile.yaml` |
| `game_diagnose_log` | 是 | 定位并解析引擎/构建日志（Roslyn/MSVC/Clang/GCC/TS/Rust/Godot/Unreal/崩溃） |
| `game_batch_check` | 否 | 执行离线编译或测试校验 |
| `game_watchdog_status` | 是 | 汇总锁状态、最新日志健康摘要与 `auto_improve` 运行状态 |
| `game_qa_scan` | 是 | 按引擎运行确定性静态 QA 审查 |
| `game_run_autonomous_task` | 否 | 唤起 5 阶段无人值守闭环（`dry_run=True` 仅执行预检） |
| `game_author_skill_or_rule` | 否 | 安全校验后新建或更新自建技能/规则（支持 `engine` 与 `scope` 路由） |
| `game_release_check` | 是 | 机检 Gate A/B/C/D 上线门禁与 RC 冻结过渡条件 |
| `game_orchestrator_status` | 是 | 只读汇总多 Agent 波次状态、人工卡点与下波并发队列 |
| `game_run_wave` | 否 | 规划或运行多 Agent 并行波次（默认 `dry_run=True` 且不自动合线） |

## 跨 IDE 安装与常用 CLI

```bash
game-agent install --target auto --project <project>
game-agent doctor --target auto --project <project>
game-agent uninstall --target auto --project <project>

game-agent profile <project>
game-agent qa-scan <project> <files...>
game-agent bench --executor reference     # 11/11 跨引擎基线
game-agent bench --executor noop          # 0/11 负对照基线
game-agent bench --engine threejs
game-agent stats --days 7
```

## 日志留痕与持续改进

- **单次运行事件流水**：每次 `game-agent run` 会在 `.game-agent/runs/<run_id>.events.jsonl` 实时追加分阶段事件（剖析、隔离、方案、编码、门禁拦截、编译、测试、QA、收尾），并在 `<run_id>.json` / `reports/<run_id>.md` 汇总 `stage_timings_sec`、`stage_costs_usd` 与 `qa_rules`。
- **反膨胀与死代码 QA**：`game_qa_scan` / `game-agent qa-scan` 除引擎热路径规则外，默认以 `warning` 级别检查 `long-method`（>80 行）、`deep-nesting`（>3 层）、`commented-out-code`（≥5 行连续注释代码）、`dead-branch` 与 `unused-private-method`（跳过引擎生命周期/特性回调与 `partial class`），并自动采集 Git/SVN `diff_stats`（`+added / -deleted` 与净增 `net`）。
- **全局结构化遥测**：`~/.game-agent/usage.jsonl`（达到 10 MB 自动轮转为 `.1`）记录 `mcp` / `cli` / `hook` / `pipeline` 的状态、耗时、`error_codes`、`qa_rules`、`warning_rules`、`ignored_rules`（误报监控）、`diff_net`、`block_category` 与 `generic` 识别回落原因；可用 `game-agent stats --days 7` 查看热点排行。
- **反哺自动改进**：`game-agent improve <project>` 默认融合运行轨迹与全局 `usage.jsonl`（可用 `--no-usage` 关闭），自动识别高频编译错误、高频静态 QA 规则、重复门禁拦截与耗时瓶颈。

### 持续自优化

Stdio MCP 在已识别的游戏工程写入画像、运行批量检查、正式任务或正式波次时自动开始观察。只读查询和预检不会启动观察。观察随 MCP 退出而结束，关闭前再检查一次。若要在 IDE 关闭后继续工作，可独立运行同一观察器。

```bash
game-agent improve-watch <project> --interval 60  # 立即检查，之后每 60 秒检查一次
game-agent improve-watch <project> --status       # 查看 running、last_check 和最近分析结果
game-agent improve-watch <project> --once         # 单次增量检查
```

- 默认读取工程最近 100 条运行轨迹，接收开始观察后 30 天内的编译错误码、静态 QA 规则 ID 和门禁拦截类别。相同问题至少出现两次才会生成规则。后台不会调用模型、构建、编辑源码或执行版本控制操作。
- 源码安装时，通用编译错误和已知 QA 规则写入 **agent 仓库**的 `.game-agent/shared/rules/`，按引擎标签加载。可用 `GAME_AGENT_SHARED_DIR` 覆盖共享目录。普通 wheel 安装沿用用户共享目录。
- 游戏专有的错误、规则与高频返工模块写入**对应工程**的 `.game-agent/rules/`，门禁与返工摘要写入 `.game-agent/learnings.md`。原始命令和返工描述不会直接作为指令注入。新规则在后续会话或任务加载，保留同名已有规则。
- 同一工程的多个观察器通过文件锁互斥。状态与精简信号存放在共享目录同级的 `auto-improve/<工程标识>/`，按规范化路径区分同名工程。输入未变时只更新心跳，失败会在下一轮重试。
- 前台运行用 Ctrl+C 退出。在启动 MCP 前设置 `GAME_AGENT_AUTO_IMPROVE=0` 可关闭随会话启动的观察器。在目标工程创建 `.game-agent/auto-improve.disabled` 可暂停该工程所有观察器的自动写入，移除后恢复。手动执行 `improve --auto` 和 `run --auto-improve` 仍然有效。

## 架构文档

详见 [docs/architecture.md](docs/architecture.md) 与 [AGENTS.md](AGENTS.md)。
