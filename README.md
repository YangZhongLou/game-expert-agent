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

## 伴生 L0、开发质量与编排 MCP 工具（12 个）

服务名固定为 `game_expert_agent`（Stdio 模式，通过 `game-agent mcp-serve` 启动）：

| 工具名 | 只读 | 说明 |
| :--- | :---: | :--- |
| `game_profile_project` | 否 | 自动探测引擎并扫描画像，可选写出 `.game-agent/profile.yaml` |
| `game_diagnose_log` | 是 | 定位并解析引擎/构建日志（Roslyn/MSVC/Clang/GCC/TS/Rust/Godot/Unreal/崩溃） |
| `game_batch_check` | 否 | 执行离线编译或测试校验 |
| `game_watchdog_status` | 是 | 汇总锁状态、最新日志健康摘要与 `auto_improve` 运行状态 |
| `game_qa_scan` | 是 | 按引擎运行确定性静态 QA 审查 |
| `game_quality_event` | 否 | 按任务和交付版本登记明确反馈、方向纠偏、需求变化与验收 |
| `game_quality_report` | 是 | 汇总本机自然周与前一周的开发质量，可按项目筛选 |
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

### 跨项目统筹（可选）

宿主主线程按用户级统筹角色分工，独立检查结果。运行 `game-agent orchestrator-status <project> --json` 或调用 `game_orchestrator_status`，从 `coordination` 读取统筹角色、可用成员和适用经验。

在用户共享目录 `~/.game-agent/shared/`（可由 `GAME_AGENT_SHARED_DIR` 指定）放置 `studios.yaml` 和 `agents/<角色>.md`。例如：

```yaml
coordinator: lead
observe_development_projects: true
agents_dir: agents
default_studio: dev
studios:
  dev:
    director: lead
    director_read_only: true
    workers: [developer]
    qa: reviewer
```

项目自己的 `.game-agent/studios.yaml` 优先决定波次分工。仅用用户清单时，工单必须明确相对写集，且只能在所属工作室的授权范围内收窄。缺少门禁或执行器时可由宿主按原生方式协作，不自动执行工单。独立复验明确返回 `approved: true` 才能放行，单有调用成功不算通过。

### 真实开发任务与每周复盘

当前宿主的主线程先核对代码和已确认要求，说明目标、范围、做法与验收标准。关键业务取值、适用对象或验收边界仍不明确时，先只读核实，再集中提问并结束本轮。即使要求直接给实现，也不能一边提问一边输出代码、伪代码或占位草案。用户答清或明确授权具体取舍后再实施。开工前的主动澄清不记为用户介入。每轮先对照原目标、实际改动、交付轮次和复测结果理解自然反馈，再决定是否进入新任务。主线程调用下列工具自动记录，用户无需打标签。宿主需加载这套工作流，MCP 自身不读取对话。

`game_quality_event(project_path, task_id, event, evidence_id, delivery=0, issues=[], direction_round=0, host="", basis="explicit", cause="", next_delivery=0, feedback_signal="")` 使用项目根、稳定的不透明任务编号、事件和可复核证据编号。任务编号与问题类别用 1 至 64 位小写字母、数字、短横线或下划线，以字母或数字开头。跨会话先看 `game_orchestrator_status` 的 `coordination.quality.open_tasks`，同一任务复用编号。禁止传入原始对话、源码或身份信息。

只要求在聊天中给方案或代码时，持续保持项目只读，直到用户明确授权改文件。可验收的聊天交付仍按轮登记。首次直接交付可传 `event=start, next_delivery=1`，退回首版并同轮交付修订版可传 `event=rework, delivery=1, next_delivery=2`。CLI 对应 `--next-delivery`。未交付的中间稿不传此项。每轮回复前核对 `task_id`、`events`、`state`、`current_delivery`，重试复用原证据。包含大写等非标准字符的短代号转换为稳定摘要，后续沿用回执编号。权限被拒绝时报告缺口，不能改用其他通道绕过。

开工时 `delivery=0`。首次直接交付时，若误将 `delivery` 和 `next_delivery` 都填为 1，服务仍按开工 0、交付 1 处理。MCP 同轮返工交付须显式提供 `issues`，证据不足传空列表。可纠正的参数错误会回传具体提示，校验失败时两条记录均不写入。

