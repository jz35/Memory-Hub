"""Real browser + real HTTP + synthetic, project-scoped source fixtures."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import tomllib

import httpx
from playwright.sync_api import sync_playwright, expect
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from memory_hub.config import HubConfig
from memory_hub.desktop.app import DesktopApp
from memory_hub.desktop.service import DesktopService
from memory_hub.retrieval.labels import cursor_slug
from memory_hub.storage.store import HubStore

BASE = Path(os.environ.get('MH_ACCEPTANCE_ROOT', str(Path(__file__).resolve().parents[1] / 'work/browser-acceptance')))
RUN = os.environ.get('MH_BROWSER_RUN', '')
PROJECT = BASE / ('browser-project' + RUN)
ROOT = BASE / ('browser-sources' + RUN)
CURSOR_TRANSCRIPTS = ROOT / 'cursor' / cursor_slug(str(PROJECT.resolve())) / 'agent-transcripts'
REPORT = BASE / 'browser-check.json'
URL = 'http://127.0.0.1:11641'


def setup():
    PROJECT.mkdir(parents=True, exist_ok=True)
    (ROOT / 'codex').mkdir(parents=True, exist_ok=True)
    CURSOR_TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
    config = HubConfig.initialize(BASE / ('browser-data' + RUN))
    config.port = 11641
    if not os.environ.get('CLAUDE_CONFIG_DIR') or not config.claude_root.is_relative_to(BASE.resolve()):
        raise ValueError('Set CLAUDE_CONFIG_DIR inside the isolated browser acceptance root.')
    config.codex_sessions = str(ROOT / 'codex')
    config.cursor_projects = str(ROOT / 'cursor')
    config.claude_root.mkdir(parents=True, exist_ok=True)
    if '--collaboration-only' in sys.argv:
        seed_collaboration(config)
    if '--onboarding-only' in sys.argv:
        seed_onboarding(config)
    if '--agent-import-only' in sys.argv:
        with closing(HubStore(config.db_path)) as store:
            store.create_project('已有项目', [str(PROJECT)])
    if '--context-menus-only' in sys.argv or '--appearance-only' in sys.argv:
        with closing(HubStore(config.db_path)) as store:
            store.create_project('A 项目', [])
            project = store.create_project('Z 项目', [str(PROJECT)])
            for name, text, date in [('main', '主对话验收', '2026-01-01'), ('child', '子任务验收', '2026-01-02'),
                                     ('recent', '近期对话验收', '2026-01-03')]:
                store.add_message(project, name, 'codex', name, 'user', text, source='fixture',
                                  position=0, timestamp=date)
            store.note_session('codex', 'child', kind='subagent', parent_session='main')
    config.save()
    print('Isolated browser environment prepared; no private history imported.')


def seed_collaboration(config):
    """Seed an isolated journal before the test service acquires the data directory."""
    from memory_hub.api.web import BrowserSessions
    from memory_hub.collaboration_models import ExecutionPolicy, LeadRef, RunResult, RunnerEvent, TaskSpec
    from memory_hub.integrations.collaboration_policy import digest, rules_digest, verify_local_grant

    browser = BrowserSessions(config)
    cookie, session = browser.exchange(browser.ticket()['ticket'])
    headers = {'host': '127.0.0.1:11641', 'origin': URL, 'cookie': 'mh_session=' + cookie,
               'x-csrf-token': session['csrf']}
    scope = {'type': 'http', 'method': 'POST', 'path': '/api/ui/collaboration',
             'headers': [(k.encode(), v.encode()) for k, v in headers.items()]}
    assert browser.authenticate(scope, headers) is None
    with closing(HubStore(config.db_path)) as store:
        store.create_project('A 其他项目', [])
        root = PROJECT.resolve()
        (root / '.git').mkdir(exist_ok=True)
        p = store.create_project('B 协作验收', [str(root)])
        store.add_message(p, 'lead', 'codex', 'm1', 'user', '来源会话验收正文', source='fixture', position=0)
        paths = ('src/' + '长路径' * 30 + '.py',)
        policy = ExecutionPolicy(str(root), ('fixture',), 'fixture', 'offline', paths, (), rules_digest(root, paths))
        c = store.collaboration
        c.configure_project(p, policy, verify_local_grant(browser, scope, p, 'configure', 0, digest(policy)), 0)
        for index, goal in enumerate(('验证证据分页', '确认拒绝操作')):
            spec = TaskSpec(goal, '保留完整中文与代码', 'fixture', paths, (),
                            LeadRef('codex', hub_session_id='codex:lead'), 1, readonly=True)
            task = c.create_task(p, spec, 'fixture-' + str(index))
            key, version = task['id'], task['state_version']
            if index == 0:
                task = c.approve_task(p, key, verify_local_grant(browser, scope, p, 'approve', version, key), version)
                assert c.claim_task(p, key, task['state_version'], 'fixture')
                attempt = c.start_attempt(p, key, 'initial', 1, 'fixture')
                text = '<script>window.injected=true</script>' + '中文原文' * 3200 + '分页结束'
                c.append_event(p, key, RunnerEvent(attempt['id'], 'answer', 2, 'assistant', text))
                for seq in (3, 4):
                    c.append_event(p, key, RunnerEvent(attempt['id'], f'notice-{seq}', seq,
                                                     'diagnostic', 'unknown_record'))
                c.append_event(p, key, RunnerEvent(attempt['id'], 'result', 5, 'result', '执行结果验收正文'))
                c.artifact(p, key, attempt['id'], 'diff', '-return a - b\n+return a + b')
                c.artifact(p, key, attempt['id'], 'test', 'syntax-1 已通过')
                task = c.finish_attempt(p, attempt['id'], RunResult(0, False, 'success', 'fixture', 2, True), 1)
            # Avoid displaying OS notifications during unattended acceptance.
            version = task['state_version']
            c.claim_notice(p, key, version, f'{key}:{version}')


def run_collaboration():
    config = HubConfig.load(BASE / ('browser-data' + RUN))
    with httpx.Client(trust_env=False) as http:
        launch = http.post(URL + '/admin/action', json={'action': 'ui_ticket'},
                           headers={'Authorization': 'Bearer ' + config.admin_token}).json()['url']
    with sync_playwright() as pw:
        executable = os.environ.get('MH_BROWSER_EXECUTABLE') or shutil.which('chromium')
        browser = pw.chromium.launch(headless=True, executable_path=executable)
        context = browser.new_context(reduced_motion='reduce')
        context.grant_permissions(['clipboard-write'], origin=URL)
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(launch)

        def button(name):
            return page.get_by_role('button', name=name, exact=True)

        def board():
            button('协作看板').click()
            expect(page.get_by_label('项目范围', exact=True)).to_have_count(0)
            expect(page.locator('.cb-card').filter(has_text='验证证据分页')).to_be_visible()

        button('协作看板').click()
        expect(page.locator('.cb-empty')).to_be_visible()
        expect(page.locator('.cb-card')).to_have_count(0)
        page.get_by_role('button', name='全部项目').click()
        page.locator('.project-item').filter(has_text='B 协作验收').click()
        board()
        card = page.locator('.cb-card').filter(has_text='验证证据分页')
        for width in (375, 390, 768, 844, 1024, 1440, 1920):
            page.set_viewport_size({'width': width, 'height': 390 if width == 844 else 900})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
            card.focus()
            page.keyboard.press('Enter')
            expect(page.locator('.cb-detail h2')).to_be_focused()
            expect(page.locator('.cb-log')).to_contain_text('来源事件有缺口')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
            page.keyboard.press('Escape')
            expect(card).to_be_focused()
        card.click()
        appearance = page.get_by_role('combobox', name='外观', exact=True)
        for setting in ('dark', 'light'):
            page.get_by_role('button', name='设置', exact=True).click()
            appearance.select_option(setting)
            expect(appearance).to_be_enabled()
            page.get_by_role('button', name='关闭设置', exact=True).click()
            expect(page.locator('.cb-detail h2')).to_be_visible()
            page.screenshot(path=str(BASE / f'task-{setting}.png'))
        expect(page.locator('.cb-evidence pre')).to_contain_text('执行结果验收正文')
        button('代码差异').click()
        expect(page.locator('.cb-evidence pre')).to_contain_text('+return a + b')
        button('验证记录').click()
        expect(page.locator('.cb-evidence pre')).to_contain_text('syntax-1 已通过')
        expect(page.locator('.cb-log li').filter(has_text='诊断记录')).to_have_count(0)
        button('显示诊断记录（2）').click()
        expect(page.locator('.cb-log li').filter(has_text='诊断记录')).to_have_count(2)
        button('隐藏诊断记录（2）').click()
        expect(page.locator('.cb-log li').filter(has_text='诊断记录')).to_have_count(0)
        button('复制接续摘要').click()
        expect(page.get_by_role('status').filter(has_text='接续摘要')).to_be_visible()
        button('查看可见回复').click()
        button('继续读取正文').click()
        expect(page.locator('.cb-evidence pre')).to_contain_text('分页结束')
        assert not page.evaluate('Boolean(window.injected)')
        button('返回时间线').click()
        expect(button('查看可见回复')).to_be_focused()
        button('打开来源会话').click()
        expect(page.locator('.message-text').first).to_contain_text('来源会话验收正文')
        board()
        page.locator('.cb-card').filter(has_text='确认拒绝操作').click()
        button('批准执行').click()
        expect(button('暂不操作')).to_be_focused()
        page.keyboard.press('Escape')
        expect(button('批准执行')).to_be_focused()
        # An action in another tab must invalidate an open approval confirmation.
        button('批准执行').click()
        expect(button('确认批准执行')).to_be_visible()
        other = context.new_page()
        other.on('pageerror', lambda e: errors.append(str(e)))
        other.goto(URL + '/ui/')
        other.get_by_role('button', name='全部项目').click()
        other.locator('.project-item').filter(has_text='B 协作验收').click()
        other.get_by_role('button', name='协作看板', exact=True).click()
        expect(other.get_by_label('项目范围', exact=True)).to_have_count(0)
        other.locator('.cb-card').filter(has_text='确认拒绝操作').click()
        other.get_by_role('button', name='拒绝提案', exact=True).click()
        other.get_by_role('button', name='确认拒绝提案', exact=True).click()
        expect(other.locator('.cb-state')).to_have_text('已取消')
        other.close()
        page.bring_to_front()
        expect(button('确认批准执行')).to_have_count(0)
        expect(page.get_by_text('任务已更新，请重新核对后再操作。')).to_be_visible()
        expect(page.locator('.cb-state')).to_have_text('已取消')
        button('返回看板').click()
        card.click()
        button('取消任务').click()
        button('确认取消任务').click()
        expect(page.locator('.cb-state')).to_have_text('已取消')
        button('返回看板').click()
        button('历史记录').click()
        page.get_by_label('历史状态').select_option('cancelled')
        page.get_by_label('搜索协作任务').fill('证据')
        expect(page.locator('.cb-card')).to_have_count(1)
        expect(card).to_be_visible()
        assert not errors, errors
        browser.close()
    print('Collaboration acceptance passed using synthetic records and real HTTP.')


def seed_onboarding(config):
    fixtures = {
        config.codex_root / 'onboarding.jsonl': [
            {'type': 'session_meta', 'payload': {'id': 'onboarding', 'cwd': str(PROJECT)}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': '验收正文 codex'}},
        ],
        CURSOR_TRANSCRIPTS / 'onboarding.jsonl': [{'role': 'user', 'message': {'content': '验收正文 cursor'}}],
        config.claude_root / 'onboarding.jsonl': [
            {'type': 'queue-operation'},
            {'type': 'user', 'sessionId': 'onboarding', 'uuid': 'onboarding', 'cwd': str(PROJECT),
             'message': {'role': 'user', 'content': '验收正文 claude'}},
        ],
    }
    for file, rows in fixtures.items():
        file.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')


def auto_detection(response):
    return (response.url == URL + '/api/ui/project-discovery' and response.request.method == 'POST'
            and response.request.post_data_json.get('operation') == 'auto')


def create_and_detect(page):
    page.get_by_role('button', name='创建第一个项目', exact=True).click()
    dialog = page.get_by_role('dialog')
    dialog.get_by_label('本地项目目录', exact=True).fill(str(PROJECT))
    with page.expect_response(auto_detection) as pending:
        dialog.get_by_role('button', name='创建项目', exact=True).click()
    response = pending.value
    assert response.ok, response.text()
    expect(dialog).to_have_count(0)
    expect(page.get_by_role('heading', name='工具接入')).to_be_visible()
    return response.json()


def run_onboarding():
    config = HubConfig.load(BASE / ('browser-data' + RUN))
    manifest = Path(__file__).resolve().parents[1] / 'pyproject.toml'
    with manifest.open('rb') as source:
        version = tomllib.load(source)['project']['version']
    with httpx.Client(trust_env=False) as http:
        assert http.get(URL + '/health').json()['version'] == version
        launch = http.post(URL + '/admin/action', json={'action': 'ui_ticket'},
                           headers={'Authorization': 'Bearer ' + config.admin_token}).json()['url']
    with sync_playwright() as p:
        endpoint = os.environ.get('MH_DESKTOP_CDP_ENDPOINT')
        executable = os.environ.get('MH_BROWSER_EXECUTABLE')
        if endpoint:
            browser = p.chromium.connect_over_cdp(endpoint)
            page = browser.contexts[0].pages[0]
        else:
            browser = p.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
            page = browser.new_page(viewport={'width': 1440, 'height': 1040})
        page.goto(launch)
        page.get_by_role('button', name='设置', exact=True).click()
        page.get_by_role('button', name='关于', exact=True).click()
        expect(page.locator('.preferences-content')).to_contain_text(f'v{version}')
        page.get_by_role('button', name='关闭设置', exact=True).click()
        result = create_and_detect(page)
        assert {item['tool']: item['status'] for item in result['sources']} == dict.fromkeys(
            ('codex', 'cursor', 'claude'), 'enabled')
        assert all(not item['has_messages'] for item in result['sources'])
        response = page.request.get(URL + '/api/ui/conversations', params={'project_id': result['project_id']})
        assert response.ok and response.json()['items'] == []
        source_rows = page.locator('.source-row').filter(
            has=page.get_by_role('button', name='补录历史', exact=True))
        expect(source_rows).to_have_count(3)
        cursor = source_rows.filter(has=page.locator('.tool-badge.cursor'))
        cursor.get_by_role('button', name='暂停', exact=True).click()
        expect(cursor.get_by_role('button', name='开启', exact=True)).to_be_enabled()
        with page.expect_response(auto_detection) as redetection:
            page.get_by_role('button', name='重新检测 Agent', exact=True).click()
        assert next(item for item in redetection.value.json()['sources'] if item['tool'] == 'cursor')['status'] == 'paused'
        expect(cursor.get_by_role('button', name='开启', exact=True)).to_be_enabled()
        cursor.get_by_role('button', name='开启', exact=True).click()
        expect(cursor.get_by_role('button', name='暂停', exact=True)).to_be_enabled()
        pending = []
        page.route('**/api/ui/discovery', lambda route: pending.append(route), times=1)
        for tool in ('codex', 'cursor', 'claude'):
            row = source_rows.filter(has=page.locator(f'.tool-badge.{tool}'))
            with page.expect_request('**/api/ui/discovery'):
                row.get_by_role('button', name='补录历史', exact=True).click()
            if tool == 'codex':
                expect(row.get_by_role('button', name='暂停', exact=True)).to_be_disabled()
                expect(cursor.get_by_role('button', name='暂停', exact=True)).to_be_enabled()
                pending.pop().continue_()
            expect(row.get_by_role('button', name='暂停', exact=True)).to_be_enabled()
            expect(page.get_by_role('status').filter(has_text='历史补录已安排')).to_be_visible()
        page.get_by_role('button', name='任务中心').click()
        expect(page.get_by_role('heading', name='任务中心')).to_be_visible()
        page.get_by_role('button', name='工具接入', exact=True).first.click()
        page.get_by_role('button', name='补扫本机记录', exact=True).click()
        expect(page.get_by_text('已完成一次补扫')).to_be_visible()
        page.get_by_role('button', name='项目对话', exact=True).click()
        search = page.get_by_label('搜索项目对话')
        search.fill('验收正文')
        archive = page.get_by_label('对话归档筛选')
        cards = page.locator('.session-card')
        for tool in ('codex', 'cursor', 'claude'):
            page.get_by_label('按工具筛选').select_option(tool)
            card = cards.filter(has=page.locator(f'.tool-badge.{tool}'))
            expect(card).to_have_count(1)
            card.click()
            expect(page.locator('.message-text')).to_contain_text(f'验收正文 {tool}')
            page.get_by_role('button', name='归档对话').click()
            expect(card).to_have_count(0)
            archive.select_option('archived')
            expect(card).to_have_count(1)
            card.click()
            page.get_by_role('button', name='恢复对话').click()
            expect(card).to_have_count(0)
            archive.select_option('active')
            expect(card).to_have_count(1)
        browser.close()
    print('Onboarding passed for three built-in agents: auto-detection, pause, explicit backfill, search and archive.')


def run_agent_import():
    config = HubConfig.load(BASE / ('browser-data' + RUN))
    with httpx.Client(trust_env=False) as http:
        result = http.post(URL + '/admin/action', json={'action': 'ui_ticket'},
                           headers={'Authorization': 'Bearer ' + config.admin_token})
        result.raise_for_status()
        launch = result.json()['url']

    log_dir = ROOT / 'custom-jsonl'
    log_dir.mkdir()
    visible = {'session_id': 'fixture', 'message_id': 'existing', 'role': 'user',
               'text': '接入前已存在的消息', 'cwd': str(PROJECT), 'visibility': 'public'}

    def write_log(path, records):
        path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in records), encoding='utf-8')

    write_log(log_dir / 'existing.jsonl', [visible])
    spec = {
        'version': 1, 'name': 'Antigravity', 'project_path': str(PROJECT),
        'source': {'format': 'jsonl', 'root': str(log_dir), 'routing': 'cwd'},
        'fields': {key: key for key in ('session_id', 'message_id', 'role', 'text', 'cwd')},
        'roles': {'user': 'user', 'assistant': 'assistant'},
        'visible_when': {'field': 'visibility', 'equals': 'public'},
    }
    with sync_playwright() as p:
        executable = os.environ.get('MH_BROWSER_EXECUTABLE')
        browser = p.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
        page = browser.new_page(viewport={'width': 1440, 'height': 1040})
        page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
        detection_requests = []
        page.on('response', lambda response: detection_requests.append(response) if auto_detection(response) else None)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(launch)
        page.locator('.project-item.active + .project-more').click()
        page.get_by_role('menuitem', name='工具接入', exact=True).click()
        expect(page.get_by_role('heading', name='工具接入')).to_be_visible()
        codex = page.locator('.tool-panel').filter(has=page.get_by_role('heading', name='Codex', exact=True))
        codex.get_by_label('会话来源目录').fill(str(ROOT / 'codex'))
        codex.get_by_role('button', name='开启自动发现', exact=True).click()
        expect(page.get_by_role('status').filter(has_text='自动发现已开启')).to_be_visible()
        assert not detection_requests, 'An existing project was unexpectedly enrolled automatically'

        page.get_by_role('button', name='复制接入提示词', exact=True).click()
        prompt = page.evaluate('navigator.clipboard.readText()')
        assert 'JSONL' in prompt.upper()
        assert str(PROJECT.resolve()).replace('\\', '/').casefold() in prompt.replace('\\', '/').casefold().replace('//', '/')
        assert config.read_token not in prompt and config.admin_token not in prompt

        page.get_by_label('接入配置 JSON', exact=True).fill(json.dumps(spec))
        with page.expect_response(lambda response: response.url == URL + '/api/ui/agent-sources') as pending:
            page.get_by_role('button', name='预览接入配置', exact=True).click()
        assert pending.value.ok, pending.value.text()
        assert visible['text'] not in pending.value.text(), 'Preview response exposed source message bodies'
        source_row = page.locator('.tool-panel').filter(has_text='Antigravity').filter(
            has=page.get_by_role('button', name='补录历史', exact=True))
        expect(source_row).to_have_count(0)
        page.get_by_role('button', name='确认启用 Agent', exact=True).click()
        expect(source_row).to_have_count(1)
        expect(source_row.get_by_label('会话来源目录')).to_have_value(str(log_dir))
        source_row.get_by_role('button', name='暂停', exact=True).click()
        expect(source_row.get_by_text('发现已暂停')).to_be_visible()
        source_row.get_by_role('button', name='开启', exact=True).click()
        expect(source_row.get_by_role('button', name='暂停', exact=True)).to_be_enabled()
        expect(source_row.get_by_text('等待新会话', exact=True)).to_be_visible()
        source_row.screenshot(path=str(BASE / 'custom-panel.png'))

        page.get_by_role('button', name='项目对话', exact=True).click()
        filters = page.get_by_label('按工具筛选')
        filters.select_option(label='Antigravity')
        expect(page.locator('.session-card')).to_have_count(0)
        new_file = log_dir / 'new.jsonl'
        write_log(new_file, [
            {**visible, 'message_id': 'new', 'text': '新增公开内容'},
            {**visible, 'message_id': 'missing', 'text': '不应继承上一条目录', 'cwd': ''},
            {**visible, 'message_id': 'private', 'text': '不应采集的隐藏字段', 'visibility': 'private'},
            {**visible, 'message_id': 'other', 'text': '不应读到其他项目', 'cwd': str(BASE / 'other')},
        ])
        page.get_by_role('button', name='补扫本机记录', exact=True).click()
        card = page.locator('.session-card').filter(has_text='新增公开内容')
        expect(card).to_have_count(1)
        card.click()
        expect(page.locator('.message-text')).to_have_text(['新增公开内容'])
        expect(page.locator('.session-card .tool-badge')).to_have_text('Antigravity')

        page.locator('.project-item.active + .project-more').click()
        page.get_by_role('menuitem', name='工具接入', exact=True).click()
        source_row.get_by_role('button', name='补录历史', exact=True).click()
        expect(page.get_by_role('status').filter(has_text='历史补录已安排')).to_be_visible()
        page.get_by_role('button', name='补扫本机记录', exact=True).click()
        page.reload()
        page.get_by_role('button', name='项目对话', exact=True).click()
        filters.select_option(label='Antigravity')
        page.locator('.session-card').click()
        messages = page.locator('.message-text')
        expect(messages).to_have_count(2)
        assert set(messages.all_text_contents()) == {visible['text'], '新增公开内容'}
        assert not errors, errors
        browser.close()
    print('Custom Agent browser acceptance passed: existing project, prompt, preview, isolation, capture and backfill.')


async def agent_status(config, handoff_id, status, expected):
    async with (
        httpx.AsyncClient(trust_env=False, headers={'Authorization': 'Bearer ' + config.read_token}) as http,
        streamable_http_client(URL + '/mcp', http_client=http) as (reader, writer, _),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        project = await session.call_tool('resolve_project', {'path': str(PROJECT)})
        project_id = json.loads(project.content[0].text)['project_id']
        key = {'project_id': project_id, 'handoff_id': handoff_id}
        detail = await session.call_tool('get_handoff', key)
        assert json.loads(detail.content[0].text)['status'] == expected
        result = await session.call_tool('update_handoff_status', {
            **key, 'status': status, 'expected_status': expected,
        })
        assert not result.isError
        assert json.loads(result.content[0].text)['status'] == status


def run_handoffs():
    config = HubConfig.load(BASE / ('browser-data' + RUN))
    with httpx.Client(trust_env=False, headers={'Authorization': 'Bearer ' + config.admin_token}) as http:
        created = http.post(URL + '/admin/action', json={
            'action': 'project_open', 'name': '交接验收', 'path': str(PROJECT),
        })
        created.raise_for_status()
        launch = http.post(URL + '/admin/action', json={'action': 'ui_ticket'}).json()['url']
    with sync_playwright() as p, ThreadPoolExecutor(max_workers=1) as executor:
        executable = os.environ.get('MH_BROWSER_EXECUTABLE')
        endpoint = os.environ.get('MH_DESKTOP_CDP_ENDPOINT')
        if endpoint:
            browser = p.chromium.connect_over_cdp(endpoint)
            page = browser.contexts[0].pages[0]
        else:
            browser = p.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
            page = browser.new_page(viewport={'width': 1440, 'height': 1040})
        page.goto(launch)
        page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw Error('fixture');}}})")
        page.get_by_role('button', name='交接', exact=True).click()
        for origin, source, target_id, target in (
            ('codex', 'Codex', 'cursor', 'Cursor'), ('cursor', 'Cursor', 'codex', 'Codex'),
            ('codex', 'Codex', 'claude', 'Claude Code'),
        ):
            title = f'交给 {target} 的测试'
            page.get_by_role('button', name='新建交接', exact=True).click()
            page.get_by_label('标题', exact=True).fill(title)
            page.get_by_label('来源', exact=True).select_option(origin)
            page.get_by_label('接收方', exact=True).select_option(target_id)
            page.get_by_label('摘要', exact=True).fill('本地合成交接正文')
            page.get_by_role('button', name='保存交接').click()
            card = page.locator('.session-card').filter(has_text=title)
            expect(card).to_contain_text(f'{source} → {target} · 待接手')
            page.get_by_role('button', name=f'复制给 {target} 的指令').click()
            prompt = page.get_by_label(f'给 {target} 的指令')
            expect(prompt).to_have_value(re.compile('update_handoff_status'))
            handoff_id = page.locator('.handoff-metadata dd code').first.inner_text()
            expect(card).to_contain_text('待接手')
            if target_id == 'claude':
                page.get_by_role('button', name='复制交接正文').click()
                expect(prompt).to_have_value(re.compile('本地合成交接正文'))
            executor.submit(asyncio.run, agent_status(config, handoff_id, 'accepted', 'open')).result(timeout=15)
            expect(card).to_contain_text('已接手', timeout=10000)
            expect(page.locator('.handoff-detail-header')).to_contain_text('已接手')
            executor.submit(asyncio.run, agent_status(config, handoff_id, 'done', 'accepted')).result(timeout=15)
            expect(card).to_contain_text('已完成', timeout=10000)
        page.get_by_role('button', name='新建交接', exact=True).click()
        page.get_by_label('标题', exact=True).fill('手动状态验收')
        page.get_by_label('接收方', exact=True).select_option('codex')
        page.get_by_role('button', name='保存交接').click()
        page.get_by_role('button', name='手动标记为已接手').click()
        page.get_by_role('button', name='标记为已完成').click()
        expect(page.locator('.session-card').filter(has_text='手动状态验收')).to_contain_text('已完成')
        status_filter = page.get_by_label('按交接状态筛选')
        status_filter.select_option('open')
        expect(page.locator('.session-card')).to_have_count(0)
        status_filter.select_option('accepted')
        expect(page.locator('.session-card')).to_have_count(0)
        status_filter.select_option('done')
        expect(page.locator('.session-card')).to_have_count(4)
        card = page.locator('.session-card').filter(has_text='手动状态验收')
        expect(page.get_by_role('button', name='交接操作 · 手动状态验收')).to_have_count(0)
        card.click(button='right')
        page.get_by_role('menuitem', name='重命名').click()
        page.get_by_label('交接标题').fill('改名后的交接')
        page.get_by_role('dialog').get_by_role('button', name='保存', exact=True).click()
        card = page.locator('.session-card').filter(has_text='改名后的交接')
        expect(card).to_be_visible()
        card.click(button='right')
        page.once('dialog', lambda dialog: dialog.dismiss())
        page.get_by_role('menuitem', name='移除').click()
        expect(card).to_be_visible()
        card.click(button='right')
        page.once('dialog', lambda dialog: dialog.accept())
        page.get_by_role('menuitem', name='移除').click()
        expect(card).to_have_count(0)
        expect(page.get_by_role('heading', name='选择一条交接查看详情')).to_be_visible()
        browser.close()
    print('Handoff browser acceptance passed for Codex, Cursor and Claude Code targets using the MCP SDK.')


def run_context_menus():
    config = HubConfig.load(BASE / ('browser-data' + RUN))
    with httpx.Client(trust_env=False, headers={'Authorization': 'Bearer ' + config.admin_token}) as http:
        launch = http.post(URL + '/admin/action', json={'action': 'ui_ticket'}).json()['url']
    with sync_playwright() as p:
        executable = os.environ.get('MH_BROWSER_EXECUTABLE')
        browser = p.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
        page = browser.new_page(viewport={'width': 1440, 'height': 1040})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(launch)
        sidebar = page.get_by_role('navigation', name='项目', exact=True)
        page.get_by_role('button', name='全部项目').click()
        project = sidebar.locator('.project-item').filter(has_text='Z 项目')
        expect(project).to_be_visible()
        more = sidebar.get_by_role('button', name='项目操作 · Z 项目')
        more.click()
        expect(page.get_by_role('menuitem', name='工具接入')).to_be_visible()
        expect(page.get_by_role('menuitem', name='项目设置')).to_be_visible()
        page.keyboard.press('Escape')
        expect(more).to_be_focused()
        assert project.evaluate('(row) => row.parentElement.clientWidth - row.offsetWidth <= 1')
        project.click(button='right')
        expect(page.get_by_role('heading', name='A 项目', level=1)).to_be_visible()
        expect(page.get_by_role('menuitem', name='重命名')).to_be_focused()
        page.screenshot(path=str(BASE / 'project-menu.png'))
        page.keyboard.press('ArrowDown')
        expect(page.get_by_role('menuitem', name='置顶', exact=True)).to_be_focused()
        page.keyboard.press('Enter')
        expect(sidebar.locator('.project-item').first).to_contain_text('Z 项目')
        project.focus()
        page.keyboard.press('Shift+F10')
        expect(page.get_by_role('menu')).to_be_visible()
        page.keyboard.press('Escape')
        expect(project).to_be_focused()
        project.click(button='right')
        page.get_by_role('menuitem', name='重命名').click()
        page.get_by_label('项目名称').fill('菜单验收项目')
        page.get_by_role('dialog').get_by_role('button', name='保存', exact=True).click()
        project = sidebar.locator('.project-item').filter(has_text='菜单验收项目')
        project.click()
        project.click(button='right')
        page.get_by_role('menuitem', name='暂停').click()
        page.get_by_role('button', name='恢复项目', exact=True).click()
        page.locator('.project-item.active + .project-more').click()
        page.get_by_role('menuitem', name='项目设置', exact=True).click()
        expect(page.get_by_role('heading', name='项目状态')).to_have_count(0)
        expect(page.get_by_role('heading', name='项目归档')).to_have_count(0)
        project.click(button='right')
        page.get_by_role('menuitem', name='归档', exact=True).click()
        sidebar.get_by_role('button', name='已归档项目').click()
        project.click(button='right')
        page.get_by_role('menuitem', name='取消归档').click()
        expect(sidebar.get_by_role('button', name='已归档项目')).to_have_count(0)
        page.get_by_role('button', name='全部项目').click()
        project.click()

        page.get_by_role('button', name='项目对话', exact=True).click()
        main = page.locator('.session-card').filter(has_text='主对话验收')
        expect(main).to_be_visible()
        expect(page.get_by_role('button', name='对话操作 · 主对话验收')).to_have_count(0)
        main.click(button='right')
        page.get_by_role('menuitem', name='置顶', exact=True).click()
        expect(page.locator('.session-card').first).to_contain_text('主对话验收')
        main.click(button='right')
        page.get_by_role('menuitem', name='重命名').click()
        page.get_by_label('会话标题').fill('改名后的主对话')
        page.get_by_role('dialog').get_by_role('button', name='保存', exact=True).click()
        main = page.locator('.session-card').filter(has_text='改名后的主对话')
        expect(main).to_be_visible()
        page.get_by_role('button', name='含 1 个子任务').click()
        child = page.locator('.child-session-list .session-card')
        expect(child).to_contain_text('子任务验收')
        child.click(button='right')
        expect(page.get_by_role('menu')).to_have_count(0)
        main.click(button='right')
        page.get_by_role('menuitem', name='归档', exact=True).click()
        expect(main).to_have_count(0)
        page.get_by_label('对话归档筛选').select_option('archived')
        expect(main).to_be_visible()
        expander = page.get_by_role('button', name='含 1 个子任务')
        if expander.get_attribute('aria-expanded') != 'true':
            expander.click()
        expect(child).to_contain_text('已归档')
        main.click(button='right')
        page.get_by_role('menuitem', name='取消归档').click()
        expect(main).to_have_count(0)
        page.get_by_label('对话归档筛选').select_option('active')
        expect(main).to_be_visible()
        page.set_viewport_size({'width': 390, 'height': 844})
        main.click(button='right')
        expect(page.get_by_role('menuitem', name='取消置顶')).to_be_visible()
        page.screenshot(path=str(BASE / 'conversation-menu-mobile.png'))
        page.get_by_role('menuitem', name='取消置顶').click()
        expect(page.locator('.session-entry > .row-actions .session-card').first).to_contain_text('近期对话验收')
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'horizontal overflow'
        assert not errors, errors
        browser.close()
    print('Context menu browser acceptance passed at desktop and mobile widths.')


def run_appearance():
    config = HubConfig.load(BASE / ('browser-data' + RUN))

    def launch_url():
        with httpx.Client(trust_env=False, headers={'Authorization': 'Bearer ' + config.admin_token}) as http:
            response = http.post(URL + '/admin/action', json={'action': 'ui_ticket'})
            response.raise_for_status()
            return response.json()['url']

    def luminance(css_color):
        rgb = [float(value) / 255 for value in re.findall(r'[\d.]+', css_color)[:3]]
        linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in rgb]
        return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))

    def contrast(text, background):
        ink = luminance(text.evaluate('(el) => getComputedStyle(el).color'))
        surface = luminance(background.evaluate('(el) => getComputedStyle(el).backgroundColor'))
        return (max(ink, surface) + 0.05) / (min(ink, surface) + 0.05)

    with sync_playwright() as p:
        executable = os.environ.get('MH_BROWSER_EXECUTABLE')
        browser = p.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
        page = browser.new_page(viewport={'width': 1440, 'height': 1040}, color_scheme='dark')
        page.emulate_media(reduced_motion='reduce')
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(launch_url())
        appearance = page.get_by_role('combobox', name='外观', exact=True)
        page.get_by_role('button', name='设置', exact=True).click()
        expect(appearance).to_have_value('light')
        expect(page.locator('.appearance-setting').first).to_have_css('flex-direction', 'row')
        language = page.get_by_role('combobox', name='语言', exact=True)
        language.select_option('en')
        expect(page.locator('html')).to_have_attribute('lang', 'en')
        page.get_by_role('button', name='Close settings').click()
        expect(page.locator('.tabs button')).to_have_text(['Chats', 'Handoffs', 'Board'])
        page.get_by_role('button', name='Settings', exact=True).click()
        page.get_by_role('combobox', name='Language', exact=True).select_option('zh-CN')
        page.get_by_role('button', name='关闭设置', exact=True).click()
        expect(page.locator('html')).to_have_css('color-scheme', 'light')
        expect(page.locator('body')).to_have_css('background-color', 'rgb(255, 255, 255)')
        page.get_by_role('button', name='全部项目').click()
        project_button = page.locator('.project-item').filter(has_text='Z 项目').first
        project_button.click(button='right')
        project_menu = page.get_by_role('menu')
        pin = project_menu.get_by_role('menuitem', name='置顶', exact=True)
        pin.hover()
        expect(pin).to_have_css('color', 'rgb(25, 25, 25)')
        assert contrast(pin, pin) >= 4.5
        page.keyboard.press('Escape')
        page.get_by_role('navigation', name='项目', exact=True).locator('.project-item').filter(has_text='Z 项目').click()
        page.get_by_role('button', name='项目对话', exact=True).click()
        conversation = page.locator('.session-card').filter(has_text='主对话验收')
        conversation.click()
        message = page.locator('.message-text').first
        expect(message).to_have_text('主对话验收')
        archive = page.get_by_role('combobox', name='对话归档筛选')
        option = archive.locator('option[value="archived"]')
        expect(option).to_have_css('background-color', 'rgb(255, 255, 255)')
        expect(option).to_have_css('color', 'rgb(25, 25, 25)')
        for name in ('显示子任务会话',):
            check = page.get_by_role('checkbox', name=name, exact=True)
            expect(check).not_to_be_checked()
            expect(check).to_have_css('background-color', 'rgb(255, 255, 255)')
            check.focus()
            check.press('Space')
            expect(check).to_be_checked()
            expect(check).to_have_css('outline-style', 'solid')
            expect(check).to_have_css('background-color', 'rgb(244, 244, 244)')
            check.uncheck()
            if name == "显示子任务会话":
                conversation.click()
                expect(message).to_have_text("主对话验收")
        page.screenshot(path=str(BASE / 'appearance-light.png'))
        page.get_by_role('button', name='设置', exact=True).click()
        appearance.select_option('dark')
        expect(appearance).to_be_enabled()
        expect(page.locator('html')).to_have_css('color-scheme', 'dark')
        expect(page.locator('body')).to_have_css('background-color', 'rgb(25, 25, 25)')
        expect(message).to_have_text('主对话验收')
        expect(appearance).to_have_css('color', 'rgb(238, 238, 238)')
        expect(appearance).to_have_css('background-color', 'rgb(32, 32, 32)')
        expect(option).to_have_css('background-color', 'rgb(32, 32, 32)')
        expect(option).to_have_css('color', 'rgb(238, 238, 238)')
        assert contrast(message, page.locator('.conversation-layout')) >= 4.5
        assert contrast(appearance, appearance) >= 4.5
        assert HubConfig.load(config.data_dir).ui_theme == 'dark'
        page.get_by_role('button', name='关闭设置', exact=True).click()
        page.screenshot(path=str(BASE / 'appearance-dark.png'))

        conversation.click(button='right')
        menu = page.get_by_role('menu')
        rename = menu.get_by_role('menuitem', name='重命名')
        expect(menu).to_have_css('background-color', 'rgb(32, 32, 32)')
        assert contrast(rename, menu) >= 4.5
        rename.click()
        dialog = page.get_by_role('dialog', name='重命名')
        expect(dialog).to_have_css('background-color', 'rgb(32, 32, 32)')
        save = dialog.get_by_role('button', name='保存', exact=True)
        assert contrast(save, save) >= 4.5
        page.screenshot(path=str(BASE / 'appearance-dark-dialog.png'))
        page.keyboard.press('Escape')
        expect(conversation).to_be_focused()
        search = page.get_by_label('搜索项目对话', exact=True)
        search.fill('近期')
        expect(page.locator('.session-card')).to_have_count(1)
        for label, name in [('', 'search'), ('交接', 'handoffs'), ('项目设置', 'settings'), ('多设备同步', 'sync')]:
            if label == '项目设置':
                page.locator('.project-item.active + .project-more').click()
                page.get_by_role('menuitem', name=label, exact=True).click()
            elif label == '交接':
                page.get_by_role('button', name=label, exact=True).click()
            for setting in ('light', 'dark'):
                page.get_by_role('button', name='设置', exact=True).click()
                appearance.select_option(setting)
                expect(appearance).to_be_enabled()
                if label == '多设备同步':
                    page.get_by_role('button', name=label, exact=True).click()
                else:
                    page.get_by_role('button', name='关闭设置', exact=True).click()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.screenshot(path=str(BASE / f'{name}-{setting}.png'))
                if label == '多设备同步':
                    page.get_by_role('button', name='关闭设置', exact=True).click()
        page.close()

        reopened = browser.new_page(viewport={'width': 390, 'height': 844}, color_scheme='light')
        reopened.emulate_media(reduced_motion='reduce')
        reopened.on('pageerror', lambda error: errors.append(str(error)))
        reopened.add_init_script('''requestAnimationFrame(() => {
            window.firstScheme = getComputedStyle(document.documentElement).colorScheme
        })''')
        reopened.goto(launch_url())
        reopened.get_by_role('button', name='设置', exact=True).click()
        appearance = reopened.get_by_role('combobox', name='外观', exact=True)
        expect(appearance).to_have_value('dark')
        reopened.wait_for_function('window.firstScheme !== undefined')
        assert reopened.evaluate('window.firstScheme') == 'dark'
        expect(reopened.locator('html')).to_have_css('color-scheme', 'dark')
        assert reopened.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
        reopened.screenshot(path=str(BASE / 'appearance-dark-mobile.png'))
        reopened.emulate_media(color_scheme='light', reduced_motion='no-preference')
        expect(reopened.locator('html')).to_have_css('color-scheme', 'dark')
        appearance.select_option('system')
        expect(appearance).to_be_enabled()
        expect(reopened.locator('html')).to_have_css('color-scheme', 'light')
        reopened.emulate_media(color_scheme='dark')
        expect(reopened.locator('html')).to_have_css('color-scheme', 'dark')
        assert HubConfig.load(config.data_dir).ui_theme == 'system'
        for setting in ['light', 'dark'] * 20:
            appearance.select_option(setting)
            expect(appearance).to_be_enabled()
            expect(reopened.locator('html')).to_have_css('color-scheme', setting)
            assert HubConfig.load(config.data_dir).ui_theme == setting
        appearance.select_option('light')
        expect(appearance).to_be_enabled()
        expect(reopened.locator('body')).to_have_css('background-color', 'rgb(255, 255, 255)')
        assert HubConfig.load(config.data_dir).ui_theme == 'light'
        reopened.route('**/api/ui/action', lambda route: route.fulfill(status=503, json={'error': 'test'}))
        appearance.select_option('dark')
        expect(appearance).to_be_enabled()
        expect(appearance).to_have_value('light')
        expect(reopened.locator('html')).to_have_css('color-scheme', 'light')
        assert HubConfig.load(config.data_dir).ui_theme == 'light'
        assert not errors, errors
        browser.close()
    print('Appearance browser acceptance passed for switching, contrast and a fresh browser session.')


def run():
    config = HubConfig.load(BASE / ('browser-data' + RUN))
    with httpx.Client(trust_env=False) as http:
        result = http.post(URL + '/admin/action', json={'action': 'ui_ticket'},
                           headers={'Authorization': 'Bearer ' + config.admin_token})
        result.raise_for_status()
        launch = result.json()['url']
    errors = []
    with sync_playwright() as p:
        configured = os.environ.get('MH_BROWSER_EXECUTABLE')
        legacy = Path(os.environ.get('LOCALAPPDATA', '')) / 'ms-playwright/chromium-1243/chrome-win64/chrome.exe'
        executable = configured or (str(legacy) if legacy.is_file() else shutil.which('chromium'))
        browser = p.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
        page = browser.new_page(viewport={'width': 1440, 'height': 1040}, device_scale_factor=1)
        page.on('pageerror', lambda e: errors.append(str(e)))

        def capture(name):
            page.evaluate('window.scrollTo(0, 0)')
            page.screenshot(path=str(BASE / name), full_page=True)

        page.goto(launch)
        page.wait_for_load_state('networkidle')
        expect(page.get_by_role('heading', name='项目工作区', exact=True)).to_be_visible()
        assert not page.url.endswith(launch.split('#')[-1])
        capture('ui-empty.png')
        page.get_by_role('button', name='创建第一个项目', exact=True).click()
        expect(page.get_by_label('项目名称', exact=True)).to_be_focused()
        capture('ui-create.png')
        page.keyboard.press('Shift+Tab')
        expect(page.get_by_role('button', name='关闭新建项目')).to_be_focused()
        page.keyboard.press('Shift+Tab')
        expect(page.get_by_role('dialog').get_by_role('button', name='取消', exact=True)).to_be_focused()
        page.keyboard.press('Tab')
        expect(page.get_by_role('button', name='关闭新建项目')).to_be_focused()
        page.keyboard.press('Escape')
        expect(page.get_by_role('dialog')).to_have_count(0)
        expect(page.get_by_role('button', name='创建第一个项目', exact=True)).to_be_focused()
        page.get_by_role('button', name='创建第一个项目', exact=True).click()
        page.get_by_label('项目名称', exact=True).fill('跨工具接续验收')
        page.get_by_label('本地项目目录', exact=True).fill(str(PROJECT))
        with page.expect_response(auto_detection) as pending:
            page.get_by_role('dialog').get_by_role('button', name='创建项目', exact=True).click()
        response = pending.value
        assert response.ok, response.text()
        results = {item['tool']: item['status'] for item in response.json()['sources']}
        assert results['codex'] == results['cursor'] == 'enabled'
        expect(page.get_by_role('heading', name='工具接入')).to_be_visible()
        for i in range(2):
            page.locator('.tool-panel').nth(i).get_by_role('button', name='预览接入 →').click()
            expect(page.get_by_text('检查将写入的配置')).to_be_visible()
            assert config.read_token not in page.locator('.preview-panel').inner_text()
            page.get_by_role('button', name='应用接入配置').click()
            expect(page.get_by_text('已写入配置，请重新打开客户端并新建对话验证召回')).to_be_visible()
        page.get_by_role('button', name='检查 MCP 连接', exact=True).click()
        expect(page.get_by_text('MCP 服务连接检查通过；请在实际 Agent 中验证 Recall Skill')).to_be_visible(timeout=15000)
        records = [
            {'type': 'session_meta', 'payload': {'id': 'browser-codex', 'cwd': str(PROJECT)}},
            {'type': 'response_item', 'timestamp': '2026-10-25T08:00:00Z',
             'payload': {'type': 'message', 'role': 'user', 'content': '验证码有效期改为七分钟。发布需要人工批准。'}},
        ]
        (ROOT / 'codex/new.jsonl').write_text(''.join(json.dumps(r, ensure_ascii=False)+'\n' for r in records), encoding='utf-8')
        (CURSOR_TRANSCRIPTS / 'new.jsonl').write_text(json.dumps({
            'type': 'assistant', 'message': {'role': 'assistant', 'content': 'Cursor Review：验证码七分钟，尚未运行测试。<script>window.XSS=true</script>'}},
            ensure_ascii=False)+'\n', encoding='utf-8')
        with httpx.Client(trust_env=False, headers={'Authorization':'Bearer '+config.admin_token}) as http:
            for _ in range(100):
                if http.get(URL + '/admin/status').json()['messages'] >= 2:
                    break
                time.sleep(.15)
            else:
                raise AssertionError('background watcher did not capture new sessions without manual scan')
        page.get_by_role('button', name='补扫本机记录', exact=True).click()
        expect(page.get_by_text('已完成一次补扫')).to_be_visible()
        page.get_by_role('button', name='项目对话', exact=True).click()
        expect(page.locator('.session-card')).to_have_count(2)
        capture('ui-reader-empty.png')
        page.get_by_label('按工具筛选').select_option('cursor')
        expect(page.locator('.session-card')).to_have_count(1)
        page.get_by_label('搜索项目对话').fill('验证码')
        expect(page.locator('.session-card')).to_have_count(1)
        page.locator('.session-card').click()
        expect(page.locator('.message-text')).to_contain_text('尚未运行测试')
        assert page.evaluate('window.XSS') is None
        page.locator('.message summary').click()
        expect(page.get_by_role('button', name='复制消息 ID')).to_be_visible()
        page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
        message_id = page.locator('.message details code').first.inner_text()
        page.get_by_role('button', name='复制消息 ID').click()
        assert page.evaluate('navigator.clipboard.readText()') == message_id
        capture('ui-conversation.png')
        for width in (390, 768, 1024, 1440, 1920):
            page.set_viewport_size({'width': width, 'height': 900})
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), f'conversation overflow at {width}px'
            if width in (390, 768):
                capture(f'ui-conversation-{width}.png')
        page.set_viewport_size({'width': 1440, 'height': 1040})
        page.get_by_label('搜索项目对话').fill('不存在的关键词QZ9284')
        expect(page.get_by_text('没有匹配的讨论')).to_be_visible()
        page.locator('.project-item.active + .project-more').click()
        page.get_by_role('menuitem', name='项目设置', exact=True).click()
        page.get_by_label('新主题名称').fill('发布验收')
        page.get_by_role('button', name='创建主题', exact=True).click()
        expect(page.locator('.topic-row > span').filter(has_text='发布验收')).to_be_visible()
        capture('ui-settings.png')
        with page.expect_download() as pending:
            page.get_by_role('button', name='导出项目 JSON', exact=True).click()
        exported = pending.value
        destination = BASE / 'project-export.json'
        exported.save_as(destination)
        export_data = json.loads(destination.read_text(encoding='utf-8'))
        assert export_data['project']['name'] == '跨工具接续验收'
        assert len(export_data['messages']) == 2
        page.locator('.project-item.active + .project-more').click()
        page.get_by_role('menuitem', name='工具接入', exact=True).click()
        capture('ui-tools.png')
        for i in range(31):
            rows = [{'type':'session_meta','payload':{'id':f'page-{i}','cwd':str(PROJECT)}},
                    {'type':'response_item','payload':{'type':'message','role':'user','content':f'**分页验收 {i}**'}},
                    {'type':'response_item','payload':{'type':'message','role':'assistant',
                        'content':'`ok` $x^2$\n\n![external](https://example.invalid/image)\n\n' + 'line\n\n' * 80}}]
            (ROOT / f'codex/page-{i}.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in rows),encoding='utf-8')
        page.get_by_role('button', name='补扫本机记录', exact=True).click()
        expect(page.get_by_role('status').filter(has_text='已完成一次补扫')).to_be_visible()
        page.get_by_role('button', name='项目对话', exact=True).click()
        page.get_by_label('搜索项目对话').fill('')
        page.get_by_label('按工具筛选').select_option('')
        expect(page.locator('.session-card')).to_have_count(30)
        page.get_by_role('button', name='更多会话', exact=True).click()
        page.wait_for_timeout(800)  # Observe the debounce cycle that previously reset appended pages.
        if not os.environ.get('MH_BROWSER_RACE_RED'):
            expect(page.locator('.session-card')).to_have_count(33)
        with (CURSOR_TRANSCRIPTS / 'new.jsonl').open('a', encoding='utf-8') as stream:
            for i in range(40):
                stream.write(json.dumps({'type':'assistant','id':f'extra-{i}','message':{
                    'role':'assistant','content':f'Cursor history {i}' if i < 30 else f'LATE_CURSOR_ONLY_{i}'}})+'\n')
        page.get_by_role('button', name='补扫本机记录', exact=True).click()
        expect(page.get_by_role('status').filter(has_text='已完成一次补扫')).to_be_visible()
        page.get_by_label('按工具筛选').select_option('cursor')
        expect(page.locator('.session-card')).to_have_count(1)
        page.locator('.session-card').click()
        expect(page.get_by_role('button', name='继续读取原文')).to_be_visible()
        held = {}
        def delay_continuation(route):
            if 'cursor=' in route.request.url:
                held['route'] = route
                held['response'] = route.fetch()
            else:
                route.continue_()
        page.route('**/api/ui/messages?*', delay_continuation)
        page.get_by_role('button', name='继续读取原文').click()
        page.wait_for_timeout(200)
        assert held, 'continuation request was not intercepted'
        page.get_by_label('按工具筛选').select_option('codex')
        expect(page.locator('.session-card').first.locator('.tool-badge')).to_have_text('Codex')
        page.locator('.session-card').first.click()
        expect(page.locator('.message-text').first).to_contain_text('分页验收')
        expect(page.locator('.message-text strong')).to_contain_text('分页验收')
        expect(page.locator('.message-text code')).to_have_text('ok')
        expect(page.locator('.message-text math')).to_have_count(1)
        expect(page.locator('.message-text img')).to_have_count(0)
        reader = page.locator('.reading .message-list')
        reader.evaluate('el => el.scrollTop = 320')
        # wait_for_function evaluates a string inside the page and trips strict CSP.
        # Keep the production policy in force and poll with the browser's storage snapshot.
        deadline = time.monotonic() + 5
        while not any(
            item['name'].startswith('reader-position:') and item['value'] == '320'
            for origin in page.context.storage_state()['origins'] if origin['origin'] == URL
            for item in origin['localStorage']
        ):
            if time.monotonic() >= deadline:
                raise AssertionError('Reader scroll position was not persisted at 320px')
            page.wait_for_timeout(50)
        page.locator('.session-card').nth(1).click()
        expect(reader).to_have_js_property('scrollTop', 0)
        page.locator('.session-card').first.click()
        expect(reader).to_have_js_property('scrollTop', 320)
        held['route'].fulfill(response=held['response'])
        page.wait_for_timeout(400)
        expect(page.locator('.message-text').filter(has_text='LATE_CURSOR_ONLY')).to_have_count(0)
        page.unroute('**/api/ui/messages?*', delay_continuation)
        page.locator('.project-item.active + .project-more').click()
        page.get_by_role('menuitem', name='工具接入', exact=True).click()
        page.set_viewport_size({'width': 390, 'height': 844})
        capture('ui-mobile.png')
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'horizontal overflow'
        for section in ('项目设置', '自动识别与全局接入'):
            if section == '项目设置':
                page.locator('.project-item.active + .project-more').click()
                page.get_by_role('menuitem', name=section, exact=True).click()
            else:
                page.get_by_role('button', name='设置', exact=True).click()
                page.get_by_role('button', name=section, exact=True).click()
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), f'{section} mobile overflow'
        page.set_viewport_size({'width': 1440, 'height': 1040})
        capture('ui-global.png')
        # WebView2.Source behaves like location navigation: a fragment-only URL
        # will not remount React. Exercise the real desktop relogin controller.
        class BrowserWindow:
            def load_url(self, url):
                page.goto(url)

            def show(self):
                pass

            def restore(self):
                pass

        page.context.clear_cookies()
        assert page.request.get(URL + '/api/ui/session').status == 401
        # The acceptance job runs on Linux, where the native desktop platform is unavailable.
        # Relogin only needs a window controller that can load the fresh ticket URL.
        class AcceptancePlatform:
            uses_tray = False

            def show_window(self, window):
                window.show()
                window.restore()

        desktop = DesktopApp(DesktopService(config), None, platform=AcceptancePlatform())
        desktop.window = BrowserWindow()
        desktop.relogin()
        page.wait_for_load_state('networkidle')
        assert page.request.get(URL + '/api/ui/session').status == 200, 'desktop relogin did not exchange a ticket'
        assert '#ticket=' not in page.url, 'desktop relogin left private ticket in the address'
        assert not errors, errors
        browser.close()
    REPORT.write_text(json.dumps({'passed': True, 'checks': ['one_use_login','create_project','codex_cursor_discovery',
        'preview_apply_both_hosts','real_http_mcp_probe','tool_filter','search','original_message_reference',
        'stored_html_is_text','empty_search','create_topic','desktop_mobile_layout',
        'background_capture_without_manual_scan','snapshot_session_pagination','late_page_session_guard',
        'clipboard_reference','project_json_download','desktop_relogin_after_expiry',
        'dialog_keyboard_focus_and_escape','five_viewport_conversation_layout','mobile_settings_and_global_layout'],
        'browser_errors': errors, 'real_agent_ui_operated': False}, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Browser acceptance passed: 21 checks, no browser errors. Synthetic data only.')


if __name__ == '__main__':
    if '--setup' in sys.argv:
        setup()
    elif '--collaboration-only' in sys.argv:
        run_collaboration()
    elif '--handoffs-only' in sys.argv:
        run_handoffs()
    elif '--context-menus-only' in sys.argv:
        run_context_menus()
    elif '--appearance-only' in sys.argv:
        run_appearance()
    elif '--onboarding-only' in sys.argv:
        run_onboarding()
    elif '--agent-import-only' in sys.argv:
        run_agent_import()
    else:
        run()
