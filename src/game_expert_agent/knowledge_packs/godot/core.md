# Godot（3.x / 4.x）核心规范

- **元数据与缓存红线**：严禁手改 `.import` / `.uid` 与 `.godot/` 缓存目录，以及二进制 `.scn` / `.res` / `.ctex`。
- **信号与生命周期**：`connect` 的信号与创建的临时节点须成对解绑或释放；避免场景卸载后回调悬空。
- **每帧零重操作**：`_process` / `_physics_process` 内禁止 `get_node()`、`find_child()` 与 `load()` / `ResourceLoader.load()`，应在 `_ready()` 用 `@onready` 缓存。
- **强类型 GDScript**：核心玩法脚本推荐标注参数与返回类型，便于 headless 解析与重构排查。
- **C# 工程纪律**：存在 `.csproj` 时禁止裸 `async void`，并在 `_Process` 中避免集合/LINQ 分配。
