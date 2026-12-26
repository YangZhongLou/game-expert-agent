# `game-expert-agent` 架构设计

> 核心原则：**1 套引擎无关核心 + 薄引擎适配器注册表 + 声明式 `.game-agent/engine.yaml` 兜底 + 本机 Python 插件扩展**。

## 1. 分层架构

```mermaid
flowchart TD
    subgraph Entries["多形态入口"]
        CLI["CLI: game-agent"]
        MCP["Stdio MCP: game_expert_agent (7 tools)"]
        Hosts["Antigravity / Claude / Cursor / VS Code / Local Hosts"]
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

## 3. 目录结构

```text
game-expert-agent/
├── pyproject.toml
├── README.md
├── AGENTS.md
├── docs/architecture.md
├── src/game_expert_agent/
│   ├── engines/          # base.py / registry.py / unity.py / unreal.py / godot.py / cocos.py / threejs.py / generic.py
│   ├── knowledge_packs/  # common/ unity/ unreal/ godot/ cocos/ threejs/ generic/
│   ├── profiler.py       # 统一画像门面
│   ├── hooks.py          # 不可变安全边界 + PreToolUse
│   ├── qa_static.py      # 跨引擎静态 QA 审查
│   ├── packs.py          # 按引擎加载知识包与过滤公共规则
│   ├── trace.py          # 轨迹留痕与使用统计
│   ├── improve.py        # 失败聚类、安全校验、自建技能/规则与回滚
│   ├── pipeline.py       # 5 阶段无人值守状态机
│   ├── benchmark.py      # 11 用例跨引擎评测集
│   ├── mcp_server.py     # 7 个伴生 L0 MCP 工具
│   ├── installer.py      # 跨 IDE 无损安装/卸载/自检
│   └── cli.py            # game-agent CLI
└── tests/
```
