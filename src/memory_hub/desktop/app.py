"""Desktop entry point; GUI imports stay outside the CLI/server."""

import argparse
from contextlib import nullcontext
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import sys
import threading
from urllib.parse import urlsplit, urlunsplit

from ..config import HubConfig, InstanceLock
from .service import DesktopService, resolve_data_dir
from .platforms import get_platform
from .folders import FolderBridge

LOG = logging.getLogger(__name__)


def show_error(message):
    if sys.platform == 'win32':
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(message), 'Memory Hub', 0x10)
    elif sys.platform == 'darwin':
        try:
            from AppKit import NSAlert, NSThread
            if not NSThread.isMainThread():
                from PyObjCTools import AppHelper
                AppHelper.callAfter(show_error, message)
                return
            alert = NSAlert.alloc().init()
            alert.setMessageText_('Memory Hub')
            alert.setInformativeText_(str(message))
            alert.runModal()
        except Exception:
            if sys.stderr:
                print(message, file=sys.stderr)
    elif sys.stderr:
        print(message, file=sys.stderr)


def configure_logging(directory):
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(directory / 'desktop.log', maxBytes=2_000_000,
                                  backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.WARNING)
    # GUI executables have no stdout/stderr; dependencies still expect file objects.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8')


def icon_image(size=64):
    """Render the folded M from Brand.tsx on a light tile for both desktop themes."""
    from PIL import Image, ImageDraw

    canvas = size * 4
    image = Image.new("RGBA", (canvas, canvas))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, canvas - 1, canvas - 1), radius=canvas * 0.22, fill="#fafafa")
    ink = "#191919"

    def point(x, y):
        return (round((x + 0.5) * canvas / 36), round((y + 1) * canvas / 36))

    outline = [point(4, 25), point(4, 9)]

    def curve(cx, cy, x, y):
        # Quadratic corners use the same control points as the SVG wordmark.
        start, control, end = outline[-1], point(cx, cy), point(x, y)
        for step in range(1, 25):
            t = step / 24
            outline.append(tuple(round((1 - t)**2 * a + 2 * (1 - t) * t * b + t * t * c)
                                 for a, b, c in zip(start, control, end, strict=True)))

    curve(4, 4, 9, 4)
    outline.extend([point(20, 4), point(20, 13)])
    curve(20, 15, 22, 15)
    outline.extend([point(31, 15), point(31, 25)])
    curve(31, 30, 26, 30)
    outline.extend([point(22, 30), point(22, 21)])
    curve(22, 20, 21, 21)
    outline.extend([point(17.5, 24.5), point(14, 21)])
    curve(13, 20, 13, 21)
    outline.extend([point(13, 30), point(9, 30)])
    curve(4, 30, 4, 25)
    draw.polygon(outline, fill=ink)
    draw.polygon([point(22, 4), point(31, 13), point(26, 13)], fill=ink)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def require_webview2(webview):
    # pywebview can silently fall back to MSHTML even when edgechromium is requested.
    # React and the authentication flow require a modern engine.
    try:
        backend = webview.initialize('edgechromium')
    except Exception as exc:
        raise RuntimeError('无法加载 WebView2。请安装 Microsoft Edge WebView2 Runtime 后重试。'
                           '\nhttps://developer.microsoft.com/microsoft-edge/webview2/') from exc
    if backend.renderer != 'edgechromium':
        raise RuntimeError('需要 Microsoft Edge WebView2 Runtime，无法使用旧版 IE 内核。'
                           '\nhttps://developer.microsoft.com/microsoft-edge/webview2/')


class SystemTray:
    """Windows pystray backend runs its own message loop in a worker thread."""

    def __init__(self, app):
        import pystray
        self.app = app
        self._ready = threading.Event()
        self._cancelled = threading.Event()
        self._thread = None
        self.icon = pystray.Icon('memory-hub', icon_image(), 'Memory Hub · 本机记忆服务',
            pystray.Menu(
                pystray.MenuItem('打开 Memory Hub', lambda: app.show(), default=True),
                pystray.MenuItem('重新登录', lambda: app.relogin()),
                pystray.MenuItem('打开数据目录', lambda: app.open_data_dir()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem('退出 Memory Hub', lambda: app.request_quit()),
            ))

    def start(self):
        def ready(icon):
            if self._cancelled.is_set():
                icon.stop()
                return
            try:
                icon.visible = True
                self._ready.set()
            except Exception:
                LOG.warning('Notification icon could not be displayed')
                icon.stop()

        def loop():
            try:
                self.icon.run(setup=ready)
            except Exception:
                LOG.warning('Notification icon loop failed')
            finally:
                self.app.tray_failed()

        self._thread = threading.Thread(target=loop, name='memory-hub-tray', daemon=True)
        self._thread.start()
        if not self._ready.wait(3):
            self.stop()
            return False
        return self._thread.is_alive()

    def stop(self):
        self._cancelled.set()
        self.icon.stop()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)


