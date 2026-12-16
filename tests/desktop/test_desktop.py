"""Exercise the desktop controller without a display or personal log directories."""

from contextlib import contextmanager
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

import memory_hub.desktop.app as desktop
from memory_hub.config import HubConfig
from memory_hub.desktop.service import DesktopService


@pytest.fixture(autouse=True)
def windows_controller_by_default(monkeypatch):
    # These original controller regressions exercise Windows tray behavior on every OS.
    from memory_hub.desktop.platforms import WindowsPlatform
    monkeypatch.setattr(desktop, 'get_platform', lambda: WindowsPlatform())


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self


class Window:
    def __init__(self):
        self.events = SimpleNamespace(closing=Event(), shown=Event(), loaded=Event())
        self.state = Event()
        self.visible = True
        self.destroyed = False
        self.loaded = []
        self.dialogs = []

    def hide(self):
        self.visible = False

    def show(self):
        self.visible = True

    def restore(self):
        self.visible = True

    def destroy(self):
        if all(h() is not False for h in self.events.closing.handlers):
            self.destroyed = True

    def load_url(self, url):
        self.loaded.append(url)

    def create_confirmation_dialog(self, title, message):
        self.dialogs.append((title, message))
        return False


class Webview:
    def __init__(self, exercise):
        self.settings = {}
        self.exercise = exercise
        self.window = Window()

    def create_window(self, title, **kwargs):
        self.options = kwargs
        return self.window

    def start(self, **kwargs):
        self.start_options = kwargs
        for h in self.window.events.shown.handlers:
            h()
        self.exercise(self.window)


class Tray:
    def __init__(self, app):
        self.app = app
        self.stopped = False

    def start(self):
        return True

    def stop(self):
        self.stopped = True


def service_at(tmp_path):
    import socket
    config = HubConfig.initialize(tmp_path / 'data')
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        config.port = s.getsockname()[1]
    config.save()
    return DesktopService(config)


def test_relogin_uses_an_injected_platform_when_no_native_desktop_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, 'get_platform', lambda: (_ for _ in ()).throw(RuntimeError('linux')))
    service = service_at(tmp_path)
    service.login_url = lambda: f'http://127.0.0.1:{service.config.port}/ui/#ticket=abc'
    loaded = []

    class Window:
        def load_url(self, url):
            loaded.append(url)

        def show(self):
            pass

        def restore(self):
            pass

    class Platform:
        def show_window(self, window):
            window.show()
            window.restore()

    app = desktop.DesktopApp(service, None, platform=Platform())
    app.window = Window()
    app.relogin()
    assert loaded and 'desktop_login=' in loaded[0]


def test_close_hides_to_tray_then_explicit_exit_stops_owned_service(tmp_path):
    service = service_at(tmp_path)
    def exercise(window):
        window.destroy()
        assert not window.destroyed
        assert not window.visible
        assert service.owned  # Collection remains running when window hides.
        app.show()
        assert window.visible
        app.relogin()
        assert window.loaded[0] != web.options['url']
        app.quit()
        assert window.destroyed
    web = Webview(exercise)
    app = desktop.DesktopApp(service, web, tray_factory=Tray)
    app.run()
    assert not service.owned
    assert app.tray.stopped
    assert web.settings['ALLOW_DOWNLOADS'] is True
    assert web.settings['ALLOW_FILE_URLS'] is False
    assert web.start_options['gui'] == 'edgechromium'
    assert web.start_options['private_mode'] is True
    assert 'js_api' not in web.options
    assert web.window.state.handlers == [app._folders._on_state]


@pytest.mark.parametrize('failure', ['unavailable', 'exception'])
def test_no_tray_closing_window_exits_instead_of_stranding_service(tmp_path, failure):
    service = service_at(tmp_path)
    class FailedTray(Tray):
        def start(self):
            if failure == 'exception':
                raise RuntimeError('no notification area')
            return False
    def exercise(window):
        assert not app.tray_ready
        window.destroy()
        assert window.destroyed
    app = desktop.DesktopApp(service, Webview(exercise), tray_factory=FailedTray)
    app.run()
    assert not service.owned


def test_gui_failure_releases_own_service_and_tray(tmp_path):
    service = service_at(tmp_path)
    def fail(window):
        raise RuntimeError('WebView2 failed')
    app = desktop.DesktopApp(service, Webview(fail), tray_factory=Tray)
    with pytest.raises(RuntimeError, match='WebView2'):
        app.run()
    assert not service.owned
    assert app.tray.stopped


def test_exiting_desktop_keeps_external_service_alive(tmp_path):
    external = service_at(tmp_path)
    try:
        external.start()
        attached = DesktopService(external.config)
        app = desktop.DesktopApp(attached, Webview(lambda w: app.quit()), tray_factory=Tray)
        app.run()
        assert external.admin_request('status')['messages'] == 0
        assert not attached.owned
    finally:
        external.stop()


