# Unreal Engine（UE4 / UE5）核心规范

- **资产红线**：严禁文本修改或删除 `.uasset` / `.umap` / `.ubulk` / `.uexp`；只修改 `Source/`、`Config/` 与声明式配置。
- **模块与 Editor 边界**：遵守 `.Build.cs` 单向依赖；Runtime 模块引用 `UnrealEd.h` / `Editor.h` 等编辑器头文件必须包裹 `#if WITH_EDITOR`，Runtime `.Build.cs` 引入编辑器模块必须包裹 `if (Target.bBuildEditor)`。
- **`.generated.h` 顺序**：含 `UCLASS` / `USTRUCT` / `UENUM` 的头文件必须把 `*.generated.h` 放在最后一个 `#include`，否则 UHT 必然报错。
- **UObject GC 与判空安全**：头文件中的 `UObject*` / `AActor*` / `UActorComponent*` 成员必须标记 `UPROPERTY()` 或使用 `TObjectPtr<>`（UE5），弱引用用 `TWeakObjectPtr<>`；运行时统一用 `IsValid()` 判空（避免仅判裸指针忽略 PendingKill）。
- **构造函数与资源查找**：`ConstructorHelpers::FObjectFinder` / `FClassFinder` 仅限类构造函数内使用，严禁放入 `BeginPlay` 或 `Tick`。
- **Tick 性能纪律**：默认关闭不必要的 `PrimaryActorTick.bCanEverTick`；`Tick` / `TickComponent` 内严禁 `GetAllActorsOfClass`、`TActorIterator` 与同步 `LoadObject`，优先事件、定时器或缓存引用。
- **构建产物与 Live Coding 纪律**：严禁手改 `Binaries/`、`Intermediate/`、`Saved/`、`DerivedDataCache/`；编辑器运行且启用 Live Coding 时勿并发触发离线 UBT 覆盖 DLL，先核对锁状态。