跨端续做时可用可选参数 `host`（CLI 为 `--host`）传入宿主短编号。相同工程根和任务编号只计一项任务，宿主改变不重置交付轮次。

返工优先复用 `game_quality_report` 或 `coordination.quality` 的 `issue_codes`。公共分类表在 `src/game_expert_agent/quality.py` 的 `ISSUE_CODES`。例如 `boundary_bug`、`off-by-one` 和 `boundary_error` 均记为 `boundary_error`。同一任务内的别名合并，跨任务复发按统一编号统计。未匹配的合法自定义编号保持原样，无法判断时留空。读取旧记录直接归一化统计，不改写旧证据。

1. 实际开工记 `start`。交付前用户纠正偏离既定目标的做法记 `redirect`，`direction_round` 从 1 递增，同轮连续补充复用轮号。补信息、正常讨论与新增需求不算纠偏。
2. 实际交付记 `delivered`，`delivery` 从 1 递增，其他事件沿用当时轮次。原要求未满足且用户明确退回时记 `rework`，用 `issues` 列出稳定问题类别。修正后重新交付。明确验收通过才记 `accepted`。
3. 需求变化、放弃与人工接管分别记 `change`、`abandoned`、`takeover`。关键词、回复结束、扫描、内部测试和沉默不产生用户验收结论。
4. 用户主动叫停或指定补救路径记 `intervene`，同一纠偏不重复登记。只有纠偏、介入、质量退回、接管能附带原因。误读既定要求记 `cause=misunderstanding`，理解正确但执行有偏差记 `cause=execution`，原因不明留空。
5. 明确反馈默认 `basis=explicit`。对象明确且多项上下文证据一致时，推断的 `accepted` 或 `rework` 用 `basis=inferred`。推断不关闭任务、不授权操作。明确判定优先，同一交付存在矛盾推断则保留待确认。混合反馈先处理原交付，再为独立新增需求开新任务。
6. 主线程先辨别反馈内容，再回答问题。单纯询问原理、用法或选择依据不登记。问句中明确报告未满足约定、确认通过、纠正方向或改变目标时，照常按交付阶段登记。只有用户确实报告了结果、对象明确而结论未定时才用 `uncertain`，并传 `feedback_signal`（CLI 为 `--feedback-signal`）。结果不完整用 `partial_result`，结果互相矛盾用 `conflicting_results`。不清楚在说哪项任务时不强行归属。旧记录仍可读取。

```bash
game-agent quality-record <project> <task-id> start --evidence <request-id>
game-agent quality-record <project> <task-id> redirect --direction-round 1 --cause misunderstanding --evidence <correction-id>
game-agent quality-record <project> <task-id> delivered --delivery 1 --evidence <revision-id>
game-agent quality-record <project> <task-id> accepted --delivery 1 --basis inferred --evidence <context-id>
game-agent quality-report                        # 上个完整周及前一周
game-agent quality-report --week current --project <project>
```

周报按本机周一至周日计算，也可用 `--week YYYY-MM-DD` 选取某周。首次通过率以本周第一次明确判定的任务为分母，首次判定前变更需求者除外。返工按本周首次退回的任务和交付轮次去重。纠偏占比为本周有纠偏的任务数除以有开工、纠偏或交付记录的去重任务数。

正式数据为 `week` 和 `previous`。含推断对照为 `including_inferred.week` 和 `including_inferred.previous`，两套不能相加。每期只用截至周末的证据。第二次交付才获得判定时不补作首次通过。

| 指标 | 分子 | 分母 |
|---|---|---|
| 需求理解偏差率 `misunderstanding_rate` | 本周确认误读原要求的任务数 | 本周开工、交付、纠偏、主动介入、退回或接管的去重任务数 `work_tasks` |
| 用户主动介入率 `intervention_rate` | 本周出现用户纠偏、主动干预或接管的任务数 | `work_tasks` |
| 自主一次交付成功率 `autonomous_first_pass_rate` | 第一版通过且首判前无用户纠偏、干预或接管的任务数 | 本周第一版获判定的可比任务数 `first_decided` |
| 验收覆盖率 `acceptance_coverage` | 本周首次交付且第一版在周末前获判定的任务数 | 本周首次交付任务数 `first_deliveries` |

