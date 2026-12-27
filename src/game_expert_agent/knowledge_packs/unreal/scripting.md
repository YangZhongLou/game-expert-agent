# Unreal Engine 脚本插件规范（UnLua / PuerTS / SLua / AngelScript）

- **跨语言热路径零分配**：避免在 `Tick` / 高频循环中跨边界构造临时 `FVector` / `FTransform` / `TArray` / `TMap` 或重复反射查找，优先复用预分配缓冲或把热点计算留在 C++。
- **UObject 生命周期判空**：跨帧持有 Actor / Component / Widget 引用前必须核对有效性（`IsValid` / `UE.IsValid`），严禁假设对象在异步回调或延迟后仍存活。
- **事件与定时器清理**：在 `EndPlay` / `Destruct` / `OnDestroy` 中对称解绑全部委托监听、输入绑定与定时器句柄，防止回调命中已销毁脚本实例或泄漏闭包。
- **绑定与生成物边界**：严禁手改自动生成的 `.d.ts`、Lua 注解或反射胶水代码；C++ 接口签名变动后通过对应导出流程重新生成。
