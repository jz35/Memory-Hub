"""Desktop lifecycle must preserve credentials, data, port and service ownership."""

import json
import socket
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from memory_hub.config import HubConfig, InstanceLock
import memory_hub.desktop.service as desktop_service


def config_at(tmp_path):
    config = HubConfig.initialize(tmp_path / 'data')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        config.port = listener.getsockname()[1]
    config.save()
    return config


def request(config, path, body=None, headers=None):
    req = Request(f'http://127.0.0.1:{config.port}' + path,
                  data=None if body is None else json.dumps(body).encode(),
                  headers={'Content-Type': 'application/json', **(headers or {})})
    with build_opener(ProxyHandler({})).open(req, timeout=5) as response:
        return response.status, response.read(), response.headers


def test_data_directory_precedence_and_stable_default(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'Local'))
    monkeypatch.delenv('MEMORY_HUB_DATA_DIR', raising=False)
    monkeypatch.setattr(desktop_service, 'legacy_data_dir', lambda: tmp_path / 'legacy')
    assert desktop_service.resolve_data_dir() == (tmp_path / 'Local/MemoryHub/data').resolve()
    legacy = tmp_path / 'legacy'
    legacy.mkdir()
    (legacy / 'config.json').write_text('{}')
    assert desktop_service.resolve_data_dir() == legacy.resolve()
    monkeypatch.setenv('MEMORY_HUB_DATA_DIR', str(tmp_path / '环境变量数据'))
    assert desktop_service.resolve_data_dir() == (tmp_path / '环境变量数据').resolve()
    assert desktop_service.resolve_data_dir(tmp_path / 'explicit') == (tmp_path / 'explicit').resolve()


def test_mac_default_is_independent_of_finder_working_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(desktop_service.Path, 'home', lambda: tmp_path)
    monkeypatch.delenv('MEMORY_HUB_DATA_DIR', raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'ignored-windows'))
    monkeypatch.chdir(tmp_path)
    expected = tmp_path / 'Library/Application Support/MemoryHub/data'
    assert desktop_service.resolve_data_dir() == expected
    other = tmp_path / '其他 工作目录'
    other.mkdir()
    monkeypatch.chdir(other)
    assert desktop_service.resolve_data_dir() == expected
    assert not expected.exists()


def test_mac_reuses_previous_default_and_rejects_ambiguous_legacy_libraries(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(desktop_service.Path, 'home', lambda: tmp_path)
    monkeypatch.delenv('MEMORY_HUB_DATA_DIR', raising=False)
    previous = tmp_path / '.local/share/MemoryHub/data'
    previous.mkdir(parents=True)
    (previous / 'config.json').write_text('{}')
    assert desktop_service.resolve_data_dir() == previous
    legacy = tmp_path / '.memory-hub'
    legacy.mkdir()
    (legacy / 'config.json').write_text('{}')
    with pytest.raises(RuntimeError, match='多个|多份'):
        desktop_service.resolve_data_dir()
    assert desktop_service.resolve_data_dir(legacy) == legacy


def test_mac_existing_standard_location_wins_over_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(desktop_service.Path, 'home', lambda: tmp_path)
    monkeypatch.delenv('MEMORY_HUB_DATA_DIR', raising=False)
    current = tmp_path / 'Library/Application Support/MemoryHub/data'
    legacy = tmp_path / '.memory-hub'
    for path in (current, legacy):
        path.mkdir(parents=True)
        (path / 'config.json').write_text('{}')
    assert desktop_service.resolve_data_dir() == current


def test_desktop_lock_is_separate_from_service_lock(tmp_path):
    with InstanceLock(tmp_path):
        with InstanceLock(tmp_path, filename='desktop.lock'):
            with pytest.raises(RuntimeError, match='already running'):
                with InstanceLock(tmp_path, filename='desktop.lock'):
                    pytest.fail('duplicate desktop acquired lock')


def test_owned_service_authenticates_ui_and_preserves_data_on_exit(tmp_path):
    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config)
    try:
        launch = service.start()
        assert service.owned
        assert launch.startswith(f'http://127.0.0.1:{config.port}/ui/#ticket=')
        origin = f'http://127.0.0.1:{config.port}'
        ticket = launch.split('#ticket=')[1]
        code, body, headers = request(config, '/api/ui/session', {'ticket': ticket}, {'Origin': origin})
        assert code == 200
        csrf = json.loads(body)['csrf']
        cookie = headers['Set-Cookie'].split(';')[0]
        assert 'HttpOnly' in headers['Set-Cookie']
        code, body, _ = request(config, '/api/ui/action',
                                {'action': 'project_add', 'name': '桌面项目', 'paths': [str(tmp_path)]},
                                {'Origin': origin, 'Cookie': cookie, 'X-CSRF-Token': csrf})
        assert code == 200
        with pytest.raises(HTTPError) as reused:
            request(config, '/api/ui/session', {'ticket': ticket}, {'Origin': origin})
        assert reused.value.code == 401
        with pytest.raises(HTTPError) as csrf_error:
            request(config, '/api/ui/action', {'action': 'project_add', 'name': 'bad', 'paths': []},
                    {'Origin': origin, 'Cookie': cookie})
        assert csrf_error.value.code == 403
        # Both CLI and desktop still speak to the same database and MCP endpoint.
        assert len(service.admin_request('status')['projects']) == 1
        code, body, _ = request(config, '/ui/')
        assert code == 200 and b'<html' in body
        assert service.login_url() != launch
    finally:
        service.stop()
    assert not service.owned
    from memory_hub.storage.store import HubStore
    store = HubStore(config.db_path)
    assert store.list_projects()[0]['name'] == '桌面项目'
    store.close()
    # Shutdown released the existing service lock cleanly.
    with InstanceLock(config.data_dir):
        pass


