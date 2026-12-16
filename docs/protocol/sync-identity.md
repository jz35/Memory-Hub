# 跨设备同步任务 1：身份与迁移

2026-10-29。任务 1 已实现；队列、网络交换、云端 HTTP、配对凭据和设置界面属于后续任务。本轮只在人工数据和临时数据库验证，未升级现用数据库、重装客户端或上传私人历史。

## 数据库升级

`HubStore` 现在支持 schema 3。初始化空库无需备份；从版本 1 或 2 升级时，先在数据库旁生成一致性 SQLite 备份，再在同一 `BEGIN IMMEDIATE` 事务中更新全部表及 `user_version`。失败回滚 DDL 和版本，释放连接；未来版本明确拒绝打开，不回写旧版本号。多个连接并发首次打开，只执行一次迁移。

版本 1 的备份保留 `pre-v02-*.sqlite3` 命名；版本 2 使用 `pre-v03-*.sqlite3`。旧项目、会话、消息主键和全文检索保持不变。CLI 恢复接受版本 1、2、3 的备份，下次打开按需迁移。旧版应用不支持 schema 3，因此实际用户库升级应随支持 v3 的客户端交付进行。

新增表：`sync_devices`、`sync_roots`、`sync_projects`、`sync_sessions`、`sync_messages`。消息身份映射保留到正文删除之后，为后续同步删除标记提供身份依据；它不保留正文，不阻止已有删除操作。

## 设备身份

`HubConfig.initialize()` 创建独立的 `device.json`，`HubConfig.device_id` 提供 UUID。文件以用户私有权限原子写入，单独文件锁处理并发初始化。

设备文件不属于 SQLite 备份，也不保存云端凭据。将数据库备份恢复到另一份新安装的数据目录，会生成新设备 ID；已有会话、消息映射及其来源设备仍保留。不能复制整个数据目录里的设备文件来模拟新设备。

## 项目注册与绑定接口

`memory_hub.sync.identity.ProjectRegistry(path)` 是服务端项目注册表的 SQLite 基础实现。后续任务 3 负责 HTTP 接口、账户授权和配对；当前注册表只供本地调用与人工测试。

- `resolve_global_project(root_id: str, relative_path: str) -> str`：规范 Unicode NFC 和分隔符；同一逻辑根与相对路径返回相同 UUID。拒绝绝对路径及 `..`；仅大小写不同的路径明确报冲突。事务及唯一约束保证并发登记只产生一个项目。
- `rename_project(global_id, root_id, relative_path)`：明确重命名，保留全局 ID；冲突回滚，不覆盖另一项目。

`SyncIdentity(hub_store)` 提供本地映射：

- `bind_root(root_id, local_root)`：明确登记本机绝对根目录；拒绝静默替换已绑定目录。
- `remap_root(root_id, local_root)`：明确调整已登记根目录，适用于目录迁移。
- `resolve_path(directory, registry)`：根据唯一已绑定根取得全局项目 ID；嵌套根有多个匹配时要求消歧，不选择最短或最长候选。
- `bind_project(local_id: str, global_id: str) -> None`：显式绑定已有本地项目；重复相同绑定幂等，冲突拒绝。
- `global_project(local_id)`：读取绑定；未绑定返回 `None`。
- `session_id(local_id)`、`message_id(local_id)`：分配并持久保存稳定同步 UUID，不改原 ID，不以文本内容去重。

Windows 根 `E:/Example` 和 Mac 根 `/Users/example/Example` 可各自绑定到同一逻辑根 `personal`；项目相对路径一致时返回同一全局 ID。不同逻辑根的同名项目保持独立。解析路径不自动绑定本地项目，也没有改变 MCP 的本机路径解析行为。

## 验证

专项测试：`python -m pytest tests/test_sync_identity.py tests/test_sync_migration.py -q`，14 项通过。包括旧库与备份、失败回滚、未来版本保护、并发迁移、并发设备初始化、两端路径匹配、大小写和 Unicode、显式绑定、嵌套根歧义、项目重命名、设备恢复，以及正文删除后的身份保留。

独立代码审阅发现身份外键可能阻止正文删除，已用失败测试复现后修复。完整回归 171 项通过、6 项跳过，Ruff 通过；任务 2–6 尚未实现，不能将本任务表述为跨设备同步已可用。
