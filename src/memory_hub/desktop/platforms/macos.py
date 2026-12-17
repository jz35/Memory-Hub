"""Cocoa integration for pywebview 6.2.1; all native UI work uses its main loop."""

from contextlib import contextmanager
import logging
import subprocess
import threading

LOG = logging.getLogger(__name__)


class MacPlatform:
    gui = 'cocoa'
    uses_tray = False
    uses_window_menu = True
    menu_title = '__app__'  # pywebview merges these actions into its native app menu.

    @contextmanager
    def collection_activity(self):
        from Foundation import NSActivityUserInitiatedAllowingIdleSystemSleep, NSProcessInfo

        process = NSProcessInfo.processInfo()
        # Closing the last window should not let App Nap suspend the local collector.
        activity = process.beginActivityWithOptions_reason_(
            NSActivityUserInitiatedAllowingIdleSystemSleep, 'Keep Memory Hub collection available')
        try:
            yield
        finally:
            process.endActivity_(activity)

    def style_window(self, window):
        native = getattr(window, 'native', None)
        if native is None:
            return

        def style():
            import AppKit
            import Quartz

            webview = self._browser_view.instances[window.uid].webview
            surface = (239 / 255, 242 / 255, 236 / 255, 1)
            native.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameAqua))
            native.setBackgroundColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*surface))
            native.setStyleMask_(native.styleMask() | AppKit.NSWindowStyleMaskFullSizeContentView)
            native.setTitlebarAppearsTransparent_(True)

            # Paint behind the title bar and lay out the page below the native controls.
            container = AppKit.NSView.alloc().initWithFrame_(native.contentView().frame())
            container.setWantsLayer_(True)
            color_space = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
            container.layer().setBackgroundColor_(Quartz.CGColorCreate(color_space, surface))
            native.setContentView_(container)
            container.addSubview_(webview)
            webview.setTranslatesAutoresizingMaskIntoConstraints_(False)
            content = native.contentLayoutGuide()
            AppKit.NSLayoutConstraint.activateConstraints_([
                webview.topAnchor().constraintEqualToAnchor_(content.topAnchor()),
                webview.bottomAnchor().constraintEqualToAnchor_(content.bottomAnchor()),
                webview.leadingAnchor().constraintEqualToAnchor_(content.leadingAnchor()),
                webview.trailingAnchor().constraintEqualToAnchor_(content.trailingAnchor()),
            ])
            native.makeFirstResponder_(webview)

        self.dispatch(style)

    def prepare(self, app, webview):
        from PyObjCTools import AppHelper

        backend = webview.initialize('cocoa')
        if backend.renderer != 'wkwebview':
            raise RuntimeError('无法加载 macOS WKWebView，请检查 Cocoa 桌面依赖。')
        self.dispatch = AppHelper.callAfter
        self._browser_view = backend.BrowserView
        self.native_app = backend.BrowserView.app
        self._base_delegate = backend.BrowserView.AppDelegate
        platform = self

        # Extend, rather than replace, pywebview's Cocoa window/event implementation.
        class MemoryHubApplicationDelegate(self._base_delegate):
            def applicationShouldHandleReopen_hasVisibleWindows_(self, sender, visible):
                app.show()
                return True

            def applicationShouldTerminateAfterLastWindowClosed_(self, sender):
                return False

            def applicationShouldTerminate_(self, sender):
                return platform.terminate(app, sender)

        backend.BrowserView.AppDelegate = MemoryHubApplicationDelegate
        app.reopen_ready = True

    def confirm_exit(self):
        from AppKit import NSAlert, NSAlertSecondButtonReturn, NSThread
        if not NSThread.isMainThread():
            done = threading.Event()
            result = []

            def ask():
                try:
                    result.append(self.confirm_exit())
                finally:
                    done.set()

            self.dispatch(ask)
            done.wait()
            return bool(result and result[0])
        alert = NSAlert.alloc().init()
        alert.setMessageText_('仍有 Agent 任务正在运行')
        alert.setInformativeText_('退出将中断执行或审查，已保存的记录会保留。')
        alert.addButtonWithTitle_('取消').setKeyEquivalent_('\r')
        alert.addButtonWithTitle_('停止任务并退出')
        return alert.runModal() == NSAlertSecondButtonReturn

    def terminate(self, app, sender):
        """Defer Cocoa termination until the owned service has actually stopped.

        Returning NSTerminateCancel for every Command-Q also cancels logout/shutdown.
        NSTerminateLater lets us stop safely and then acknowledge the OS request.
        """
        if app.exiting:
            return 2
        app.exiting = True

        def stop():
            try:
                if not app.stop_for_exit():
                    self.dispatch(sender.replyToApplicationShouldTerminate_, False)
                    return
                if app.activation:
                    app.activation.close()
            except Exception:
                LOG.error('Service could not stop before native termination')
                app.exiting = False
                self.dispatch(app.show)
                self.dispatch(app.show_error, '服务尚未停止，请稍后重试退出；详情见 logs/desktop.log。')
                self.dispatch(sender.replyToApplicationShouldTerminate_, False)
            else:
                self.dispatch(sender.replyToApplicationShouldTerminate_, True)

        threading.Thread(target=stop, name='memory-hub-native-exit', daemon=True).start()
        return 2  # NSTerminateLater

    def open_directory(self, directory):
        subprocess.Popen(['/usr/bin/open', str(directory)])

    def show_window(self, window):
        def show():
            # One main-loop action: unconditional asynchronous deminiaturize can
            # re-show a window after the user has already closed it again.
            if window.native.isMiniaturized():
                window.native.deminiaturize_(None)
            self.native_app.unhide_(None)
            window.native.makeKeyAndOrderFront_(None)
            self.native_app.activateIgnoringOtherApps_(True)
        self.dispatch(show)