def test_reusing_external_service_does_not_stop_it(tmp_path):
    config = config_at(tmp_path)
    owner = desktop_service.DesktopService(config)
    attached = desktop_service.DesktopService(config)
    try:
        owner.start()
        assert attached.start().startswith('http://127.0.0.1:')
        assert not attached.owned
        attached.stop()
        assert owner.admin_request('status')['config']['port'] == config.port
    finally:
        attached.stop()
        owner.stop()


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX TIME_WAIT port reuse')
def test_owned_service_immediately_reopens_after_closing_live_http_connection(tmp_path):
    import httpx

    config = config_at(tmp_path)
    # Never discover real source folders in this service lifecycle regression.
    config.codex_sessions = str(tmp_path/'empty-codex')
    config.cursor_projects = str(tmp_path/'empty-cursor')
    config.save()
    for _ in range(2):
        service = desktop_service.DesktopService(config)
        try:
            service.start()
            with httpx.Client(trust_env=False) as client:
                assert client.get(f'http://127.0.0.1:{config.port}/health').status_code == 200
                # The service closes the live keep-alive socket first. The next
                # launch must bind the same port while that socket is TIME_WAIT.
                service.stop()
        finally:
            service.stop()


def test_external_service_without_readiness_endpoint_uses_status(tmp_path, monkeypatch):
    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config)
    requests = []

    def request(action):
        requests.append(action)
        if action == 'ready':
            raise HTTPError(None, 404, 'not found', None, None)
        return {'config': {'data_dir': str(config.data_dir), 'port': config.port}}

    monkeypatch.setattr(service, 'admin_request', request)
    assert service._existing()
    assert requests == ['ready', 'status']


def test_short_connect_timeout_on_unused_port_still_starts_service(tmp_path):
    # Windows may take longer to refuse a TCP connection than this timeout.
    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config, request_timeout=.05)
    try:
        assert service.start().startswith(f'http://127.0.0.1:{config.port}/ui/#ticket=')
        assert service.owned
        assert service.admin_request('status')['config']['port'] == config.port
    finally:
        service.stop()


def test_wrong_credentials_never_reuse_or_stop_running_service(tmp_path):
    config = config_at(tmp_path)
    owner = desktop_service.DesktopService(config)
    try:
        owner.start()
        other_config = HubConfig(config.data_dir, config.port, admin_token='wrong')
        attached = desktop_service.DesktopService(other_config)
        with pytest.raises(RuntimeError, match='认证|凭据'):
            attached.start()
        assert not attached.owned
        attached.stop()
        assert owner.admin_request('status')['messages'] == 0
    finally:
        owner.stop()


@pytest.mark.parametrize('reuse_address', [False, True])
def test_busy_port_does_not_change_config_or_start_another_database(tmp_path, reuse_address):
    config = config_at(tmp_path)
    original = (config.data_dir / 'config.json').read_bytes()
    with socket.socket() as listener:
        if reuse_address:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', config.port))
        listener.listen()
        service = desktop_service.DesktopService(config, request_timeout=.1)
        with pytest.raises(RuntimeError, match='端口|响应'):
            service.start()
        assert not service.owned
    assert (config.data_dir / 'config.json').read_bytes() == original
    assert not config.db_path.exists()


def test_service_lock_conflict_fails_bounded_and_releases_socket(tmp_path):
    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config, startup_timeout=1)
    with InstanceLock(config.data_dir):
        with pytest.raises(RuntimeError, match='启动'):
            service.start()
    service.stop()
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', config.port))


