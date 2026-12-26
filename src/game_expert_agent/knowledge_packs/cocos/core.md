# Cocos Creator（2.x / 3.x）核心规范

- **`.meta` 与场景红线**：严禁手动修改或删除 `*.meta`，严禁文本裸改 `.scene` / `.fire` / `.prefab` / `.mtl` / `.anim`。
- **每帧零查找与分配**：`update` / `lateUpdate` 内禁止 `find()`、`getComponent()`、`getComponentsInChildren()`、`resources.load()` 与频繁 `new Vec3/Color/Mat4/Quat/Node`，请缓存节点与复用临时变量。
- **事件与节点池回收**：`onEnable`/`onLoad` 注册的 `node.on`、`director.on` 必须在 `onDisable`/`onDestroy` 中成对 `off`；动态资产用 `assetManager` 管理引用计数。
- **类型检查收尾**：修改 `.ts` 后优先运行 `tsc --noEmit` 与工程测试脚本验证 0 Error。
