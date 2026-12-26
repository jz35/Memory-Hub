"""Isolated smoke checks, also runnable inside the frozen Windows executable."""

import asyncio
from http.cookiejar import CookieJar
import json
import logging
from pathlib import Path
import socket
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request

from ..config import HubConfig, InstanceLock
from .service import DesktopService, loopback_opener
from ..storage.store import HubStore


async def check_mcp(config, project_id):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    async with (
        httpx.AsyncClient(headers={'Authorization': 'Bearer ' + config.read_token}, trust_env=False) as http,
        streamable_http_client(f'http://127.0.0.1:{config.port}/mcp', http_client=http) as (reader, writer, _),
    ):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = await session.list_tools()
            expected = {'resolve_project', 'list_projects', 'list_topics',
                        'search_context', 'read_conversation', 'get_topic_context',
                        'create_handoff', 'list_handoffs', 'get_handoff', 'get_structured_handoff',
                        'batch_read_handoff_evidence', 'update_handoff_status',
                        'start_task', 'revise_task', 'list_tasks', 'get_task', 'wait_task',
                        'read_task_events', 'read_task_evidence', 'submit_review', 'cancel_task',
                        'list_available_agents', 'delegate_subtask', 'list_subtasks', 'get_task_result',
                        'confirm_task_complete', 'list_memory_tasks', 'get_task_context',
                        'save_checkpoint'}
            if {tool.name for tool in tools.tools} != expected:
                raise RuntimeError('MCP tool list is incomplete')
            result = await session.call_tool('search_context', {'project_id': project_id, 'query': '验证码'})
            if result.isError or '桌面自检验证码' not in result.content[0].text:
                raise RuntimeError('MCP search did not return the synthetic record')


def self_test(report=None):
    checks = []
    result = {'passed': False, 'gui_tested': False, 'autostart': False, 'checks': checks}
    try:
        with tempfile.TemporaryDirectory(prefix='memory-hub-desktop-check-') as temporary:
            config = HubConfig.initialize(Path(temporary) / 'data')
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                config.port = sock.getsockname()[1]
            config.save()
            store = HubStore(config.db_path)
            try:
                project = store.create_project('桌面自检', [])
                store.add_message(project, 'self-test', 'codex', '1', 'user', '桌面自检验证码',
                                  source='synthetic', position=0)
            finally:
                store.close()
            service = DesktopService(config)
            attached = DesktopService(config)
            try:
                launch = service.start()
                if service.admin_request('status')['messages'] != 1:
                    raise RuntimeError('Wrong service data')
                checks.append('authenticated_service')
                origin = f'http://127.0.0.1:{config.port}'
                browser = loopback_opener(HTTPCookieProcessor(CookieJar()))
                body = json.dumps({'ticket': launch.split('#ticket=')[1]}).encode()
                req = Request(origin + '/api/ui/session', data=body,
                              headers={'Origin': origin, 'Content-Type': 'application/json'})
                with browser.open(req, timeout=5) as response:
                    if not json.load(response).get('csrf'):
                        raise RuntimeError('Missing browser CSRF token')
                try:
                    browser.open(req, timeout=5).close()
                except HTTPError as exc:
                    if exc.code != 401:
                        raise
                else:
                    raise RuntimeError('Login ticket was reusable')
                checks.append('one_use_login')
                with browser.open(origin + '/ui/', timeout=5) as response:
                    html = response.read().decode('utf-8')
                import re
                assets = re.findall(r'(?:src|href)="(/ui/assets/[^"\s]+)"', html)
                if not assets:
                    raise RuntimeError('Missing production UI assets')
                for path in assets:
                    with browser.open(origin + path, timeout=5) as response:
                        if not response.read():
                            raise RuntimeError('Empty production asset')
                checks.append('ui_assets')
                with browser.open(origin + f'/api/ui/search?project_id={project}&query=%E9%AA%8C%E8%AF%81%E7%A0%81',
                                  timeout=5) as response:
                    if '桌面自检验证码' not in response.read().decode('utf-8'):
                        raise RuntimeError('Chinese SQLite search failed')
                checks.append('sqlite_search')
                asyncio.run(check_mcp(config, project))
                checks.append('mcp_transport')
                attached.start()
                if attached.owned:
                    raise RuntimeError('Created duplicate service')
                attached.stop()
                service.admin_request('status')
                checks.append('external_service_ownership')
            finally:
                attached.stop()
                service.stop()
            with InstanceLock(config.data_dir):
                store = HubStore(config.db_path)
                try:
                    if store.status()['messages'] != 1:
                        raise RuntimeError('Data missing after graceful shutdown')
                finally:
                    store.close()
            checks.append('graceful_shutdown')
        result['passed'] = True
    except Exception as exc:
        # Report only exception types; tokens and launch URLs must not enter artifacts.
        logging.getLogger(__name__).error('Desktop self-test failed: %s', type(exc).__name__)
        result['error'] = type(exc).__name__
    if report:
        Path(report).parent.mkdir(parents=True, exist_ok=True)
        Path(report).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0 if result['passed'] else 1
