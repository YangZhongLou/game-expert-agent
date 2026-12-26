# game-expert-agent 仓库工程规范

1. **定位**：面向全引擎游戏项目（Unity / Unreal / Godot / Cocos Creator / Three.js / 自研引擎）的**薄底座工程化外骨骼 + 伴生 L0 MCP**，独立于 `unity-expert-agent`。
2. **命名与隔离**：包名 `game_expert_agent`，CLI `game-agent`，MCP 服务名 `game_expert_agent`，工程目录 `.game-agent/`，用户全局目录 `~/.game-agent/`，环境变量前缀 `GAME_AGENT_*`。单测必须隔离用户真实目录，严禁触碰 `~/.gemini/` 或 `~/.game-agent/`。
3. **不可变安全边界**：`hooks.py` 严禁被自动改进流程修改；`.game-agent/engine.yaml` 只能**追加**保护项，绝不允许移除基础引擎红线；`PreToolUse` 仅对 `auto_hook=True` 的游戏工程或含 `.game-agent/engine.yaml` 的目录生效。
4. **跨引擎关键坑**：
   - Cocos Creator 探测必须先排除存在 `ProjectSettings/` 的目录（防止 Windows 大小写不敏感误判 Unity）。
   - Unity `.asset` 用缩进/正则扫描（禁 PyYAML）；`find_unity_executable` 精确匹配版本；`-runTests` 禁止传 `-quit`；启动前清理旧日志与旧 XML。
   - `mcp 2.x` 使用 `from mcp.server.mcpserver import MCPServer`；Stdio 模式禁向 stdout 输出非 JSON-RPC 文本。
   - 知识包与自建规则单文件 `≤ 80` 行，自定义规则总预算 `≤ 240` 行；公共规则按 frontmatter `engine` 标签过滤。
5. **验收命令**：
   - `.venv\Scripts\pytest.exe -v`
   - `.venv\Scripts\game-agent.exe bench --executor reference`（须 `11/11`）
   - `.venv\Scripts\game-agent.exe bench --executor noop`（须 `0/11`）
6. **私有配置与内部工具隔离**：严禁把本机私有配置、内部工具名或私有模型 ID 写入公开仓库或 `.gitignore`；统一放在 `~/.game-agent/{models.yaml,executors/,hosts/,engines/}`（若存在本地测试则写入 `.git/info/exclude`）。