def test_cli_help_and_headless_self_test_use_no_personal_data(tmp_path):
    result = subprocess.run([sys.executable, '-m', 'memory_hub.desktop', '--help'],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert '--self-test' in result.stdout
    report = tmp_path / '自检结果.json'
    result = subprocess.run([sys.executable, '-m', 'memory_hub.desktop', '--self-test',
                             '--report', str(report)], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    payload = json.loads(report.read_text(encoding='utf-8'))
    assert payload['passed'] is True
    assert payload['gui_tested'] is False
    assert payload['autostart'] is False
    assert payload['checks'] == ['authenticated_service', 'one_use_login', 'ui_assets',
                                 'sqlite_search', 'mcp_transport', 'external_service_ownership',
                                 'graceful_shutdown']


def test_unsupported_platform_launch_does_not_create_data(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'freebsd')
    notices = []
    monkeypatch.setattr(desktop, 'show_error', lambda message: notices.append(message))
    assert desktop.main(['--data-dir', str(tmp_path / 'absent')]) == 1
    assert not (tmp_path / 'absent').exists()
    assert '当前系统不支持' in notices[0]


def test_mac_close_hides_without_tray_and_explicit_exit_stops_service(tmp_path):
    from memory_hub.desktop.platforms.macos import MacPlatform
    service = service_at(tmp_path)
    platform = MacPlatform()
    activity = []

    @contextmanager
    def collection_activity():
        activity.append('started')
        try:
            yield
        finally:
            activity.append('ended')

    # Native preparation is covered by the real Cocoa acceptance script.
    platform.prepare = lambda app, webview: setattr(app, 'reopen_ready', True)
    platform.show_window = lambda window: window.show()
    platform.collection_activity = collection_activity
    def exercise(window):
        window.destroy()
        assert not window.destroyed and not window.visible
        assert service.owned
        assert activity == ['started']
        app.show()
        assert window.visible
        app.quit()
        assert window.destroyed
    web = Webview(exercise)
    app = desktop.DesktopApp(service, web, platform=platform)
    app.run()
    assert web.start_options['gui'] == 'cocoa'
    assert app.tray is None
    assert not service.owned
    assert activity == ['started', 'ended']


def test_native_mac_quit_stops_owned_service_before_allowing_system_termination(tmp_path):
    from memory_hub.desktop.platforms.macos import MacPlatform
    from memory_hub.desktop.instance import DesktopActivation
    import threading
    service = service_at(tmp_path)
    service.start()
    platform = MacPlatform()
    platform.dispatch = lambda callback, *args: callback(*args)
    app = desktop.DesktopApp(service, Webview(lambda w: None), platform=platform)
    completed = threading.Event()
    replies = []
    def reply(allowed):
        replies.append((allowed, service.owned, (service.config.data_dir / 'desktop-instance.json').exists()))
        completed.set()
    sender = SimpleNamespace(replyToApplicationShouldTerminate_=reply)
    with DesktopActivation(service.config.data_dir, lambda: None) as activation:
        app.activation = activation
        assert platform.terminate(app, sender) == 2  # NSTerminateLater
        assert completed.wait(5)
        assert replies == [(True, False, False)]
    assert app.exiting


def test_mac_menu_leaves_quit_to_cocoa_instead_of_destroying_window_before_shutdown():
    from memory_hub.desktop.platforms.macos import MacPlatform
    app = SimpleNamespace(platform=MacPlatform(), show=lambda: None, relogin=lambda: None,
                          open_data_dir=lambda: None, quit=lambda: None)
    menu = desktop.build_menu(app, lambda title, items: items,
                              lambda title, action: SimpleNamespace(title=title, action=action))
    assert all(item.action is not app.quit for item in menu[0])
    assert [item.title for item in menu[0]] == ['打开 Memory Hub', '重新登录', '打开数据目录']


def test_windows_menu_preserves_explicit_quit_action():
    from memory_hub.desktop.platforms import WindowsPlatform
    calls = []
    app = SimpleNamespace(platform=WindowsPlatform(), show=lambda: None, relogin=lambda: None,
                          open_data_dir=lambda: None, quit=lambda: calls.append('quit'))
    menu = desktop.build_menu(app, lambda title, items: items,
                              lambda title, action: SimpleNamespace(title=title, action=action))
    next(item for item in menu[0] if item.title == '退出 Memory Hub').action()
    assert calls == ['quit']


def test_failed_native_quit_restores_window_and_allows_retry(tmp_path, monkeypatch):
    from memory_hub.desktop.platforms.macos import MacPlatform
    import threading
    service = service_at(tmp_path)
    service.start()
    original_stop = service.stop
    platform = MacPlatform()
    platform.dispatch = lambda callback, *args: callback(*args)
    platform.show_window = lambda window: window.show()
    app = desktop.DesktopApp(service, Webview(lambda w: None), platform=platform)
    app.window = Window()
    app.window.hide()
    notices = []
    app.show_error = notices.append
    done = threading.Event()
    replies = []
    def reply(allowed):
        replies.append(allowed)
        done.set()
    def cannot_stop():
        raise RuntimeError('worker still stopping')
    monkeypatch.setattr(service, 'stop', cannot_stop)
    sender = SimpleNamespace(replyToApplicationShouldTerminate_=reply)
    try:
        assert platform.terminate(app, sender) == 2
        assert done.wait(3)
        assert replies == [False]
        assert not app.exiting and app.window.visible and not app.window.destroyed
        assert service.owned and notices
        done.clear()
        monkeypatch.setattr(service, 'stop', original_stop)
        assert platform.terminate(app, sender) == 2
        assert done.wait(3)
        assert replies == [False, True] and not service.owned
    finally:
        original_stop()


def test_webview2_preflight_rejects_legacy_renderer():
    old = SimpleNamespace(initialize=lambda backend: SimpleNamespace(renderer='mshtml'))
    with pytest.raises(RuntimeError, match='WebView2'):
        desktop.require_webview2(old)
    modern = SimpleNamespace(initialize=lambda backend: SimpleNamespace(renderer='edgechromium'))
    desktop.require_webview2(modern)


def test_tray_disappearing_restores_hidden_window(tmp_path):
    service = service_at(tmp_path)
    def exercise(window):
        window.destroy()
        assert not window.visible
        app.tray_failed()
        assert window.visible and not app.tray_ready
        window.destroy()
        assert window.destroyed
    app = desktop.DesktopApp(service, Webview(exercise), tray_factory=Tray)
    app.run()
    assert not service.owned
