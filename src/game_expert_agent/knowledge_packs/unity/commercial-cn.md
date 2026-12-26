# 国内商业 Unity 技术栈规范（HybridCLR / YooAsset / Luban / SVN）

- **HybridCLR 热更隔离**：热更程序集与 AOT 程序集边界清晰；新增泛型值类型/反射调用须检查补充元数据或 `link.xml`。
- **YooAsset 资源句柄**：所有 `LoadAssetAsync` / `LoadAssetSync` 返回的 `AssetHandle` 必须持有并在释放阶段调用 `Release()`。
- **Luban 配表产物**：自动生成的配置代码与数据文件禁止手改；字段变更必须回到导表流程重新生成。
- **SVN 工作副本纪律**：禁止绕过 SVN 删除受管目录与 `.meta`；禁止自动执行 `svn commit` 或 `svn revert -R`。
