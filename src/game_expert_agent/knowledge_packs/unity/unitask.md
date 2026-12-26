# UniTask 异步规范

- **绑定销毁令牌**：`MonoBehaviour` 内发起的异步等待必须传入 `this.GetCancellationTokenOnDestroy()`。
- **禁裸 `async void`**：除 Unity 事件签名外禁止 `async void`；即发即忘使用 `UniTaskVoid` 并配合 `.Forget()`。
- **避免热路径闭包分配**：高频循环内优先使用 `UniTask.Yield` / `UniTask.NextFrame`。
- **正确处理取消异常**：捕获异常时单独放行 `OperationCanceledException`，不得静默吞错。
