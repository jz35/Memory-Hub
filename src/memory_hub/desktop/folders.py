"""A narrow desktop bridge for user-selected directories, with no file contents API."""
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit


class _CspDomWindow:
    """Use native script execution for pywebview DOM's trusted static scripts."""

    def __init__(self, window):
        self._window = window

    def __getattr__(self, name):
        return getattr(self._window, name)

    def evaluate_js(self, script):
        # evaluate_js wraps scripts in eval(), which our CSP deliberately blocks.
        return self._window.run_js(script)


class FolderBridge:
    def __init__(self, app):
        self._app = app

    def _trusted_page(self):
        url = urlsplit(self._app.window.get_current_url() or '')
        if (url.scheme != 'http' or url.netloc != f'127.0.0.1:{self._app.service.config.port}'
                or url.path not in ('/ui', '/ui/')):
            raise ValueError('请在 Memory Hub 客户端中选择文件夹')

    def _directories(self, paths):
        if not isinstance(paths, (list, tuple)) or len(paths) > 100:
            raise ValueError('一次最多选择 100 个文件夹')
        result = []
        for value in paths:
            if not isinstance(value, str) or not Path(value).is_absolute() or not Path(value).is_dir():
                raise ValueError('请选择文件夹；文件或无法访问的目录不能导入')
            path = str(Path(value).resolve())
            if path not in result:
                result.append(path)
        return result

    def choose_directories(self, multiple=False):
        self._trusted_page()
        if type(multiple) is not bool:
            raise ValueError('无效的文件夹选择方式')
        selected = self._app.window.create_file_dialog(
            self._app.webview.FileDialog.FOLDER, allow_multiple=multiple)
        self._trusted_page()
        return self._directories(selected or [])

    def _on_state(self, event, key, value):
        # The pywebview state channel works with the same CSP as the browser.
        # Requests contain only a correlation ID and the folder dialog mode.
        if event != 'change' or key != 'memoryHubFolderRequest' or not isinstance(value, dict):
            return
        request_id = value.get('id')
        if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f-]{36}', request_id):
            return
        self._trusted_page()
        try:
            result = {'paths': self.choose_directories(value.get('multiple'))}
        except (OSError, RuntimeError, ValueError) as exc:
            result = {'error': str(exc)}
        self._trusted_page()
        self._app.window.run_js(
            'window.dispatchEvent(new CustomEvent("memoryhub:folder-result", {detail: '
            + json.dumps({'id': request_id, **result}) + '}))'
        )

    def _drop(self, event):
        self._trusted_page()
        x, y = event.get('clientX'), event.get('clientY')
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (x, y)):
            return
        detail = {'x': x, 'y': y}
        try:
            files = event.get('dataTransfer', {}).get('files', [])
            detail['paths'] = self._directories([f.get('pywebviewFullPath') for f in files])
            if not detail['paths']:
                return
        except (ValueError, TypeError, OSError):
            detail['error'] = '无法读取文件夹路径，请拖入文件夹，或点击“选择文件夹”重试'
        # JSON encoding preserves quotes, Unicode and Windows separators as data.
        self._app.window.run_js('window.dispatchEvent(new CustomEvent("memoryhub:folders", {detail: '
                                + json.dumps(detail) + '}))')

    def _on_loaded(self):
        from webview.dom import DOMEventHandler
        from webview.dom.element import Element
        self._trusted_page()
        document = Element(_CspDomWindow(self._app.window), 'document')
        # WebKit does not enumerate every document event in pywebview's events
        # container. Register these explicitly through the DOM API instead.
        document.on('dragover', DOMEventHandler(lambda _: None, prevent_default=True))
        document.on('drop', DOMEventHandler(self._drop, prevent_default=True))
