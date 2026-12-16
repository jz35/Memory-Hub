# 独立同步服务（任务 3）

本阶段只用人工数据验证。服务端可读明文；没有部署、没有接触私人记录。客户端网络循环、界面和真实双端验收仍属于任务 4–6。

## 启动与管理员操作

在已安装本项目的 Python 环境中运行。数据库使用独立目录，不能指向本地 HubStore。

```powershell
python -m memory_hub.sync_server --database work/cloud/cloud.db pair --account personal
python -m memory_hub.sync_server --database work/cloud/cloud.db serve
```

默认监听 `127.0.0.1:8766`，仅一个进程。设备将配对码和本地稳定 `device_id` 发送至 `POST /v1/devices/enroll`，保存返回的独立 token；之后使用 `Authorization: Bearer <token>`。配对码默认 300 秒有效，最多 600 秒且只能使用一次。服务端仅保存凭据摘要。

管理员命令使用同一独占锁，因此配对、撤销、备份和恢复时先停止服务。可在首次启动前生成多个配对码。`pair --project <global_id>` 可重复指定项目，限制设备权限；省略时允许该账户所有项目与登记新项目。账户名由管理员配对决定，设备不能自行切换账户。

```powershell
python -m memory_hub.sync_server --database work/cloud/cloud.db revoke DEVICE_ID
python -m memory_hub.sync_server --database work/cloud/cloud.db backup work/cloud-backup.db
python -m memory_hub.sync_server --database work/cloud/cloud.db restore work/cloud-backup.db
python -m memory_hub.sync_server --database work/cloud/cloud.db cleanup
```

撤销立即拒绝后续请求并清理该设备的暂存块。设备 ID 不得重复登记。未来凭据轮换需单独设计，不能通过伪装新来源修改旧消息。

## HTTP 契约

| 接口 | 请求与结果 |
| --- | --- |
| `POST /v1/devices/enroll` | `{code, device_id}` → `{device_id, token}` |
| `POST /v1/projects/resolve` | `{root_id, relative_path}` → `{global_project_id}` |
| `POST /v1/sync/push` | `{operations: [SyncOperation...]}` → `{acknowledged: [op_id...]}` |
| `GET /v1/sync/pull?cursor=...&limit=100` | `{operations, cursor, has_more}` |
| `GET /v1/sync/status` | `{protocol_version, epoch, uploads_paused}` |

项目登记沿用任务 1 的路径规范化；账户、逻辑根和相对路径共同决定项目，同一路径大小写歧义返回冲突。设备来源、实体所属项目、会话来源和修订受服务端验证。同一原生会话可跨多个项目，服务端记录会话出现过的项目；消息只能写入其会话已登记的项目，受限设备只拉取授权项目内的操作。任何操作失败整批回滚；相同 ID/相同内容重试返回确认，内容改变返回 409。

JSON 请求流在解析前限制 1 MiB；每批 1–100 个操作。拉取同时限制最多 100 项和约 1 MiB 编码体积，按服务端序号排列。游标为 `epoch:sequence`，不表示消息发生时间。401 表示凭据失败，403 表示权限不足，409 表示身份/修订/游标冲突，413 表示体积超限，400 表示格式错误。

## 大操作传输

大操作仍是完整的 protocol version 1 `SyncOperation`，没有新增本地操作类型。

1. 将操作编码为 UTF-8 JSON。推荐直接使用 `SyncOperation.encode()`，下载使用该规范编码。
2. `POST /v1/uploads`：`{global_project_id, entity_id, size, sha256}`，返回 `{upload_id, chunk_size}`。
3. 每块 `PUT /v1/uploads/{upload_id}/chunks/{index}`，从 0 开始，二进制请求体。每块固定 262144 字节，末块为剩余字节。允许同内容重试，禁止覆盖已有块。
4. `POST /v1/uploads/{upload_id}/commit` 检查完整长度、SHA-256、操作内容与清单一致、来源与权限，之后原子写入日志。未完成不会出现在拉取中。

单操作上限 32 MiB，每设备暂存额度 64 MiB。超过上限明确报错，客户端必须保留队列，不能截断。暂存记录一小时后到期；请求处理和管理员 `cleanup` 清理到期块。停止服务期间不会运行清理，下一次请求会处理。

拉取中超过 256 KiB 的条目为 `{download: op_id, size, sha256, chunks, epoch}` 描述符。依次调用 `GET /v1/operations/{op_id}/chunks/{index}?epoch=...`，重组并验证长度和摘要，再解析为原始操作。任务 4 客户端必须先完成这些步骤，才能把整页传入本地 `apply_batch` 并推进游标。下载期间删除会返回 404，应重新拉取该页获取删除标记；epoch 变化返回 409，进入恢复流程。

## 删除和恢复

全局删除清除消息历次正文及关联暂存块，保留身份、不可变摘要收据和 tombstone。旧正文操作被跳过，不会以同一 ID 改写成另一种操作。已确认操作的重试仍可获得确认。离线旧修订只保存无正文收据，不重新出现；删除后禁止为该消息创建新上传。新操作 ID 携带的修订不高于已有修订时（重试、恢复后补传）同样只确认、不生成可下载操作；会话仅在首次出现于某个项目时可下载。

数据库启用 SQLite `secure_delete`。已制作的备份不会被追溯修改，备份保留期和外部副本清理属于任务 6；不能把在线正文删除解释为全部备份立即擦除。

恢复先检查备份完整性与表结构，在磁盘临时库更新 epoch 并暂停上传，再通过 SQLite backup API 替换目标。旧游标和旧下载 epoch 被拒绝；暂存块和配对码不恢复。目标库可读时保留其当前设备表，备份之后的撤销和新登记设备不会回退；目标库已丢失（异机灾难恢复）时必须按台账重新撤销。备份后的删除可能不在备份中，客户端恢复时会重发本机已知的删除；确认删除完整后再执行：

```powershell
python -m memory_hub.sync_server --database work/cloud/cloud.db resume --deletions-reconciled
```

此开关是管理员明确确认，不自动证明删除完整。无法证明时保持暂停。恢复时应保持网络入口关闭直至凭据撤销对账完成。自动客户端恢复、备份保留与部署 HTTPS 留给后续任务。

## 验证

### 2026-11-05 v0.3 任务三：热路径索引

服务启动时以 `CREATE INDEX IF NOT EXISTS` 补齐 `operations(entity)`、`operations(account,seq)`、`uploads(entity)`、`uploads(device)`。已有库首次启动会建索引，所需时间和额外空间随数据量增长；后续写入也需要维护索引。没有更改提交持久性、日志模式、epoch 或 protocol version 1。


专项测试覆盖配对有效期及单次使用、撤销、账户/项目隔离、跨项目会话、来源伪造、修订冲突、失败整批回滚、分页、任务 2 实际导入、正文删除、断线分块、摘要错误、块冲突、过期清理、恢复 epoch、独占访问和 CLI。所有记录均为人工数据。

最终完整回归：`.venv/Scripts/python.exe -m pytest --basetemp=work/task3-full-final -q`，198 通过、1 跳过，保留两项现有依赖警告。Ruff 与 `git diff --check` 通过。Windows 受限环境的 TestClient 线程停滞，使用正常系统权限完成验证。
