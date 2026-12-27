# Unreal Engine GAS 与网络复制规范

- **GAS 属性权威**：仅在服务器或预测上下文通过 `GameplayEffect` 修改 `AttributeSet` 属性；`PostGameplayEffectExecute` 负责 clamp 与衍生状态同步，避免业务层直接硬改 `CurrentValue`。
- **GameplayAbility 收尾**：每次激活的能力在完成、取消或异常退出路径都必须调用 `EndAbility()`，清理已创建的 AbilityTask、委托与 `GameplayCue`。
- **Replication 注册**：所有 `UPROPERTY(Replicated)` / `ReplicatedUsing` 属性必须在 `GetLifetimeReplicatedProps` 中通过 `DOREPLIFETIME` 或 `DOREPLIFETIME_CONDITION` 注册。
- **RPC 校验与权限**：状态变更类 `Server` RPC 必须配合 `_Validate` 校验参数范围与频率，关键逻辑入口核对 `HasAuthority()`，禁止信任客户端传入的伤害或道具数量。
- **带宽收敛**：严禁在高频循环或 `Tick` 中发送 `NetMulticast` RPC；持续状态优先走属性复制或条件复制，瞬态表现优先 `GameplayCue` 或非可靠事件。
