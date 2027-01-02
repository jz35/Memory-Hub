"""Same-origin browser sessions and project-scoped management endpoints."""

from functools import wraps
from http.cookies import SimpleCookie
from inspect import iscoroutinefunction
import json
from pathlib import Path
import secrets
import sqlite3
import time

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import __version__
from ..ingestion import project_onboarding
from ..ingestion.custom_sources import enable_agent_source, preview_agent_source
from ..ingestion.source_preview import preview_sources
from ..modules.agents.public import (
    ProjectCapabilityContext,
    build_default_agent_registry,
    evaluate_project_capabilities,
)
from ..retrieval.web_queries import conversations as conversation_page
from ..retrieval.web_queries import overview as project_overview
from ..retrieval.web_queries import project_index, project_state
from ..runtime import ServiceUnavailable, require_runtime
from ..sync.controls import ControlError
from ..sync.devices import device_profiles
from .collaboration_web import capability, endpoint as collaboration_endpoint, read_routes


class BrowserSessions:
    def __init__(self, config):
        self.config = config
        self.tickets = {}
        self.sessions = {}

    def ticket(self):
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v > now}
        if len(self.tickets) >= 100:
            raise ValueError('too many outstanding launch tickets')
        value = secrets.token_urlsafe(32)
        self.tickets[value] = now + 60
        return {'ticket': value, 'expires_in': 60,
                'url': f'http://127.0.0.1:{self.config.port}/ui/#ticket={value}'}

    def exchange(self, ticket):
        expires = self.tickets.pop(ticket, 0)
        if expires <= time.monotonic():
            return None
        now = time.monotonic()
        self.sessions = {k: v for k, v in self.sessions.items() if v['expires'] > now}
        if len(self.sessions) >= 100:
            return None
        token = secrets.token_urlsafe(32)
        session = {'csrf': secrets.token_urlsafe(32), 'expires': now + 8 * 3600}
        self.sessions[token] = session
        return token, session

    def authenticate(self, scope, headers):
        if scope['method'] not in ('GET', 'HEAD'):
            expected = 'http://' + headers.get('host', '')
            if headers.get('origin') != expected:
                return 403, 'same-origin browser request required'
        if scope['path'] == '/api/ui/session' and scope['method'] == 'POST':
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get('cookie', ''))
            value = cookie.get('mh_session')
            session = self.sessions.get(value.value if value else '')
        except Exception:
            session = None
        if not session or session['expires'] <= time.monotonic():
            return 401, 'open Memory Hub from the local CLI to sign in'
        if scope['method'] not in ('GET', 'HEAD') and not secrets.compare_digest(
            headers.get('x-csrf-token', ''), session['csrf']
        ):
            return 403, 'valid CSRF token required'
        scope['ui_session'] = session
        return None


def guarded(function):
    asynchronous = iscoroutinefunction(function)

    @wraps(function)
    async def wrapped(request):
        try:
            if asynchronous:
                return await function(request)
            return await run_in_threadpool(function, request)
        except ServiceUnavailable:
            return JSONResponse({'error': 'service is starting'}, status_code=503)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        except TimeoutError:
            return JSONResponse({'error': 'operation timed out; retry after checking the service'}, status_code=504)
        except Exception:
            return JSONResponse({'error': 'operation failed; inspect local diagnostics'}, status_code=500)
    return wrapped


