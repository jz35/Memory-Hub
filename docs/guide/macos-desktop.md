# Memory Hub macOS 客户端

Mac 客户端与 Windows 共用 React 界面和 Python / SQLite / MCP 服务。当前个人使用版本在 **macOS 15.5、Apple Silicon arm64** 上验证，应用声明最低 macOS 15.0；其他系统版本和 Intel Mac 尚未实测。Linux 暂时使用 CLI 与浏览器入口。

## 安装和 Dock

本机已经构建时，运行：

```bash
bash scripts/install_macos.sh
```

安装到 `~/Applications/Memory Hub.app`，不需要管理员权限。也可以手动将 `dist/Memory Hub.app` 复制至 Applications。安装脚本只替换 Bundle ID 匹配的 Memory Hub 应用，更新前需先退出正在运行的客户端，用户数据不会被复制或删除。

在 Finder 打开 `Memory Hub.app`，然后右键 Dock 图标，选择“选项 → 在程序坞中保留”。以后直接点击图标即可启动，不需要终端、Python 或 Node。应用使用普通 Dock 身份，首版没有单独的顶部菜单栏状态图标。

- 红色关闭按钮：隐藏窗口，当前本机服务继续采集。
- 再点 Dock：恢复并聚焦窗口；最小化和 Command-H 隐藏后也可以恢复。
- 应用菜单“打开 Memory Hub”：恢复窗口。
- 应用菜单“重新登录”：申请新的一次性登录票据，登录过期后使用。
- 应用菜单“打开数据目录”：在 Finder 显示所选目录。
- 应用菜单“退出”、Command-Q 或 Dock 的“退出”：退出桌面进程，停止它自己启动的服务。

连接到终端等其他程序已经启动的服务时，退出桌面不会停止那个外部服务。重复启动同一数据目录会尝试恢复已有窗口，不新建采集器。应用退出后不会继续采集，也不注册开机自启；机器睡眠期间不持续运行，唤醒后的采集依靠文件监听和周期补扫。

## 数据位置

数据目录依次按以下规则确定：

1. 显式 `--data-dir`。
2. `MEMORY_HUB_DATA_DIR` 环境变量。
3. 已有标准目录 `~/Library/Application Support/MemoryHub/data/config.json`。
4. 已有 `~/.memory-hub` 或此前的 `~/.local/share/MemoryHub/data`。两者都有配置时要求明确选择，不自动合并。
5. 新安装使用 `~/Library/Application Support/MemoryHub/data`。

目录包含数据库、令牌、配置和 `logs/desktop.log`。程序不会向 `.app` 内写数据库。Finder 启动通常不继承终端设置的环境变量；使用自定义数据目录时，可以先显式启动并保持该实例运行：

```bash
open -a "$HOME/Applications/Memory Hub.app" --args --data-dir '/你的自定义数据目录'
```

这个参数只影响本次进程，**不会被记住为下一次 Dock 冷启动的默认目录**。需要长期使用自定义目录时，应每次通过指定参数的启动方式打开；现有旧目录则按上述识别规则复用。应用运行期间再点 Dock 会恢复当前实例。

CLI 保留原有默认目录 `.memory-hub`，不会因桌面适配改变。操作桌面数据库时显式传入路径：

```bash
.venv/bin/memory-hub --data-dir "$HOME/Library/Application Support/MemoryHub/data" status
```

升级只替换应用；卸载应用默认保留数据，备份或删除数据请单独操作。Mac / Windows 支持不代表两台机器自动同步，跨设备同步不在本轮范围。

## 从源码构建

构建环境需要 macOS、原生架构的 Python 3.11+、Node.js 22.12+ 和必要的 Xcode Command Line Tools。首次构建需要联网安装依赖；建议使用独立安装的 Python，不修改系统 Python。

```bash
# 默认寻找 python3.11；也可指定其他符合要求的 Python
MEMORY_HUB_BUILD_PYTHON=/完整路径/python3.11 bash scripts/build_macos.sh
# 构建并安装到 ~/Applications
bash scripts/build_macos.sh --install
```

脚本创建 `.desktop-build-venv-macos`，安装依赖、构建前端、运行完整 pytest 和 Ruff、生成共享图标、使用 PyInstaller 打包、执行打包后的真实 HTTP / MCP 自检并核对签名，最后生成：

- `dist/Memory Hub.app`
- `dist/MemoryHub-macOS-arm64.zip`（在 arm64 构建时）
- `dist/macos-self-test.json`

包中包含 Python、Cocoa 依赖、静态页面和分词词典，不包含个人数据或令牌。必须在 Mac 上构建 Mac 包，在 Windows 上构建 Windows 包；跨架构输出需要额外的构建环境和验收。本机使用 PyInstaller 生成的 ad-hoc 签名，不包含 Developer ID、公证或自动更新；将来提供公共下载时再完善发布流程。

## 验证与排错

开发环境：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[desktop,dev]' 'setuptools<81'
.venv/bin/python -m memory_hub.desktop --data-dir '/明确的数据目录'
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check src tests scripts packaging
.venv/bin/python scripts/check_macos_desktop.py --report work/macos-gui-check.json
```

GUI 验收脚本需要登录的 Mac 图形会话，使用临时人工项目和独立来源目录，验证真实 WKWebView 页面、MCP、复制 ID、系统保存面板、下载内容、红色关闭按钮、隐藏后采集、重复进程激活、Dock 重开回调、重新登录与服务退出。导出内容测试通过专用 delegate 指向临时目录；系统保存面板的选择与确认可另行人工核对。它不读取个人会话。打包后的启动、重开与原生退出还需对最终 `.app` 验证。

打包后的无界面自检：

```bash
'dist/Memory Hub.app/Contents/MacOS/MemoryHub' --self-test --report work/macos-self-test.json
```


启动失败时先查看所选数据目录的 `logs/desktop.log`。端口占用、认证不匹配或多个旧库需要先核对配置，不会自动换端口或创建另一份数据。备份恢复、项目授权和工具接入规则与 [Windows 客户端](windows-desktop.md) 相同。
