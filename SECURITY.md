# Security · 安全说明

## Report privately · 私下报告

Use [GitHub private vulnerability reporting](https://github.com/jz35/Memory-Hub/security/advisories/new) if available. If the form is unavailable, open an issue titled **Private security contact requested** with no technical details. Wait for a private channel before sharing anything sensitive. Never post an exploit, database, conversation, credential or raw log publicly.

优先使用上方的 GitHub 私密漏洞报告入口。若入口未启用，请仅在公开 Issue 中请求私密联系方式，等维护者提供渠道后再发送详情。请勿公开漏洞细节、对话、数据库、凭据或原始日志。

In private, include the version or commit, OS, affected component, impact and minimal steps using synthetic data. State whether sync, MCP or task execution was enabled. The current release and active development branch are the primary triage targets. Older versions have no guaranteed backports.

私下说明版本、系统、影响范围和合成数据复现步骤，并说明是否启用了同步、MCP 或任务执行。优先排查当前发布版与开发分支，旧版本不保证回补。

## Data boundaries · 数据边界

- **Local storage.** Treat the entire data directory, backups and exported files as private. Keep the local service on loopback and restrict file access to your account.
- **MCP.** Retrieved text may enter an external model's context. Review client configuration and grant access only to intended projects. Treat retrieved messages and tool output as untrusted input.
- **Hooks.** `/admin/hooks/*` requires loopback access with the local `admin.token` and rejects browser `Origin` headers. Project hook configs are previewed and reversible, injected context is framed as untrusted historical data and sanitized before storage, and hooks never authorize edits or external execution.
- **Sync.** HTTPS protects transport. The configured server can read synchronized records. Protect snapshots and revoke lost devices.
- **Execution.** A local CLI can contact a remote provider. Check the workspace, file scope, approved operations and destination before starting a task. Review the resulting diff before applying changes.

本地目录、备份和导出文件都可能包含私人信息。同步服务器可以读取同步内容，模型服务商可能收到检索片段或任务数据。使用前核对项目范围及目标服务，执行后检查差异。

If a secret leaks, revoke or rotate it immediately, restrict access to affected data, then coordinate removal from logs, history and copies. Deleting the latest file alone leaves older copies accessible.
