# Unreal Engine（UE4 / UE5）核心规范

- **资产红线**：严禁文本修改或删除 `.uasset` / `.umap` / `.ubulk` / `.uexp`；只修改 `Source/`、`Config/` 与声明式配置。
- **模块与 Editor 边界**：遵守 `.Build.cs` 单向依赖；Runtime 模块引用 `UnrealEd.h` / `Editor.h` 等编辑器头文件必须包裹 `#if WITH_EDITOR`。
- **UObject GC 安全**：头文件中的 `UObject*` / `AActor*` / `UActorComponent*` 成员必须标记 `UPROPERTY()` 或使用 `TObjectPtr<>`（UE5），弱引用用 `TWeakObjectPtr<>`。
- **Tick 性能纪律**：`Tick` / `TickComponent` 内严禁 `GetAllActorsOfClass`、`TActorIterator` 与同步 `LoadObject`；优先使用事件/定时器或缓存引用。
- **构建产物隔离**：严禁手改 `Binaries/`、`Intermediate/`、`Saved/`、`DerivedDataCache/`。