class DesktopApp:
    def __init__(self, service, webview, tray_factory=SystemTray, platform=None):
        self.service = service
        self.webview = webview
        self.tray_factory = tray_factory
        self.platform = platform or get_platform()
        self.show_error = show_error
        self.reopen_ready = False
        self.activation = None
        self.window = None
        self.tray = None
        self.tray_ready = False
        self.exiting = False
        self._tray_started = False
        self._quit_lock = threading.Lock()

    def show(self):
        if self.window and not self.exiting:
            self.platform.show_window(self.window)

    def relogin(self):
        if self.exiting:
            return
        try:
            launch = urlsplit(self.service.login_url())
            # A fresh query forces document navigation: changing only #ticket
            # leaves the mounted React page alive and never exchanges the ticket.
            url = urlunsplit(launch._replace(query='desktop_login=' + secrets.token_urlsafe(12)))
            self.window.load_url(url)
            self.show()
        except Exception:
            LOG.warning('Could not renew desktop login')
            self.show()
            show_error('重新登录失败。请检查本机服务及数据目录下 logs/desktop.log，然后重试。')

    def open_data_dir(self):
        self.platform.open_directory(self.service.config.data_dir)

    def _progress(self, seconds, phase):
        if not self.window:
            return
        try:
            if seconds == 1:
                self.platform.show_window(self.window)
                self.window.run_js("""
                    const progress = document.createElement('dialog');
                    progress.textContent = '正在退出 Memory Hub，请稍候…';
                    document.body.append(progress);
                    progress.showModal();
                    progress.addEventListener('cancel', event => event.preventDefault());
                """)
            if seconds >= 5:
                notice = '，诊断信息已写入 logs/desktop.log' if seconds >= 15 else ''
                self.window.set_title(f'Memory Hub · 正在{phase}，已等待 {seconds} 秒{notice}')
        except Exception as exc:
            LOG.warning('Exit progress unavailable: %s', type(exc).__name__)

    def stop_for_exit(self):
        if not self.service.approve_exit(self.platform.confirm_exit):
            self.exiting = False
            return False
        self.service.progress = self._progress
        self.service.stop()
        return True

    def request_quit(self):
        threading.Thread(target=self.quit, name='memory-hub-exit', daemon=True).start()

    def quit(self):
        with self._quit_lock:
            if self.exiting:
                return
            self.exiting = True
        try:
            if self.platform.uses_tray or self.reopen_ready:
                if not self.stop_for_exit():
                    return
            if self.window:
                self.window.destroy()
        except Exception as exc:
            self.exiting = False
            LOG.error('Exit failed: %s', type(exc).__name__)
            self.show_error('退出失败，请重试并检查 logs/desktop.log。')

    def on_closing(self):
        if self.exiting:
            return not self.service.owned
        if self.tray_ready or self.reopen_ready:
            self.window.hide()
            return False
        if self.platform.uses_tray:
            if sys.platform == 'win32' and getattr(self.window, 'native', None) is not None:
                self.request_quit()
                return False
            self.exiting = True
            return self.stop_for_exit()
        self.exiting = True
        return True

    def tray_failed(self):
        self.tray_ready = False
        # If the notification area disappears, bring back a visible exit path.
        self.show()

    def _start_tray(self):
        if not self.platform.uses_tray or self._tray_started or self.exiting:
            return
        self._tray_started = True
        try:
            self.tray = self.tray_factory(self)
            ready = self.tray.start()
            if self.exiting:
                self.tray.stop()
            else:
                self.tray_ready = ready
        except Exception:
            LOG.warning('System tray unavailable; closing the window will exit')
            self.tray_ready = False

    def _on_shown(self):
        if hasattr(self.platform, 'style_window') and self.window:
            self.platform.style_window(self.window)
        self._start_tray()

    def run(self, menu=None):
        try:
            launch = self.service.start()
            self.platform.prepare(self, self.webview)
            self.webview.settings['ALLOW_DOWNLOADS'] = True
            self.webview.settings['ALLOW_FILE_URLS'] = False
            self._folders = FolderBridge(self)
            theme = getattr(getattr(self.service, 'config', None), 'ui_theme', 'light')
            dark = theme == 'dark'
            if theme == 'system' and sys.platform == 'win32':
                import winreg
                try:
                    key = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as settings:
                        dark = winreg.QueryValueEx(settings, 'AppsUseLightTheme')[0] == 0
                except OSError:
                    pass
            self.window = self.webview.create_window(
                'Memory Hub', url=launch, width=1440, height=960, min_size=(980, 700),
                background_color='#191919' if dark else '#ffffff', text_select=True, confirm_close=False,
            )
            self.window.state += self._folders._on_state
            self.window.events.loaded += self._folders._on_loaded
            self.window.events.closing += self.on_closing
            self.window.events.shown += self._on_shown
            window_menu = menu if (menu and getattr(self.platform, 'uses_window_menu', True)) else []
            activity = getattr(self.platform, 'collection_activity', nullcontext)
            with activity() if self.service.owned else nullcontext():
                self.webview.start(gui=self.platform.gui, private_mode=True, debug=False, menu=window_menu,
                                   localization={'global.quitConfirmation': '退出 Memory Hub？',
                                                 'global.ok': '确定', 'global.cancel': '取消',
                                                 'global.saveFile': '保存文件',
                                                 'cocoa.menu.quit': '退出', 'cocoa.menu.edit': '编辑',
                                                 'cocoa.menu.copy': '复制', 'cocoa.menu.paste': '粘贴',
                                                 'cocoa.menu.selectAll': '全选'})
        finally:
            self.exiting = True
            self.tray_ready = False
            try:
                if self.tray:
                    self.tray.stop()
            finally:
                self.service.stop()