def routes(slot, config, sessions, action):
    @guarded
    async def session(request):
        if request.method == 'POST':
            body = await request.json()
            exchanged = sessions.exchange(body.get('ticket', ''))
            if not exchanged:
                return JSONResponse({'error': 'launch ticket expired or already used'}, status_code=401)
            token, current = exchanged
            response = JSONResponse({'csrf': current['csrf']})
            response.set_cookie('mh_session', token, httponly=True, samesite='strict', max_age=8 * 3600)
            return response
        return JSONResponse({'csrf': request.scope['ui_session']['csrf']})

    @guarded
    def bootstrap(request):
        store = require_runtime(slot).store
        with store.lock:
            projects = project_index(store)
        return JSONResponse({'projects': projects, 'ui_theme': config.ui_theme})

    @guarded
    def state(request):
        runtime = require_runtime(slot)
        store = runtime.store
        with store.lock:
            discovery = runtime.discovery.status()
            result = {**store.maintenance.status(include_projects=False, summary=True), 'projects': project_state(store, config.cursor_root),
                      'device_names': {p['device_id']: p['name'] for p in device_profiles(store)},
                      'discovery': discovery,
                      'agent_labels': {source['tool']: source['name'] for source in discovery if source.get('name')},
                      'last_mcp_call': runtime.last_mcp_call,
                      'allow_agent_handoff_writes': config.allow_agent_handoff_writes,
                      'ui_theme': config.ui_theme,
                      'hook_mode': config.hook_mode,
                      'hooks': store.task_memory.hook_status(),
                      'device_sources': [
                          {'tool': s.tool, 'path': s.path, 'enabled': s.enabled, 'project_id': s.project_id}
                          for s in config.sources if s.project_id is None
                      ],
                      'unassigned': store.list_unassigned(),
                      'collaboration': {pid: capability(enabled)
                                        for pid, enabled in store.collaboration.enabled_policies().items()},
                      'defaults': {'codex_root': str(config.codex_root),
                                   'cursor_root': str(config.cursor_root),
                                   'claude_root': str(config.claude_root),
                                   'antigravity_root': str(config.antigravity_root)},
                      'auto': {'roots': config.auto_roots, 'include_history': config.auto_history,
                               'projects': runtime.scout.auto_projects()},
                      'version': __version__}
            registry = runtime.agent_registry or build_default_agent_registry(include_experimental=True)
            device_available_agents = {}
            unavailable_reasons = {}
            for adapter in registry.list_adapters(include_experimental=True):
                avail = set(adapter.available_adapters())
                # Recall and handoff are served centrally by the hub when supported even without a per-agent store handle.
                if "recall" in adapter.descriptor.supported_capabilities:
                    avail.add("recall")
                if "handoff" in adapter.descriptor.supported_capabilities:
                    avail.add("handoff")
                if "review" in adapter.descriptor.supported_capabilities and runtime.store is not None:
                    avail.add("review")
                device_available_agents[adapter.descriptor.agent_id] = frozenset(avail)
                missing = adapter.descriptor.supported_capabilities - avail
                if missing:
                    unavailable_reasons[adapter.descriptor.agent_id] = {
                        cap: "unavailable" for cap in missing
                    }
            device_by_tool: dict[str, list] = {}
            for src in config.sources:
                if src.project_id is None:
                    device_by_tool.setdefault(src.tool, []).append(src)
            agent_caps = {}
            for proj in result['projects']:
                pid = proj['id']
                proj_enabled = bool(proj['enabled'])
                capture_sources: dict[str, dict] = {}
                for tool, srcs in device_by_tool.items():
                    capture_sources[tool] = {
                        'configured': True,
                        'enabled': any(s.enabled for s in srcs),
                        'has_messages': False,
                    }
                for item in discovery:
                    if item['project_id'] != pid:
                        continue
                    prev = capture_sources.get(item['tool'], {'configured': False, 'enabled': False, 'has_messages': False})
                    capture_sources[item['tool']] = {
                        'configured': True,
                        'enabled': prev['enabled'] or bool(item['enabled']),
                        'has_messages': prev['has_messages'] or bool(item['has_messages']),
                    }
                pol_row = store.collaboration.policy(pid) if proj_enabled else None
                pol = pol_row['policy'] if (pol_row and pol_row['policy'].get('enabled')) else None
                ctx = ProjectCapabilityContext(
                    project_id=pid,
                    project_enabled=proj_enabled,
                    capture_sources=capture_sources,
                    allow_handoff_writes=config.allow_agent_handoff_writes,
                    collaboration_enabled=pol is not None,
                    allowed_runners=frozenset(pol.get('allowed_runners', ())) if pol else frozenset(),
                    reviewer=str(pol.get('reviewer', '')) if pol else '',
                    device_available_agents=device_available_agents,
                    unavailable_reasons=unavailable_reasons,
                )
                agent_caps[pid] = evaluate_project_capabilities(registry, ctx, include_experimental=True)
            result['agent_capabilities'] = agent_caps
        result['integrations'] = runtime.integration.status()
        return JSONResponse(result)

    @guarded
    def diagnostics(request):
        store = require_runtime(slot).store
        params = request.query_params
        with store.lock:
            page = store.maintenance.diagnostic_page(
                params.get('project_id'), int(params.get('offset', '0')), int(params.get('limit', '25')),
                params.get('issues', '1') == '1')
        return JSONResponse(page)

    @guarded
    def conversations(request):
        runtime = require_runtime(slot)
        reg = getattr(runtime, 'agent_registry', None)
        allowed_tools = reg.list_capture_ids() if reg is not None else None
        with runtime.store.lock:
            result = conversation_page(runtime.store, request.query_params, allowed_tools=allowed_tools)
        return JSONResponse(result)

    @guarded
    def overview(request):
        runtime = require_runtime(slot)
        with runtime.store.lock:
            return JSONResponse(project_overview(runtime.store, request.query_params))

    @guarded
    async def change_handoff(request):
        runtime = require_runtime(slot)
        body = await request.json()
        project_id = body['project_id']
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError('project_id must be a nonempty string')
        if body['operation'] == 'create':
            reg = getattr(runtime, 'agent_registry', None)
            allowed_tools = reg.list_handoff_ids() if reg is not None else None
            result = await run_in_threadpool(
                runtime.store.create_handoff, project_id, body['title'], body.get('summary', ''),
                body.get('next_steps', []), body.get('files', []), body['to_tool'],
                source_session_id=body.get('source_session_id'), from_tool=body.get('from_tool'),
                constraints=body.get('constraints'),
                acceptance_criteria=body.get('acceptance_criteria'),
                verified_facts=body.get('verified_facts'),
                hypotheses=body.get('hypotheses'),
                decisions=body.get('decisions'),
                failed_attempts=body.get('failed_attempts'),
                unknowns=body.get('unknowns'),
                chained_from_handoff_id=body.get('chained_from_handoff_id'),
                allowed_tools=allowed_tools,
            )
            return JSONResponse(result)
        if body['operation'] == 'status':
            if body['expected_status'] is None:
                raise ValueError('expected_status is required')
            result = await run_in_threadpool(
                runtime.store.update_handoff_status, body['handoff_id'], body['status'], project_id=project_id,
                expected_status=body['expected_status'],
            )
            return JSONResponse(result)
        if body['operation'] == 'rename':
            return JSONResponse(await run_in_threadpool(
                runtime.store.handoffs.rename, project_id, body['handoff_id'], body['title'],
            ))
        if body['operation'] == 'remove':
            return JSONResponse(await run_in_threadpool(
                runtime.store.handoffs.remove, project_id, body['handoff_id'],
            ))
        raise ValueError('unknown handoff operation')

    @guarded
    def handoffs(request):
        runtime = require_runtime(slot)
        params = request.query_params
        with runtime.store.lock:
            project_id = params['project_id']
            if params.get('handoff_id'):
                data = runtime.store.get_handoff(
                    params['handoff_id'], max_chars=None, project_id=project_id,
                )
                from ..modules.handoff.public import build_structured_handoff_use_case

                data['structured'] = build_structured_handoff_use_case(runtime.store).execute(
                    params['handoff_id'], project_id, max_chars=12000, supports_mcp=True
                )
                return JSONResponse(data)
            return JSONResponse(runtime.store.list_handoffs(
                project_id, params.get('status') or None, cursor=params.get('cursor'),
            ))

    @guarded
    async def agent_runs(request):
        worker = require_runtime(slot).agent_worker
        if request.method == 'GET':
            params = request.query_params
            project_id = params['project_id']
            return JSONResponse({
                'items': worker.runs.list(project_id, params['handoff_id']),
                'can_retry': project_id in worker.projects,
            })
        body = await request.json()
        if body['operation'] == 'cancel':
            return JSONResponse(worker.cancel(body['project_id'], body['run_id']))
        if body['operation'] == 'retry':
            return JSONResponse(worker.retry(body['project_id'], body['run_id'], body['request_id'],
                                             project_path=body.get('project_path')))
        raise ValueError('unknown execution operation')

    @guarded
    def messages(request):
        p = request.query_params
        runtime = require_runtime(slot)
        raw_roles = p.get('roles')
        roles = (
            tuple(part.strip() for part in raw_roles.split(',') if part.strip())
            if raw_roles is not None and raw_roles != ''
            else None
        )
        with runtime.store.lock:
            result = runtime.store.read_conversation(p['project_id'], p['session_id'],
                                                      cursor=p.get('cursor'), max_chars=12000, roles=roles)
            result['archived'] = runtime.store.archives.conversation_archived(p['project_id'], p['session_id'])
        return JSONResponse(result)

    @guarded
    def search(request):
        p = request.query_params
        runtime = require_runtime(slot)
        with runtime.store.lock:
            result = runtime.store.search_context(p['project_id'], p.get('query', ''),
                                                    cursor=p.get('cursor'),
                                                    include_archived=p.get('include_archived') in ('1', 'true'))
        return JSONResponse(result)

    @guarded
    def topics(request):
        p = request.query_params
        runtime = require_runtime(slot)
        with runtime.store.lock:
            topics_store = runtime.store.topics
            if p.get('topic_id'):
                return JSONResponse(topics_store.detail(p['project_id'], p['topic_id']))
            result = topics_store.page(p['project_id'], p.get('query', ''), p.get('cursor'),
                                       int(p.get('limit', '100')), topic_state=p.get('state', ''))
            result['items'] = topics_store.describe(p['project_id'], result['items'])
        return JSONResponse(result)

    @guarded
    def source_preview(request):
        runtime = require_runtime(slot)
        return JSONResponse(preview_sources(runtime.discovery, config, request.query_params.get('path', '')))

    @guarded
    async def project_discovery(request):
        runtime = require_runtime(slot)
        body = await request.json()
        if isinstance(body, dict) and body.get('operation') == 'auto':
            result = await run_in_threadpool(
                project_onboarding.auto_onboard_project, runtime.discovery, config, body['project_id'], body.get('tools'),
            )
        else:
            result = await run_in_threadpool(project_onboarding.onboard_project, runtime.discovery, config, body)
        runtime.collector.scan_requested.set()
        return JSONResponse(result)

    @guarded
    async def agent_sources(request):
        runtime = require_runtime(slot)
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > 32 * 1024:
                raise ValueError('接入配置请求不能超过 32 KiB。')
            payload.extend(chunk)
        try:
            body = json.loads(payload)
        except (ValueError, RecursionError):
            raise ValueError('请导入有效的接入配置 JSON。') from None
        if not isinstance(body, dict) or not isinstance(body.get('project_id'), str):
            raise ValueError('接入配置缺少项目 ID。')
        project_id, spec = body['project_id'], body.get('spec')
        if body.get('operation') == 'preview':
            result = await run_in_threadpool(preview_agent_source, runtime.discovery, project_id, spec)
        elif body.get('operation') == 'enable':
            result = await run_in_threadpool(
                enable_agent_source, runtime.discovery, project_id, spec, body.get('preview_token'),
                confirm_dedicated=body.get('confirm_dedicated', False),
            )
        else:
            raise ValueError('不支持的接入操作。')
        if body.get('operation') == 'enable':
            runtime.collector.scan_requested.set()
        return JSONResponse(result)

    def change_discovery(runtime, body):
        manager = runtime.discovery
        with runtime.store.lock:
            operation = body.get('operation', 'register')
            if operation == 'register':
                if body['tool'] == 'cursor' and config.cursor_root.resolve().is_relative_to(Path(body['root']).resolve()):
                    raise ValueError('请为 Cursor 选择单个项目的 agent-transcripts 目录。')
                result = manager.register(body['project_id'], body['tool'], body['root'],
                                           body.get('include_history', False),
                                           confirm_identity=body.get('confirm_identity', False))
            elif operation == 'toggle':
                manager.set_enabled(body['id'], body['enabled'])
                result = {'status': 'updated'}
            elif operation == 'backfill':
                manager.backfill(body['id'])
                result = {'status': 'backfill_scheduled'}
            else:
                raise ValueError('unsupported discovery operation')
        return result

    @guarded
    async def discovery(request):
        body = await request.json()
        runtime = require_runtime(slot)
        result = await run_in_threadpool(change_discovery, runtime, body)
        if body.get('background') is True:
            runtime.collector.scan_requested.set()
            return JSONResponse(result, status_code=202)
        await runtime.collector._scan()
        return JSONResponse(result)

    @guarded
    async def integration(request):
        body = await request.json()
        runtime = require_runtime(slot)
        manager = runtime.integration
        operation = body.get('operation', 'preview')
        if operation == 'probe':
            return JSONResponse(await manager.probe())
        with runtime.store.lock:
            if operation == 'preview':
                result = manager.preview(body['project_id'], body['tool'], body.get('root'))
            elif operation == 'preview_global':
                result = manager.preview_global(body['tool'])
            elif operation == 'preview_hooks':
                result = manager.preview_hooks(body['project_id'], body['tool'], body.get('root'), body.get('mode'))
            elif operation == 'preview_global_hooks':
                result = manager.preview_global_hooks(body['tool'], body.get('mode'))
            elif operation == 'apply':
                result = manager.apply(body['id'])
            elif operation == 'restore':
                result = manager.restore(body['id'])
            else:
                raise ValueError('unsupported integration operation')
        return JSONResponse(result)

    @guarded
    async def sync(request):
        if request.method == 'GET':
            return JSONResponse(require_runtime(slot).sync_controls.status())
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError('请求必须为对象')
            return JSONResponse(await require_runtime(slot).sync_controls.perform(body))
        except ControlError as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
            # Never reflect pairing codes, tokens, URLs or server response bodies.
            return JSONResponse({'error': '同步操作未完成，请检查连接、项目对应关系及历史预览后重试'}, status_code=400)

    @guarded
    async def ui_action(request):
        return await action(request)

    return [Route('/api/ui/' + name, endpoint, methods=methods) for name, endpoint, methods in (
        *read_routes(slot),
        ('collaboration', guarded(collaboration_endpoint(slot, sessions)), ['POST']),
        ('bootstrap', bootstrap, ['GET']),
        ('session', session, ['GET', 'POST']), ('sync', sync, ['GET', 'POST']), ('state', state, ['GET']),
        ('diagnostics', diagnostics, ['GET']),
        ('conversations', conversations, ['GET']), ('messages', messages, ['GET']),
        ('search', search, ['GET']), ('topics', topics, ['GET']), ('overview', overview, ['GET']),
        ('handoffs', handoffs, ['GET']), ('handoffs', change_handoff, ['POST']),
        ('agent-runs', agent_runs, ['GET', 'POST']),
        ('source-preview', source_preview, ['GET']), ('project-discovery', project_discovery, ['POST']),
        ('agent-sources', agent_sources, ['POST']),
        ('discovery', discovery, ['POST']),
        ('integration', integration, ['POST']),
        ('action', ui_action, ['POST']))]
