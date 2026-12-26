# Unity 商业项目核心规范

- **先读标杆**：新增或修改模块前，先读取同 `.asmdef` 内 1~2 个同类实现。
- **`.meta` 与 GUID 红线**：严禁手动编辑、删除或伪造 `*.meta`；重命名或移动资源必须由 Unity Editor 或对应 VCS 完成。
- **序列化资产保护**：禁止直接文本改写 `.unity` / `.prefab` / `.asset` / `.controller` / `.mat`，需通过 L1 Editor API 操作。
- **每帧零 GC**：`Update` / `LateUpdate` / `FixedUpdate` 内禁止 LINQ、装箱、临时集合/委托分配与 `GameObject.Find`。
- **程序集边界**：严格遵守 `.asmdef` 单向依赖，Runtime 引用 `UnityEditor` 必须包裹 `#if UNITY_EDITOR`。
