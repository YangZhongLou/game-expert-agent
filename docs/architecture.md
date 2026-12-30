# `game-expert-agent` 架构设计

> 核心原则：**1 套引擎无关核心 + 薄引擎适配器注册表 + 声明式 `.game-agent/engine.yaml` 兜底 + 本机 Python 插件扩展**。

## 1. 分层架构

```mermaid
flowchart TD
    subgraph Entries["多形态入口"]
        CLI["CLI: game-agent"]
        MCP["Stdio MCP: game_expert_agent (12 tools)"]
        Hosts["Codex / Antigravity / Claude / Cursor / VS Code / Local Hosts"]
    end

    Hosts -- "Stdio JSON-RPC" --> MCP
    CLI & MCP --> Core

    subgraph Core["引擎无关外骨骼核心"]
        Pipeline["pipeline.py (5 阶段闭环 + 熔断)"]
        Hooks["hooks.py (不可变门禁 + PreToolUse)"]
        QA["qa_static.py (多语言静态 QA)"]
        Packs["packs.py + improve.py + trace.py"]
        Bench["benchmark.py (11 用例跨引擎评测)"]
    end

    Core --> Registry["engines/registry.py (优先级 + manifest + 插件)"]

    subgraph Adapters["引擎适配层 (engines/)"]
        Unity["unity.py (priority=90)"]
        Unreal["unreal.py (priority=90)"]
        Godot["godot.py (priority=90)"]
        Cocos["cocos.py (priority=85)"]
        Three["threejs.py (priority=80)"]
        Generic["generic.py (priority=10 + engine.yaml)"]
        Ext["~/.game-agent/engines/*.py"]
    end

    Registry --> Unity & Unreal & Godot & Cocos & Three & Generic & Ext
```

## 2. 引擎探测优先级

1. 显式传入 `engine` 参数（非 `auto`）。
2. `<project>/.game-agent/engine.yaml` 中的 `base_engine` 或 `engine`（存在则 `auto_hook=True`）。
3. 遍历全部内置与本机插件适配器，按 `(confidence, priority)` 选出最佳匹配。
4. 兜底返回 `GenericAdapter`：仅在识别到已知游戏子引擎（Bevy/Defold/LÖVE/Phaser/Babylon.js/PixiJS/PlayCanvas）或存在 `.game-agent/` 配置时 `auto_hook=True`，普通非游戏仓库一律 `auto_hook=False`。

## 3. 工程观察器与主线程统筹

1. `run_stdio_server`（`mcp_server.py`）在提供工具前调用 `McpWatchers.observe`（`improve_watch.py`）。`GAME_AGENT_AUTO_IMPROVE=0` 关闭自动观察。
2. `find_game_root`（`session_hook.py`）优先识别游戏工程，止于版本库边界。仅在用户共享清单显式开启时，`find_development_root` 继续识别普通开发根目录。普通项目的会话钩子只生成内存画像，学习开关不修改游戏保护条件。
3. `watch_project`（`improve_watch.py`）持锁检查工程轨迹和诊断信号。遇到工程暂停标记时跳过分析，未拿到锁的 MCP 等待下一轮。服务退出时 `McpWatchers.close` 唤醒工作线程并等待清理。

4. `user_studios`（`roster.py`）读取用户共享清单。`load_roster` 优先选择项目清单，再用用户清单。用户路径相对共享目录解析，项目路径仍相对项目根解析。角色都使用 Markdown 正文。
5. `get_orchestrator_status`（`orchestrator.py`）返回 `coordination`，供宿主主线程选择原生角色、读取经验。自动波次还需检查 `next_wave_preview`、授权写集、门禁和执行器。未配置执行器时不消耗尝试次数。独立复验只拿 QA 角色提示，明确否决时不得放行。

## 4. 任务质量反馈

