"""Platform selection stays headless until the desktop is launched."""

import ctypes
import logging
import os
import subprocess
import sys

LOG = logging.getLogger(__name__)


class WindowsPlatform:
    gui = 'edgechromium'
    uses_tray = True
    uses_window_menu = False
    menu_title = 'Memory Hub'

    def prepare(self, app, webview):
        def system_close(sender, event):
            if str(event.CloseReason) != 'WindowsShutDown' or not app.tray_ready:
                return
            if app.exiting:
                event.Cancel = app.service.owned
                return
            event.Cancel = True
            app.exiting = True
            try:
                if app.service.approve_exit(self.confirm_exit):
                    app.service.stop()
                    event.Cancel = False
            finally:
                if event.Cancel:
                    app.exiting = False

        self.system_close = system_close

    def confirm_exit(self):
        # MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND
        return ctypes.windll.user32.MessageBoxW(
            None, '仍有 Agent 任务正在运行。退出将中断执行或审查，已保存的记录会保留。是否停止任务并退出？',
            'Memory Hub', 0x10134,
        ) == 6

    def style_window(self, window):
        if sys.platform != 'win32':
            return
        native = getattr(window, 'native', None)
        if native is not None and not getattr(self, '_close_registered', False):
            native.FormClosing += self.system_close
            self._close_registered = True
        handle = getattr(native, 'Handle', None)
        if handle is None:
            return
        try:
            hwnd = handle.ToInt64() if hasattr(handle, 'ToInt64') else int(handle)
            if not hwnd:
                return
            dwmapi = ctypes.windll.dwmapi
            # Windows 11 DWM attributes (COLORREF is 0x00BBGGRR).
            # Match the warm sage-paper chrome (#eff2ec caption, #1f2823 text, #d8dfd4 border).
            for attr, color in ((35, 0x00ECF2EF), (36, 0x0023281F), (34, 0x00D4DFD8)):
                value = ctypes.c_int(color)
                dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(attr),
                    ctypes.byref(value),
                    ctypes.sizeof(value),
                )
        except Exception:
            LOG.warning('Could not recolor the native window caption')

    def open_directory(self, directory):
        os.startfile(str(directory))

    def show_window(self, window):
        window.show()
        window.restore()


class LinuxPlatform:
    gui = 'gtk'
    uses_tray = False
    uses_window_menu = False
    menu_title = 'Memory Hub'

    def prepare(self, app, webview):
        try:
            backend = webview.initialize(self.gui)
        except (ImportError, RuntimeError) as exc:
            raise RuntimeError('无法加载 GTK WebKit。请检查安装包依赖与图形会话。') from exc
        if backend.__name__ != 'webview.platforms.gtk':
            raise RuntimeError('无法加载 GTK WebKit。请检查安装包依赖与图形会话。')

    def open_directory(self, directory):
        subprocess.run(['xdg-open', str(directory)], timeout=10, check=True)

    def show_window(self, window):
        window.show()
        window.restore()


def get_platform():
    if sys.platform == 'win32':
        return WindowsPlatform()
    if sys.platform == 'darwin':
        from .macos import MacPlatform
        return MacPlatform()
    if sys.platform == 'linux':
        return LinuxPlatform()
    raise RuntimeError('当前系统不支持 Memory Hub 桌面客户端。')
