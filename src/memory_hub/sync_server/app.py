"""Bounded independent HTTP API. Never mounts the desktop management API."""
import json
import logging
from shutil import disk_usage
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .store import CHUNK_SIZE, MAX_BODY, SyncError


def create_app(store):
    last_disk_state = 'normal'

    def disk_state():
        nonlocal last_disk_state
        usage = disk_usage(store.path.parent)
        percent = usage.used * 100 / usage.total
        state = 'critical' if percent >= 90 else 'warning' if percent >= 75 else 'normal'
        if state != last_disk_state:
            logging.getLogger(__name__).warning('Sync disk usage %.1f%% (%s)', percent, state)
            last_disk_state = state
        return state

    async def endpoint(request):
        try:
            binary = request.method == 'PUT'
            bound = CHUNK_SIZE if binary else MAX_BODY
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > bound:
                    raise SyncError(413, 'request too large')
                body.extend(chunk)
            data = {} if binary or not body else json.loads(body)
            if not isinstance(data, dict):
                raise ValueError('JSON object required')
            path = request.url.path
            if path == '/v1/devices/enroll':
                return JSONResponse(store.enroll(**data))
            store.cleanup()
            with store.transaction():
                auth = request.headers.get('authorization', '')
                if not auth.startswith('Bearer '):
                    raise SyncError(401, 'device credential required')
                device = store.authenticate(auth[7:])
                capacity = disk_state()
                if capacity == 'critical' and (path in ('/v1/sync/push', '/v1/uploads')
                                                or path.startswith('/v1/uploads/')):
                    raise SyncError(507, 'uploads paused: disk usage at or above 90%')
                params = request.path_params
                if path == '/v1/devices':
                    result = store.device_profiles(device)
                elif path == '/v1/devices/name':
                    result = store.rename_device(device, **data)
                elif path == '/v1/projects/resolve':
                    result = {'global_project_id': store.resolve(device, **data)}
                elif path == '/v1/sync/push':
                    result = store.push(device, **data)
                elif path == '/v1/sync/pull':
                    result = store.pull(device, request.query_params.get('cursor'),
                                        int(request.query_params.get('limit', '100')),
                                        request.query_params.get('stream', 'messages'))
                elif path == '/v1/uploads':
                    result = store.start_upload(device, **data)
                elif binary:
                    result = store.put_chunk(device, params['upload_id'], int(params['index']), bytes(body))
                elif path.startswith('/v1/uploads/'):
                    result = store.commit_upload(device, params['upload_id'])
                elif path.startswith('/v1/operations/'):
                    return Response(store.download(device, params['op_id'], int(params['index']), request.query_params.get('epoch')),
                                    media_type='application/octet-stream')
                else:
                    result = {'protocol_version': 1, 'epoch': store.epoch, 'uploads_paused': store.paused,
                              'disk_state': capacity, 'device_names': True, 'archive_states': True}
                return JSONResponse(result)
        except SyncError as exc:
            return JSONResponse({'error': str(exc)}, status_code=exc.status)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return JSONResponse({'error': 'invalid request'}, status_code=400)

    return Starlette(routes=[Route(path, endpoint, methods=[method]) for path, method in (
        ('/v1/devices/enroll', 'POST'), ('/v1/projects/resolve', 'POST'),
        ('/v1/devices', 'GET'), ('/v1/devices/name', 'POST'),
        ('/v1/sync/push', 'POST'), ('/v1/sync/pull', 'GET'), ('/v1/sync/status', 'GET'),
        ('/v1/uploads', 'POST'), ('/v1/uploads/{upload_id}/chunks/{index}', 'PUT'),
        ('/v1/uploads/{upload_id}/commit', 'POST'), ('/v1/operations/{op_id}/chunks/{index}', 'GET'))])
