"""Authenticated local administration. Each action is one function."""

from dataclasses import replace
from pathlib import Path
import sqlite3

from starlette.responses import JSONResponse

from ..config import APPEARANCE_THEMES, HOOK_MODES
from ..models import Source
from ..runtime import ServiceUnavailable

UNKNOWN = "unknown action; see user guide for supported administration commands"


def bind_action(slot, browser, sync_status):
    async def ui_ticket(_runtime, _body, _request):
        return JSONResponse(browser.ticket())

    async def sync_action(runtime, body, _request):
        worker = runtime.sync.worker
        if body["action"] == "sync_run" and worker:
            await worker.sync_now()
        return JSONResponse(sync_status())

    async def scan(runtime, _body, _request):
        await runtime.collector._scan()
        return JSONResponse({"status": "scanned"})

    async def auto_settings(runtime, body, _request):
        roots = body["roots"]
        config = runtime.config
        if not isinstance(roots, list) or any(
            not isinstance(r, str) or not Path(r).is_absolute() or not Path(r).is_dir() for r in roots
        ):
            raise ValueError("auto project roots must be existing absolute directories")
        if not isinstance(body.get("include_history", True), bool):
            raise ValueError("include_history must be boolean")
        config.auto_roots = list(dict.fromkeys(str(Path(r).resolve()) for r in roots))
        config.auto_history = body.get("include_history", True)
        config.save()
        await runtime.collector._scan()
        return JSONResponse({
            "status": "saved",
            "roots": config.auto_roots,
            "include_history": config.auto_history,
        })

    def project_open(runtime, body, _request):
        path = body.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_dir():
            raise ValueError("请选择已存在的项目文件夹")
        return runtime.store.projects.open_or_create(path, body.get("name", ""))

    def project_add(runtime, body, request):
        if request.url.path.startswith("/api/ui/") and (not body.get("paths") or any(
            not Path(p).is_absolute() or not Path(p).is_dir() for p in body["paths"]
        )):
            raise ValueError("project requires existing absolute directories")
        return {"id": runtime.store.create_project(body["name"], body.get("paths", []))}

    def path_add(runtime, body, request):
        if request.url.path.startswith("/api/ui/") and (
            not Path(body["path"]).is_absolute() or not Path(body["path"]).is_dir()
        ):
            raise ValueError("path must be an existing absolute directory")
        runtime.store.map_path(body["project_id"], body["path"])
        return {"status": "mapped"}

    def discovery_register(runtime, body, _request):
        return runtime.discovery.register(
            body["project_id"], body["tool"], body["root"], body.get("include_history", False)
        )

    def discovery_toggle(runtime, body, _request):
        runtime.discovery.set_enabled(body["id"], body["enabled"])
        return {"status": "updated"}

    def discovery_backfill(runtime, body, _request):
        runtime.discovery.backfill(body["id"])
        return {"status": "scheduled"}

    def source_add(runtime, body, _request):
        path = Path(body["path"]).resolve()
        if not path.exists():
            raise ValueError("source path does not exist")
        pid = body.get("project_id")
        if pid:
            runtime.store.projects.require(pid)
        source = Source(body["tool"], str(path), pid)
        config = runtime.config
        if source not in config.sources:
            config.sources.append(source)
            config.save()
            runtime.collector.sources = list(config.sources)
        return {
            "status": "registered",
            "watch_activation": "watch roots refresh automatically; scans active now",
        }

    def _find_source_index(config, body):
        tool = body["tool"]
        target = str(Path(body["path"]).resolve())
        pid = body.get("project_id")
        for idx, item in enumerate(config.sources):
            if item.tool == tool and str(Path(item.path).resolve()) == target and item.project_id == pid:
                return idx
        raise ValueError("source not found")

    def source_toggle(runtime, body, _request):
        enabled = body["enabled"]
        if type(enabled) is not bool:
            raise ValueError("enabled must be boolean")
        config = runtime.config
        idx = _find_source_index(config, body)
        updated = replace(config.sources[idx], enabled=enabled)
        config.sources[idx] = updated
        config.save()
        runtime.collector.sources = list(config.sources)
        if enabled:
            runtime.collector.scan_requested.set()
        else:
            with runtime.store.transaction():
                runtime.store.collaboration.reconcile_queue()
        return {"status": "updated", "enabled": enabled}

    def source_revoke(runtime, body, _request):
        remove = body.get("remove", False)
        if type(remove) is not bool:
            raise ValueError("remove must be boolean")
        config = runtime.config
        idx = _find_source_index(config, body)
        if remove:
            config.sources.pop(idx)
        else:
            config.sources[idx] = replace(config.sources[idx], enabled=False)
        config.save()
        runtime.collector.sources = list(config.sources)
        with runtime.store.transaction():
            runtime.store.collaboration.reconcile_queue()
        return {"status": "revoked", "removed": remove}

    def pause_or_resume(runtime, body, _request):
        kind = body["action"]
        runtime.store.pause(body["project_id"], kind == "pause")
        return {"status": kind}

    def project_rename(runtime, body, _request):
        return {"name": runtime.store.projects.rename(body["project_id"], body["name"])}

    def project_pin(runtime, body, _request):
        return {"pinned": runtime.store.projects.pin(body["project_id"], body["pinned"])}

    def session_pin(runtime, body, _request):
        return {"pinned": runtime.store.messages.pin_session(body["project_id"], body["session_id"], body["pinned"])}

    def archive(runtime, body, _request):
        session_id = body["session_id"] if body["action"] == "session_archive" else None
        if body["action"] == "session_archive" and session_id is None:
            raise ValueError("invalid conversation ID")
        return runtime.store.archives.set(body["project_id"], body["archived"], session_id=session_id)

    def topic_add(runtime, body, _request):
        return {"id": runtime.store.create_topic(body["project_id"], body["name"], body.get("aliases", []))}

    def topic_link(runtime, body, _request):
        project_id, topic_id = body["project_id"], body["topic_id"]
        runtime.store.link_messages(project_id, topic_id, body["message_ids"])
        return {"status": "linked", "topic": runtime.store.topics.detail(project_id, topic_id)}

    def topic_unlink(runtime, body, _request):
        runtime.store.unlink_messages(body["project_id"], body["topic_id"], body["message_ids"])
        return {"status": "unlinked", "original_messages_retained": True}

    def assign_unassigned(runtime, body, _request):
        return runtime.store.assign_unassigned(body["project_id"], body["source_id"])

    def topic_rename(runtime, body, _request):
        runtime.store.rename_topic(body["project_id"], body["topic_id"], body["name"], body.get("aliases"))
        return {"status": "renamed"}

    def topic_confirm(runtime, body, _request):
        runtime.store.topics.confirm(body["project_id"], body["topic_id"])
        return {"status": "confirmed"}

    def session_rename(runtime, body, _request):
        runtime.store.messages.rename_session(body["project_id"], body["session_id"], body["title"])
        return {"status": "renamed"}

    def topic_merge(runtime, body, _request):
        runtime.store.merge_topics(body["project_id"], body["source_topic_id"], body["target_topic_id"])
        return {"status": "merged"}

    def topic_archive(runtime, body, _request):
        runtime.store.archive_topic(body["project_id"], body["topic_id"])
        return {"status": "archived", "original_messages_retained": True}

    def handoff_settings(runtime, body, _request):
        allowed = body["allow_agent_handoff_writes"]
        if type(allowed) is not bool:
            raise ValueError("allow_agent_handoff_writes must be a boolean")
        config = runtime.config
        previous = config.allow_agent_handoff_writes
        config.allow_agent_handoff_writes = allowed
        try:
            config.save()
        except OSError:
            config.allow_agent_handoff_writes = previous
            raise
        return {"allow_agent_handoff_writes": allowed}

    def appearance_settings(runtime, body, _request):
        theme = body["ui_theme"]
        if theme not in APPEARANCE_THEMES:
            raise ValueError("ui_theme must be light, dark or system")
        config = runtime.config
        previous = config.ui_theme
        config.ui_theme = theme
        try:
            config.save()
        except OSError:
            config.ui_theme = previous
            raise
        return {"ui_theme": theme}

    def hook_settings(runtime, body, _request):
        config = runtime.config
        mode = body.get("hook_mode", config.hook_mode)
        if mode not in HOOK_MODES:
            raise ValueError("hook_mode must be basic, auto or strict")
        overview = body.get("hook_overview_tokens", config.hook_overview_tokens)
        prompt = body.get("hook_prompt_tokens", config.hook_prompt_tokens)
        if type(overview) is not int or not 150 <= overview <= 2000:
            raise ValueError("hook_overview_tokens must be between 150 and 2000")
        if type(prompt) is not int or not 150 <= prompt <= 4000:
            raise ValueError("hook_prompt_tokens must be between 150 and 4000")
        prev = (config.hook_mode, config.hook_overview_tokens, config.hook_prompt_tokens)
        config.hook_mode = mode
        config.hook_overview_tokens = overview
        config.hook_prompt_tokens = prompt
        try:
            config.save()
        except OSError:
            config.hook_mode, config.hook_overview_tokens, config.hook_prompt_tokens = prev
            raise
        return {
            "hook_mode": config.hook_mode,
            "hook_overview_tokens": config.hook_overview_tokens,
            "hook_prompt_tokens": config.hook_prompt_tokens,
        }

    def delete_preview(runtime, body, _request):
        return runtime.store.messages.deletion_preview(body["project_id"], body["message_ids"])

    def delete(runtime, body, _request):
        if body.get("confirm") is not True:
            raise ValueError("use delete_preview first; deleting originals requires confirm=true")
        runtime.store.delete_messages(body["project_id"], body["message_ids"])
        return {"status": "deleted", "source_files_unchanged": True}

    def export(runtime, body, _request):
        return runtime.store.export(body["project_id"])

    def backup(runtime, body, _request):
        runtime.store.backup(body["path"])
        return {"status": "backed_up"}

    direct = {
        "ui_ticket": ui_ticket,
        "sync_status": sync_action,
        "sync_run": sync_action,
        "scan": scan,
        "auto_settings": auto_settings,
    }
    locked = {
        "project_open": project_open,
        "project_add": project_add,
        "path_add": path_add,
        "discovery_register": discovery_register,
        "discovery_toggle": discovery_toggle,
        "discovery_backfill": discovery_backfill,
        "source_add": source_add,
        "source_toggle": source_toggle,
        "source_revoke": source_revoke,
        "pause": pause_or_resume,
        "resume": pause_or_resume,
        "project_archive": archive,
        "session_archive": archive,
        "project_rename": project_rename,
        "project_pin": project_pin,
        "session_pin": session_pin,
        "topic_add": topic_add,
        "topic_link": topic_link,
        "topic_unlink": topic_unlink,
        "assign_unassigned": assign_unassigned,
        "topic_rename": topic_rename,
        "topic_confirm": topic_confirm,
        "session_rename": session_rename,
        "topic_merge": topic_merge,
        "topic_archive": topic_archive,
        "handoff_settings": handoff_settings,
        "appearance_settings": appearance_settings,
        "hook_settings": hook_settings,
        "delete_preview": delete_preview,
        "delete": delete,
        "export": export,
        "backup": backup,
    }

    async def action(request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("request must be an object")
            kind = body["action"]
            if kind in direct:
                if kind != "ui_ticket" and slot.value is None:
                    raise ServiceUnavailable()
                return await direct[kind](slot.value, body, request)
            handler = locked.get(kind)
            if handler is None:
                raise ValueError(UNKNOWN)
            runtime = slot.value
            if runtime is None:
                raise ServiceUnavailable()
            with runtime.store.lock:
                result = handler(runtime, body, request)
            return JSONResponse(result)
        except ServiceUnavailable:
            return JSONResponse({"error": "service is starting"}, status_code=503)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    return action