1. 主线程通过 `game_quality_event`（`mcp_server.py`）或 `quality-record`（`cli.py`）调用 `record_quality_event`（`quality.py`）。按项目和任务编号持久化，写前核验状态与交付轮次，同一事件的相同证据重试不重复计数，冲突时报错。
   `_canonical_issues`（`quality.py`）按 `ISSUE_CODES` 在写入、重试比较和历史统计时统一问题编号。各宿主通过 `quality_report` 的 `issue_codes` 读取相同分类。
   `next_delivery` 将同轮开工或反馈与已完成的交付放进同一把锁。逐项校验，通过后一次原子替换并回读，回执区分请求事件与当前任务状态。它不替宿主处理授权或识别对话，聊天交付的写入限制由宿主执行。
   主线程从上下文辨别单纯提问与含反馈的提问。新增 `uncertain` 事件需要提供 `feedback_signal`，仅接受 `partial_result` 或 `conflicting_results`。服务校验结构化依据，不接收对话原文。历史数据缺少该字段时保留原有判断。
2. `_feedback_views`（`quality.py`）在每个周末截取历史，分开明确记录与含上下文推断的记录。同一轮明确判定覆盖推断，推断冲突或不确定时不计判定。任务状态仅由明确记录推进。
3. `quality_report`（`quality.py`）汇总本周与前周。`_count_first` 跨周回看第一版是否通过以及此前是否有用户介入，`_summarize` 按任务统计需求理解偏差、用户主动介入及复发，零分母保留空值。具体分母见 [README](../README.md#真实开发任务与每周复盘)。`_coordination`（`orchestrator.py`）返回未结任务和待确认反馈，主线程结合上下文确认归属。
4. 独立的 `extract_result_meta`（`trace.py`）对诊断来源文件做摘要。`analyze_run_traces`（`improve.py`）在工程内按文件和类别去重，保留工具调用量，扫描结果不写任务台账。

## 5. 目录结构

```text
game-expert-agent/
├── pyproject.toml
├── README.md
├── AGENTS.md
├── docs/architecture.md
├── src/game_expert_agent/
│   ├── engines/          # base.py / registry.py / unity.py / unreal.py（含子目录 .uproject） / godot.py / cocos.py / threejs.py / generic.py
│   ├── executors/        # antigravity_sdk.py（可选 Google Antigravity Python SDK 执行器）
│   ├── knowledge_packs/  # common/ unity/ unreal/ godot/ cocos/ threejs/ generic/
│   ├── profiler.py       # 统一画像门面
│   ├── hooks.py          # 不可变安全边界 + PreToolUse
│   ├── roster.py         # 项目多 Agent 工作室角色库、写集冲突与分级审美判定
│   ├── worktree_pool.py  # 多 git worktree 并行池与受控本地集成分支合入/回滚
│   ├── release_gates.py  # Gate A/B/C/D 上线门禁契约解析与机检评估
│   ├── orchestrator.py   # 持久化多波次状态机、三权分立复验与 Webhook 回调
│   ├── qa_static.py      # 跨引擎静态 QA 审查
│   ├── packs.py          # 按引擎加载知识包与过滤公共规则
│   ├── trace.py          # 轨迹留痕与使用统计
│   ├── quality.py        # 真实交付、用户反馈和跨周质量统计
│   ├── improve.py        # 失败聚类、安全校验、自建技能/规则与回滚
│   ├── improve_watch.py  # 按工程持续观察、互斥与会话接替
│   ├── session_hook.py   # 游戏工程根目录识别与会话上下文注入
│   ├── pipeline.py       # 5 阶段无人值守状态机（支持 branch/worktree 与角色透传）
│   ├── benchmark.py      # 11 用例跨引擎评测集
│   ├── mcp_server.py     # 12 个伴生 L0、开发质量与编排 MCP 工具
│   ├── installer.py      # 跨 IDE 无损安装/卸载/自检
│   └── cli.py            # game-agent CLI（含 release-check/wave/approve/orchestrator-status）
└── tests/
```