def build_menu(app, menu_type, action_type):
    actions = [action_type('打开 Memory Hub', app.show),
               action_type('重新登录', app.relogin), action_type('打开数据目录', app.open_data_dir)]
    if app.platform.uses_tray:
        actions.append(action_type('退出 Memory Hub', app.quit))
    # Cocoa already supplies Quit/Command-Q. Its delegate must acknowledge service
    # shutdown before allowing termination; a second destructive action bypasses it.
    return [menu_type(app.platform.menu_title, actions)]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('--collaboration-relay', '--collaboration-syntax'):
        from .collaboration_helper import main as collaboration_helper
        return collaboration_helper(argv)
    parser = argparse.ArgumentParser(description='Memory Hub desktop (no startup registration)')
    parser.add_argument('--data-dir', help='Use an existing Memory Hub data directory')
    parser.add_argument('--self-test', action='store_true', help='Run isolated headless service/package checks')
    parser.add_argument('--report', type=Path, help='Self-test JSON report path')
    args = parser.parse_args(argv)
    if args.self_test:
        from .check import self_test
        return self_test(args.report)
    if sys.platform not in ('win32', 'darwin', 'linux'):
        show_error('当前系统不支持 Memory Hub 桌面客户端。')
        return 1
    try:
        directory = resolve_data_dir(args.data_dir)
        directory.mkdir(parents=True, exist_ok=True)
        configure_logging(directory / 'logs')
        # Lock before initialization: two first launches must not race creating credentials.
        with InstanceLock(directory, filename='desktop.lock'):
            config = HubConfig.initialize(directory)
            try:
                import webview
                from webview.menu import Menu, MenuAction
            except ImportError as exc:
                raise RuntimeError('缺少桌面依赖。请安装完整客户端，或安装项目的 [desktop] 依赖。') from exc
            if sys.platform == 'win32':
                require_webview2(webview)
            app = DesktopApp(DesktopService(config), webview)
            menu = build_menu(app, Menu, MenuAction)
            activation = nullcontext()
            if sys.platform == 'darwin':
                from .instance import DesktopActivation
                activation = DesktopActivation(directory, app.show)
                app.activation = activation
            with activation:
                app.run(menu=menu)
        return 0
    except Exception as exc:
        # Do not log launch URLs or raw HTTP exceptions: they may contain credentials.
        LOG.error('Desktop startup/exit failed: %s', type(exc).__name__)
        if 'already running' in str(exc):
            if sys.platform == 'darwin':
                from .instance import activate_existing
                if activate_existing(directory):
                    return 0
                message = 'Memory Hub 已在运行，但尚未恢复窗口，请稍后点击 Dock 图标重试。'
            elif sys.platform == 'win32':
                message = '此数据目录的 Memory Hub 已在运行，请从系统托盘打开窗口。'
            else:
                message = '此数据目录的 Memory Hub 已在运行，请回到现有窗口。'
        elif isinstance(exc, RuntimeError):
            message = str(exc)
        else:
            hint = {
                'win32': '请检查 Microsoft Edge WebView2 Runtime。',
                'darwin': '请检查 macOS 桌面依赖和数据目录权限。',
                'linux': '请检查 GTK WebKit、图形会话和数据目录权限。',
            }[sys.platform]
            message = '客户端启动失败，详情请查看数据目录下 logs/desktop.log。\n' + hint
        show_error(message)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
