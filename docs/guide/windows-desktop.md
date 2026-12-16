# Memory Hub Windows 客户端

客户端复用网页版的全部项目、会话、主题、工具接入和数据管理功能。支持 Windows 10/11 x64，使用 Microsoft Edge WebView2 Runtime。**默认不开机自启，也不会写入启动目录、注册表 Run 项或计划任务。打开客户端时才启动本机服务。**

## 安装与桌面入口

有发布 ZIP 时，先完整解压，再双击其中的 `Install.cmd`。安装到当前用户 `%LOCALAPPDATA%/Programs/MemoryHub`，在桌面和开始菜单创建 **Memory Hub** 快捷方式并打开客户端，无需管理员权限。更新前请从托盘退出正在运行的客户端，再安装。不要只复制 EXE；它依赖同目录的 `_internal`。

从源码构建时，安装 64 位 Python 3.11+（推荐 3.12）、Node.js 22.12+ 以及 WebView2，然后双击仓库根目录的 **Install Memory Hub.cmd**。首次构建需联网下载依赖；脚本会创建独立构建环境、构建前端、跑测试、打包、运行打包自检，全部成功后再安装和创建快捷方式。耗时取决于网络。已安装客户端日常启动无需 Python、Node 或终端。

安装器拒绝覆盖非空的其他程序/文档目录，仅更新带有 Memory Hub 安装标记的目录。不要把个人文件放在应用安装目录中。

也可在项目目录 PowerShell 中运行：

```powershell
# 仅构建，输出 dist/MemoryHub/MemoryHub.exe
powershell -ExecutionPolicy Bypass -File scripts/build_windows.ps1
# 构建并安装，明确沿用已有数据目录
powershell -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -Install -DataDir 'D:/codex/memory-hub-data'
```

构建后的 dist 目录包含应用文件夹、安装脚本及 Install.cmd。打包整个目录后可在其他 Windows 电脑安装；本机数据和令牌不会被打包。[Windows CI](../../.github/workflows/windows-desktop.yml)

## 数据和后台行为

数据目录按以下优先级选择：启动参数 `--data-dir`、`MEMORY_HUB_DATA_DIR` 环境变量、已有 `D:/codex/memory-hub-data/config.json`、`%LOCALAPPDATA%/MemoryHub/data`。安装脚本会把最终选择的目录写入快捷方式参数，使以后启动保持一致。使用其他旧目录时务必传入该目录。安装与数据必须分开放置，升级不会复制或删除旧数据库。不要使用打包输出目录保存数据。

- 双击桌面快捷方式：认证并复用所选目录的已有服务；未运行时自动启动。
- 关闭窗口：成功显示托盘图标后隐藏窗口，继续采集；托盘不可用时关闭即退出。
- 托盘“打开 Memory Hub”：恢复窗口。重复启动同一数据目录会提示从托盘打开，避免多个窗口。
- 菜单/托盘“重新登录”：重新申请一次性票据。服务重启或八小时登录过期后可用。
- 菜单/托盘“退出 Memory Hub”：关闭桌面程序及它自己启动的服务；原本由终端等启动的外部服务继续运行。
- 菜单“打开数据目录”：查看数据库、配置和 `logs/desktop.log`。

本版本不提供开机自启开关。后台仅在本次手动启动后运行。服务端口沿用配置，冲突时明确报错，不自动改端口或建立另一份记忆。接入配置、项目授权、默认跳过历史、删除确认等规则与网页版相同。导出会打开系统保存对话框；备份路径仍在项目设置中填写。消息 ID 复制使用 WebView2 的剪贴板权限及用户点击操作。

## 检查与排错

WebView2 缺失时，先安装微软官方 [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)，再启动客户端。客户端拒绝回退到旧版 IE 内核。

“认证凭据与数据目录不符”通常表示端口属于另一套数据目录。核对快捷方式参数及目录内 config.json 的端口。不要删除令牌或改端口来绕过问题。端口被占用、服务启动失败和重复运行会显示错误提示；日志只在本机数据目录保存。

无 GUI 的打包自检仅使用临时目录与人工文本，不读取个人会话：

```powershell
$Check = Start-Process '.\MemoryHub.exe' -ArgumentList '--self-test --report "C:\Temp\hub-check.json"' -PassThru -Wait
$Check.ExitCode
Get-Content 'C:\Temp\hub-check.json'
```

自检覆盖真实 HTTP 认证、一次性登录、静态资源、中文搜索、MCP 调用、已有服务复用及优雅退出。自检成功**不代表** WebView2 窗口、托盘或快捷方式已人工验证。

Windows 本机交付验收：双击桌面快捷方式；核对旧项目和消息；检索原文并复制 ID；导出 JSON；关闭窗口后新增一条已授权项目会话再从托盘打开核对；重新登录；明确退出后检查自有服务停止；重新打开确认数据仍在。核对任务管理器“启动应用”没有新增 Memory Hub。

## 开发

```powershell
python -m pip install -e '.[desktop,dev]'
python -m memory_hub.desktop --data-dir 'D:/codex/memory-hub-data'
python -m memory_hub.desktop --self-test --report work/desktop-self-test.json
python -m pytest -q
python -m ruff check src tests scripts packaging/windows
# Windows 安装目录保护、快捷方式和末尾反斜杠原生参数回归
powershell -ExecutionPolicy Bypass -File scripts/test_windows_install.ps1
```

Linux 可以运行无 GUI 自检及后端/浏览器测试；Windows EXE 必须在 Windows 构建，不能把 Linux 测试结果当作 Windows 窗口、托盘或桌面安装结果。