def test_login_rejects_ticket_for_any_other_origin(tmp_path, monkeypatch):
    service = desktop_service.DesktopService(config_at(tmp_path))
    monkeypatch.setattr(service, 'admin_request', lambda *a, **k: {
        'url': 'https://example.com/ui/#ticket=private', 'ticket': 'private'})
    with pytest.raises(RuntimeError, match='登录地址'):
        service.login_url()


def test_launch_timeout_stops_owned_worker(tmp_path, monkeypatch):
    config = config_at(tmp_path)
    # Simulate a successful bind but a server that never becomes ready.
    import uvicorn
    def unready(server, sockets=None):
        import time
        while not server.should_exit:
            time.sleep(.01)
    monkeypatch.setattr(uvicorn.Server, 'run', unready)
    service = desktop_service.DesktopService(config, startup_timeout=.2, request_timeout=.05)
    with pytest.raises(RuntimeError, match='超时'):
        service.start()
    assert not service.owned
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', config.port))


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows exclusive bind semantics')
def test_windows_service_port_cannot_be_shared_by_reuseaddr_socket(tmp_path):
    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config)
    try:
        service.start()
        with socket.socket() as competitor:
            competitor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with pytest.raises(OSError):
                competitor.bind(('127.0.0.1', config.port))
    finally:
        service.stop()


def test_headless_loopback_checks_never_load_system_tls_certificates(tmp_path, monkeypatch):
    import ssl
    from memory_hub.desktop.check import self_test

    def unexpected_tls(*args, **kwargs):
        raise RuntimeError('loopback HTTP must not load system TLS certificates')

    monkeypatch.setattr(ssl.SSLContext, 'load_default_certs', unexpected_tls)
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    report = tmp_path / 'loopback-check.json'
    assert self_test(report) == 0, report.read_text(encoding='utf-8')
    result = json.loads(report.read_text(encoding='utf-8'))
    assert result['passed'] is True and 'mcp_transport' in result['checks']


def test_exit_decision_preserves_running_agent_until_confirmed(tmp_path):
    from contextlib import closing
    from memory_hub.storage.store import HubStore

    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config)
    service.start()
    try:
        runtime = service._state.runtime
        store = runtime.store
        project = store.create_project("Exit", [str(tmp_path)])
        handoff = store.create_handoff(project, "Review", "", [], [], "codex")["id"]
        run, _ = store.agent_runs.create(project, handoff, str(tmp_path), "exit")
        assert store.agent_runs.claim(run["id"])

        def cancel_exit():
            assert runtime.agent_worker.paused
            assert runtime.collaboration_worker.paused
            assert runtime.collaboration_loop.reviewer.paused
            assert not runtime.collector.stop.is_set()
            assert store.agent_runs.get(project, run["id"])["status"] == "running"
            return False

        assert not service.approve_exit(cancel_exit)
        assert not runtime.agent_worker.paused
        assert not runtime.collaboration_worker.paused
        assert not runtime.collaboration_loop.reviewer.paused
        assert service.admin_request("ready")
        assert service.approve_exit(lambda: True)
    finally:
        service.stop()
    with closing(HubStore(config.db_path)) as reopened:
        assert reopened.agent_runs.get(project, run["id"])["status"] == "interrupted"


def test_exit_wakes_long_mcp_wait_and_releases_port(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import time
    import httpx
    from memory_hub.collaboration_models import LeadRef, TaskSpec
    from tests.storage.test_collaboration import setup_project

    config = config_at(tmp_path)
    service = desktop_service.DesktopService(config)
    service.start()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            runtime = service._state.runtime
            project, _ = setup_project(runtime.store, tmp_path / "project")
            spec = TaskSpec("inspect", "report", "fake", ("src/a.py",), ("test",), LeadRef("codex"), 1)
            task = runtime.store.collaboration.create_task(project, spec, "wait")
            arguments = dict(project_id=project, task_id=task["id"], expected_version=task["state_version"], timeout_s=60)
            response = pool.submit(
                httpx.post, f"http://127.0.0.1:{config.port}/mcp",
                headers={"Authorization": "Bearer " + config.read_token, "Accept": "application/json, text/event-stream"},
                json=dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="wait_task", arguments=arguments)),
                trust_env=False, timeout=10,
            )
            deadline = time.monotonic() + 5
            while not runtime.collaboration_loop.waiters and time.monotonic() < deadline and not response.done():
                time.sleep(.01)
            assert runtime.collaboration_loop.waiters
            assert service.approve_exit(lambda: pytest.fail("proposed task should not prompt"))
            started = time.monotonic()
            service.stop()
            assert time.monotonic() - started < 3
            result = response.result().json()["result"]
            assert json.loads(result["content"][0]["text"])["timed_out"]
            service.start()
            assert service.admin_request("ready")
        finally:
            service.stop()
