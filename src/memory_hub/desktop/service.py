"""Headless, testable lifecycle for the desktop's loopback service."""

import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import (
    HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPHandler, HTTPRedirectHandler,
    OpenerDirector, ProxyHandler, Request, UnknownHandler,
)

import uvicorn

from ..api.app import create_app
from ..config import HubConfig

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)


def legacy_data_dir():
    return Path('D:/codex/memory-hub-data') if os.name == 'nt' else Path.home() / '.memory-hub'


def resolve_data_dir(explicit=None):
    selected = explicit or os.environ.get('MEMORY_HUB_DATA_DIR')
    if selected:
        return Path(selected).expanduser().resolve()
    if sys.platform == 'darwin':
        home = Path.home()
        standard = home / 'Library/Application Support/MemoryHub/data'
        if (standard / 'config.json').is_file():
            return standard.resolve()
        candidates = [home / '.memory-hub', home / '.local/share/MemoryHub/data']
        existing = {path.resolve() for path in candidates if (path / 'config.json').is_file()}
        if len(existing) > 1:
            raise RuntimeError('发现多个旧数据目录，请使用 --data-dir 明确选择；不会自动合并或创建新库。')
        return next(iter(existing)) if existing else standard.resolve()
    legacy = legacy_data_dir()
    if (legacy / 'config.json').is_file():
        return legacy.resolve()
    local = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share'))
    return (local / 'MemoryHub/data').resolve()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('本机服务意外重定向，已拒绝发送凭据。请检查配置的端口。')


def loopback_opener(*handlers):
    """HTTP-only transport for fixed loopback URLs; no proxy, redirects or TLS setup."""
    opener = OpenerDirector()
    for handler in (ProxyHandler({}), UnknownHandler(), HTTPHandler(), HTTPDefaultErrorHandler(),
                    NoRedirect(), HTTPErrorProcessor(), *handlers):
        opener.add_handler(handler)
    return opener


