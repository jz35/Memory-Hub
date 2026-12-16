"""Private loopback activation channel, independent of HTTP/MCP credentials."""

import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time


class DesktopActivation:
    def __init__(self, directory, show):
        self.path = Path(directory) / 'desktop-instance.json'
        self.show = show
        self.token = secrets.token_urlsafe(32)
        self.listener = None
        self.thread = None
        self.stopped = threading.Event()

    def __enter__(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.listener.bind(('127.0.0.1', 0))
            self.listener.listen(4)
            self.listener.settimeout(.2)
            record = {'port': self.listener.getsockname()[1], 'token': self.token}
            pending = self.path.with_suffix('.pending')
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(record, stream)
            pending.replace(self.path)
            self.thread = threading.Thread(target=self._serve, name='memory-hub-activation', daemon=True)
            self.thread.start()
            return self
        except BaseException:
            self.listener.close()
            raise

    def _serve(self):
        while not self.stopped.is_set():
            try:
                connection, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with connection:
                connection.settimeout(.5)
                try:
                    payload = bytearray()
                    while b'\n' not in payload and len(payload) < 512:
                        chunk = connection.recv(512 - len(payload))
                        if not chunk:
                            break
                        payload.extend(chunk)
                    request = json.loads(payload)
                    token = request.get('token') if isinstance(request, dict) else None
                    if not isinstance(token, str) or not secrets.compare_digest(token, self.token):
                        connection.sendall(b'no\n')
                        continue
                    self.show()
                    connection.sendall(b'ok\n')
                except (OSError, ValueError, TypeError):
                    continue

    def __exit__(self, *args):
        self.close()

    def close(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        self.listener.close()
        if self.thread:
            self.thread.join(timeout=1)
        self.path.unlink(missing_ok=True)


def activate_existing(directory, timeout=2):
    path = Path(directory) / 'desktop-instance.json'
    deadline = time.monotonic() + timeout
    while True:
        try:
            record = json.loads(path.read_bytes()[:4096])
            port, token = record['port'], record['token']
            if type(port) is not int or not 0 < port < 65536 or not isinstance(token, str):
                return False
            with socket.create_connection(('127.0.0.1', port), timeout=.5) as connection:
                connection.sendall(json.dumps({'token': token}).encode() + b'\n')
                return connection.recv(32) == b'ok\n'
        except (OSError, ValueError, KeyError, TypeError):
            if time.monotonic() >= deadline:
                return False
            time.sleep(.05)
