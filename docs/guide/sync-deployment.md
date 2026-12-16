# 同步服务部署与恢复

以下以 Linux、systemd、Caddy 和两台真实客户端为例。路径、域名与保留数量是部署参数。仅同步明确选定的项目。服务端可以读取正文，数据库、快照和异机副本都按私人记录保护。

## 账户、HTTPS 与重启

建立无交互登录权限的系统账户 `memory-sync`，由它独占权限 0700 的数据库目录 `/var/lib/memory-sync` 和专用备份目录 `/var/backups/memory-sync`。把已验证版本安装在管理员所有的 `/opt/memory-hub/venv`。以下为 `memory-sync.service` 示例。

```ini
[Unit]
Description=Memory Hub sync
After=network.target

[Service]
User=memory-sync
Group=memory-sync
UMask=0077
ExecStart=/opt/memory-hub/venv/bin/python -m memory_hub.sync_server --database /var/lib/memory-sync/cloud.db serve --host 127.0.0.1 --port 8766
Restart=on-failure
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

安装单元后执行 `systemctl daemon-reload` 和 `systemctl enable --now memory-sync`。使用真实域名配置 DNS 和受客户端信任的证书。例如 Caddy 站点块如下。按证书签发方式开放验证入口，客户端通过 443 访问，防火墙限制 8766。禁止记录 Authorization、配对请求体及返回值。

```caddyfile
sync.example.org {
    reverse_proxy 127.0.0.1:8766
}
```

从客户端验证证书链和域名，无凭据访问 `GET /v1/sync/status` 应返回 401。配对后用客户端同步状态验证认证成功。执行 `systemctl restart memory-sync`，检查单进程、同一数据库、原设备仍可认证，再做主机重启演练。

## 配对、凭据与撤销

以下 shell 函数以服务身份操作同一数据库。管理员先停止服务，生成每台设备独立的一次性配对码，立即启动服务。默认有效期 300 秒。

```sh
admin() {
  sudo -u memory-sync /opt/memory-hub/venv/bin/python -m memory_hub.sync_server --database /var/lib/memory-sync/cloud.db "$@"
}
systemctl stop memory-sync
admin pair --account personal
systemctl start memory-sync
```

已有项目可重复传入 `--project GLOBAL_ID` 限定授权，省略将授予账户范围权限。通过私密渠道交付配对码，在设备同步设置中填写 HTTPS 地址并配对，核对逻辑根和项目映射后启用。Windows 由当前用户的 DPAPI 保护 token，其他平台限制凭据文件为 0600。登记设备 ID、账户、授权项目及撤销时间，单独保护此台账。丢失设备时关闭入口、停止服务、执行 `admin revoke DEVICE_ID`、重启并验证旧凭据返回 401，再开放入口。已登记 ID 不能再次配对。

## 在线备份与轮换

在服务在线并持有数据库实例锁时执行 `admin backup-rotate DIRECTORY --keep N`，例如 `admin backup-rotate /var/backups/memory-sync --keep 7`。N 必须为正整数。使用专用备份目录，由服务账户运行，无需停止服务。部署前检查已安装版本的帮助是否列出此命令。

例如在服务账户 crontab 中加入下行，按主机时区每天 02:15 执行。监测退出状态、磁盘余量和最近成功时间。先在测试目录以 keep=2 连续执行三次，确认只留下最近两份且服务 PID 未变。

```cron
15 2 * * * /opt/memory-hub/venv/bin/python -m memory_hub.sync_server --database /var/lib/memory-sync/cloud.db backup-rotate /var/backups/memory-sync --keep 7
```

每次成功后将已完成的快照及其 SHA-256 通过认证加密通道传到另一主机的受限、加密存储。异机重新计算摘要、登记 UTC 时间和文件大小，单独设置保留期并监测最后一次成功复制。备份可能包含后来删除的正文与旧设备授权。按保留期清理所有副本。

### 定时轮换并复制到异机（Linux / GNU 工具）

采用异机复制时，用下面的任务替换上面的本地轮换任务。每个数据库使用专用本地目录、SSH 密钥和远端目录。先在异机准备加密存储及无 sudo 权限的接收账户，创建该账户独占的 0700 目录。以下接收脚本由管理员安装为 /usr/local/libexec/receive-memory-snapshot，允许接收账户执行。按部署修改目录及保留天数。专用公钥在该账户 authorized_keys 中配置为 `restrict,command="/usr/local/libexec/receive-memory-snapshot" ssh-ed25519 …`，省略号替换为实际公钥数据。

```bash
#!/bin/bash
set -euo pipefail
umask 077
dest=/srv/encrypted/memory-sync
days=30
[[ $days =~ ^[1-9][0-9]*$ ]]
cd -- "$dest"
exec 9>.receiver.lock
flock -n 9
IFS= read -r digest
[[ $digest =~ ^[0-9a-f]{64}$ ]]
stage=$(mktemp -d .incoming.XXXXXXXXXX)
trap 'rm -f -- "$stage/snapshot.sqlite3" "$stage/SHA256SUMS"; rmdir -- "$stage" 2>/dev/null || true' EXIT
cat > "$stage/snapshot.sqlite3"
printf '%s  snapshot.sqlite3\n' "$digest" > "$stage/SHA256SUMS"
(cd "$stage" && sha256sum --check --status SHA256SUMS)
stamp=$(date -u +%Y%m%dT%H%M%SZ)
final="verified-$stamp-${stage##*.}"
mv -T -- "$stage" "$final"
trap - EXIT
# 仅清理本专用目录中已发布且超过远端保留期的快照。
find . -regextype posix-extended -mindepth 1 -maxdepth 1 -type d \
  -regex './verified-[0-9]{8}T[0-9]{6}Z-[[:alnum:]]{10}' -mmin "+$((days * 1440))" \
  -execdir sh -ec 'for d do rm -- "$d/snapshot.sqlite3" "$d/SHA256SUMS"; rmdir -- "$d"; done' sh {} +
