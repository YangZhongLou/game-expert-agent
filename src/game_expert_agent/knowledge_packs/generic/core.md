# 通用与自研游戏引擎规范

- **先声明引擎契约**：建议通过 `.game-agent/engine.yaml` 声明 `compile_command`、`test_command`、`log_paths`、受保护目录与资产后缀，零代码接入确定性闭环。
- **构建产物隔离**：严禁手改 `build/`、`dist/`、`out/`、`target/`、`bin/`、`obj/` 等生成目录。
- **热路径纪律**：帧更新/物理步进/渲染回调内避免堆分配、同步 IO 与全场景遍历。
- **错误不静默吞掉**：保持最小边界校验与清晰错误上下文，禁止空 `catch` 或裸 `except: pass`。