同类复发率按本周首次确认的「项目、任务、问题类别」组合计算。仅同项目另一任务的同类问题在本次出现前已修复且通过验收，才计入分子。先回放台账历史，跨周不重置。未分类、未验收、未交付、待修正及不可读样本单列，零分母输出 `null`。历史覆盖不足时不能推断改善。

台账位于使用日志同级的 `quality/`，默认 `~/.game-agent/quality/`，证据仅存摘要。遵守自动学习开关和工程暂停标记。周报由宿主定时调用，只读读取指标，不授予合并或发布权限。

演练时仅在独立临时项目创建 `.game-agent/quality-sandbox/` 目录。带该工程路径的质量事件和查询会使用目录内的独立台账，普通 CLI/MCP 遥测与后台观察跳过该工程。全局周报不读取沙盘。宿主的原生会话采集仍需单独隔离，测试进程也应设置临时 `GAME_AGENT_USAGE_LOG` 和 `GAME_AGENT_SHARED_DIR`。

### 持续自优化

宿主启动 `game_expert_agent` Stdio MCP 时，服务从工作目录向上识别游戏工程并开始观察。用户启用 `observe_development_projects: true` 后，普通 Git、SVN、Python 等开发项目也加入观察。普通项目不用创建引擎清单。固定了工作目录的宿主可传实际项目根路径，调用 `game_profile_project(write_yaml=false, observe=true)`。仅查询画像时保留 `observe=false`。

观察只学习本工具收到的信号。普通开发项目仍用原生测试，改动后按需运行 `game_qa_scan`。没有常驻 MCP 的宿主可以在任务开始和收尾各运行一次 `game-agent improve-watch <project> --once`，遵守项目暂停和用户授权。不会自动修改角色、权限或审批标准。

可通过 `game_watchdog_status` 查看 `auto_improve.running` 和 `last_check`。观察器只分析已有的工程轨迹和本工具记录的诊断信号，不会读取其他 MCP 的对话或返回值。另一个工程在写入画像、执行批量检查、正式任务或正式波次时也会加入观察。

```bash
game-agent improve-watch <project> --interval 60  # 立即检查，之后每 60 秒检查一次
game-agent improve-watch <project> --status       # 查看 running、last_check 和最近分析结果
game-agent improve-watch <project> --once         # 单次增量检查
```

- 默认读取工程最近 100 条运行轨迹和 30 天内的结构化信号。相同工程、规则或错误码、文件的复扫只算一条学习线索。无文件依据的同类信号至多算一次，缺工程标识的历史记录跳过。轨迹次数与文件去重数取较大值，达到两次才生成候选规则。扫描不计入用户返工或复发。
- 源码安装时，通用编译错误和已知 QA 规则写入 **agent 仓库**的 `.game-agent/shared/rules/`，按引擎标签加载。可用 `GAME_AGENT_SHARED_DIR` 覆盖共享目录。普通 wheel 安装沿用用户共享目录。
- 游戏专有的错误、规则与高频返工模块写入**对应工程**的 `.game-agent/rules/`，门禁与返工摘要写入 `.game-agent/learnings.md`。原始命令和返工描述不会直接作为指令注入。新规则在后续会话或任务加载，保留同名已有规则。
- 同一工程通过文件锁保证只有一个观察器写入。持锁的 MCP 正常退出前再检查一次，其他会话每 60 秒尝试接替。状态与精简信号存放在共享目录同级的 `auto-improve/<工程标识>/`，按规范化路径区分同名工程。输入未变时只更新心跳，失败会在下一轮重试。
- 前台运行用 Ctrl+C 退出。在启动 MCP 前设置 `GAME_AGENT_AUTO_IMPROVE=0` 可关闭随会话启动的观察器。在目标工程创建 `.game-agent/auto-improve.disabled` 可暂停该工程所有观察器的自动写入，移除后恢复。手动执行 `improve --auto` 和 `run --auto-improve` 仍然有效。

## 架构文档

详见 [docs/architecture.md](docs/architecture.md) 与 [AGENTS.md](AGENTS.md)。