printf '%s %s\n' "$final" "$digest"
```

源机安装以下脚本为 /opt/memory-hub/send-snapshot，允许服务账户执行。修改顶部参数，预先通过独立渠道核对远端主机密钥指纹，再写入专用 known_hosts。使用非默认端口时条目采用 [主机]:端口。私钥仅服务账户可读（0600）。

```bash
#!/bin/bash
set -euo pipefail
umask 077
python=/opt/memory-hub/venv/bin/python
db=/var/lib/memory-sync/cloud.db
local_dir=/var/backups/memory-sync
keep=7
peer=memory-receive@backup.example.org
port=22
key=/var/lib/memory-sync/ssh/backup_key
hosts=/var/lib/memory-sync/ssh/known_hosts

exec 9>"$local_dir/.sender.lock"
flock -n 9
snapshot=$("$python" -m memory_hub.sync_server --database "$db" backup-rotate "$local_dir" --keep "$keep")
sum=$(sha256sum -- "$snapshot")
{ printf '%s\n' "${sum%% *}"; cat -- "$snapshot"; } |
  ssh -T -p "$port" -i "$key" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$hosts" \
    -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 "$peer"
```

服务账户 crontab 示例（按源机时区），日志目录需预先可写：

```cron
15 2 * * * /opt/memory-hub/send-snapshot >> /var/lib/memory-sync/backup.log 2>&1
```

轮换、传输、校验或清理失败都会使任务返回非零。调度监控应检查退出码及最近成功回执；日志重定向本身不会发告警。异机按接收时间独立保留 30 天，源机按份数保留 7 份。远端摘要清单随快照一起发布，可在取回后再次校验。

**部署验证待服务器准备后执行。** 首次以实际服务账户手动运行，核对退出码、回执、两端摘要并取回做隔离恢复。用演练目录分别模拟主机密钥不匹配、摘要错误和传输中断，核对非零退出、无新发布快照、上一份仍可恢复。放入超过远端保留期的演练副本，核对一次定时运行只清理到期副本。记录定时触发时间、传输字节、耗时与结果。

## 异机恢复与升级

1. 在隔离主机安装与快照相同的服务版本，关闭公网入口并停止服务。取回一份异机快照，比对原始摘要。保留现存目标的独立快照。
2. 用上面的 admin 函数指向隔离数据库，执行 `admin restore /secure/path/snapshot.db`。启动后仅允许演练客户端连入，核对已知记录与摘要、新 epoch 和上传暂停状态，并验证旧游标遭拒。
3. 原地恢复且现有数据库可读时，恢复自动保留其当前设备表；异机或现有库已丢失时，对照独立台账重新撤销快照之后撤销的设备。核实并补齐此后发生的删除；各客户端恢复时会重发本机已知删除和本机已上传过的记录。执行需要独占访问的命令前先停服务。无法重建删除或撤销记录时保持隔离。完成对账后停服运行 `admin resume --deletions-reconciled`，重启，逐台确认客户端恢复并验证新记录双向同步，再开放入口。
4. 升级前记录版本、配置、客户端版本与待传数，制作并验证异机快照。先在隔离副本试升级，检查认证、推拉、删除及重启。维护窗口暂停客户端写入，取最终快照，停服务并切换到固定的新版本。验收失败时隔离入口，切回旧环境并用对应版本恢复升级前快照，按上述步骤对账；单独核对维护窗口内的写入。
