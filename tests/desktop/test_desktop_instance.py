"""A second Mac process restores the first window without starting a service."""

import json
import os
import socket
import threading

from memory_hub.desktop.instance import DesktopActivation, activate_existing


def test_authenticated_second_launch_activates_existing_window_and_cleans_up(tmp_path):
    shown = threading.Event()
    with DesktopActivation(tmp_path, shown.set):
        assert activate_existing(tmp_path)
        assert shown.wait(1)
        metadata = tmp_path / 'desktop-instance.json'
        if os.name != 'nt':
            assert metadata.stat().st_mode & 0o777 == 0o600
    assert not metadata.exists()
    assert not activate_existing(tmp_path, timeout=.1)


def test_invalid_token_cannot_trigger_window_activation(tmp_path):
    shown = threading.Event()
    with DesktopActivation(tmp_path, shown.set):
        record = json.loads((tmp_path / 'desktop-instance.json').read_text())
        with socket.create_connection(('127.0.0.1', record['port']), timeout=1) as connection:
            connection.sendall(b'{"token":"wrong"}\n')
            assert connection.recv(32) != b'ok\n'
        assert not shown.is_set()
        assert activate_existing(tmp_path)
        assert shown.wait(1)


def test_stale_malformed_or_remote_metadata_never_launches_anything(tmp_path):
    metadata = tmp_path / 'desktop-instance.json'
    for value in ('bad json', '[]', '{"port":true}', '{"port":-1}',
                  '{"port":"https://example.com","token":"bad"}'):
        metadata.write_text(value)
        assert not activate_existing(tmp_path, timeout=.01)
