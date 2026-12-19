"""Authenticated local HTTP routes for deterministic agent lifecycle hooks."""

from __future__ import annotations

import sqlite3

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..runtime import ServiceUnavailable, require_runtime


def hook_routes(slot, config):
    async def event(request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("hook payload must be a JSON object")
            runtime = require_runtime(slot)

            def process():
                with runtime.store.lock:
                    return runtime.store.task_memory.handle_hook_event(
                        body,
                        default_mode=config.hook_mode,
                        overview_tokens=config.hook_overview_tokens,
                        prompt_tokens=config.hook_prompt_tokens,
                    )

            return JSONResponse(await run_in_threadpool(process))
        except ServiceUnavailable:
            return JSONResponse({"error": "service is starting"}, status_code=503)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def flush(request):
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("events"), list):
                raise ValueError("flush request must include an events list")
            events = body["events"]
            if len(events) > 200:
                raise ValueError("flush batch exceeds 200 events")
            runtime = require_runtime(slot)

            def process():
                with runtime.store.lock:
                    return runtime.store.task_memory.flush_hook_events(
                        events,
                        default_mode=config.hook_mode,
                        overview_tokens=config.hook_overview_tokens,
                        prompt_tokens=config.hook_prompt_tokens,
                    )

            return JSONResponse(await run_in_threadpool(process))
        except ServiceUnavailable:
            return JSONResponse({"error": "service is starting"}, status_code=503)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    def status(request):
        try:
            runtime = require_runtime(slot)
            project_id = request.query_params.get("project_id") or None
            with runtime.store.lock:
                summary = runtime.store.task_memory.hook_status(project_id)
            return JSONResponse({
                "hook_mode": config.hook_mode,
                "overview_tokens": config.hook_overview_tokens,
                "prompt_tokens": config.hook_prompt_tokens,
                **summary,
            })
        except ServiceUnavailable:
            return JSONResponse({"error": "service is starting"}, status_code=503)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    return [
        Route("/admin/hooks/event", event, methods=["POST"]),
        Route("/admin/hooks/flush", flush, methods=["POST"]),
        Route("/admin/hooks/status", status, methods=["GET"]),
    ]
