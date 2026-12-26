# UGUI 与 URP 工程规范

- **Canvas 动静分离**：高频变化元素（血条、倒计时、动画图标）独立放在子 Canvas，避免单帧触发整屏 Rebuild。
- **Raycast Target 最小化**：非交互文本、装饰图、背景图一律关闭 `Raycast Target`。
- **慎用嵌套 LayoutGroup**：高频滚动列表使用对象池或虚拟列表。
- **URP RenderPass 清理**：自定义 `ScriptableRenderPass` 申请的 `RTHandle` 与临时 RT 必须在 `Dispose` / `OnCameraCleanup` 中释放。
- **保护合批**：优先使用 `MaterialPropertyBlock` 或共享材质，兼容 SRP Batcher。