class DesktopService:
    """Authenticate an existing service or own one uvicorn thread, never both."""

    def __init__(self, config: HubConfig, startup_timeout=25, request_timeout=1):
        self.config = config
        self.startup_timeout = startup_timeout
        self.request_timeout = request_timeout
        self._server = None
        self._thread = None
        self._socket = None
        self._failure = None
        self._state = None
        self.progress = None

    @property
    def owned(self):
        return self._thread is not None and self._thread.is_alive()

    def admin_request(self, action):
        read = action in ('status', 'ready')
        req = Request(
            f'http://127.0.0.1:{self.config.port}/admin/' + (action if read else 'action'),
            data=None if read else json.dumps({'action': action}).encode(),
            headers={'Authorization': 'Bearer ' + self.config.admin_token, 'Content-Type': 'application/json'},
        )
        # Never forward local credentials through a proxy or a redirect.
        with loopback_opener().open(req, timeout=self.request_timeout) as response:
            body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise RuntimeError('本机服务响应过大。请检查配置的端口。')
        try:
            result = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError('端口返回了无法识别的响应。请检查是否由其他程序占用。') from exc
        if not isinstance(result, dict):
            raise RuntimeError('端口返回了无法识别的响应。')
        return result

    def _existing(self):
        try:
            try:
                status = self.admin_request('ready')
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                status = self.admin_request('status')
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise RuntimeError('该端口服务的认证凭据与所选数据目录不符。请检查数据目录和端口。') from exc
            raise RuntimeError(f'本机服务响应错误（HTTP {exc.code}），请检查端口和服务日志。') from exc
        except URLError as exc:
            # Windows can time out before reporting that an unused port refused
            # the connection. start() still requires an exclusive bind before
            # creating any service, so a busy/unresponsive port cannot be reused.
            if isinstance(exc.reason, (ConnectionRefusedError, TimeoutError)):
                return False
            raise RuntimeError('本机服务未响应。请检查配置的端口是否被其他程序占用。') from exc
        except TimeoutError:
            return False
        except ConnectionError as exc:
            raise RuntimeError('本机服务未响应。请检查配置的端口是否被其他程序占用。') from exc
        selected = status.get('config', {})
        if (not isinstance(selected, dict) or selected.get('port') != self.config.port
                or Path(selected.get('data_dir', '')).resolve() != self.config.data_dir):
            raise RuntimeError('该端口服务与所选数据目录不符。')
        return True

    def login_url(self):
        result = self.admin_request('ui_ticket')
        url = result.get('url', '')
        parsed = urlsplit(url)
        ticket = parse_qs(parsed.fragment).get('ticket', [])
        if (parsed.scheme != 'http' or parsed.netloc != f'127.0.0.1:{self.config.port}'
                or parsed.path != '/ui/' or parsed.query or not ticket or len(ticket) != 1
                or not ticket[0] or ticket[0] != result.get('ticket')):
            raise RuntimeError('服务返回了无效的本机登录地址。')
        return url

    def start(self):
        if self._existing():
            return self.login_url()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Bind before starting uvicorn: busy ports must not start another collector.
            # Windows requires EXCLUSIVEADDRUSE to refuse another process's REUSEADDR.
            if os.name == 'nt':
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                # Reopen after our closed keep-alive sockets enter TIME_WAIT.
                # No REUSEPORT: another live listener must still be rejected.
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', self.config.port))
        except OSError as exc:
            listener.close()
            raise RuntimeError('配置的端口已被占用，未启动其他实例。请检查已有服务。') from exc
        self._socket = listener
        try:
            app = create_app(self.config)
            self._state = app.app.state
            self._server = uvicorn.Server(uvicorn.Config(
                app, host='127.0.0.1', port=self.config.port,
                log_level='warning', access_log=False, log_config=None,
                loop='asyncio', http='h11', ws='none', timeout_graceful_shutdown=5,
            ))
            self._thread = threading.Thread(target=self._run, name='memory-hub-service', daemon=True)
            self._thread.start()
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                if self._failure or not self._thread.is_alive():
                    raise RuntimeError('本机服务启动失败。请检查数据目录是否正在被另一实例使用及本地日志。')
                if self._server.started and self._existing():
                    return self.login_url()
                time.sleep(.05)
            raise RuntimeError('本机服务启动超时。请检查本地日志后重试。')
        except BaseException:
            self.stop()
            raise

    def _run(self):
        try:
            self._server.run(sockets=[self._socket])
        except BaseException as exc:
            self._failure = exc
            LOG.error('Local service worker failed: %s', type(exc).__name__)

    def approve_exit(self, confirm):
        runtime = getattr(self._state, 'runtime', None)
        if not self.owned or not runtime or not runtime.pause_agents():
            return True
        try:
            if confirm():
                return True
        except Exception:
            runtime.resume_agents()
            raise
        runtime.resume_agents()
        return False

    def _diagnose(self):
        frames = sys._current_frames()
        for thread in threading.enumerate():
            frame = frames.get(thread.ident)
            stack = []
            while frame:
                module = frame.f_globals.get('__name__', '')
                if module.startswith(('memory_hub.', 'uvicorn.')):
                    stack.append(f'{module}.{frame.f_code.co_name}:{frame.f_lineno}')
                frame = frame.f_back
            if stack:
                LOG.warning('Shutdown still pending thread=%s stack=%s', thread.name, ' <- '.join(stack))

    def stop(self):
        started = time.monotonic()
        runtime = getattr(self._state, 'runtime', None)
        if runtime and self.owned:
            LOG.info('Stopping local service and background workers')
            self._state.phase = '结束本机请求'
            self._state.loop.call_soon_threadsafe(runtime.request_stop)
        if self._server:
            self._server.should_exit = True
        if self._thread and self._thread.is_alive():
            deadline = 15
            while self._thread.is_alive():
                self._thread.join(timeout=1)
                if not self._thread.is_alive():
                    break
                elapsed = int(time.monotonic() - started)
                if elapsed >= deadline:
                    LOG.warning('Shutdown pending after %ds: %s', elapsed, getattr(self._state, 'phase', 'startup'))
                    self._diagnose()
                    deadline += 30
                if self.progress:
                    self.progress(elapsed, getattr(self._state, 'phase', '关闭本机服务'))
            LOG.info('Local service stopped in %.3fs', time.monotonic() - started)
        self._state = None
        self._thread = None
        if self._socket:
            self._socket.close()
            self._socket = None
        self._server = None
