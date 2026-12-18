"""Create or reopen a project and independently enable its selected sources."""

from itertools import islice
from os import scandir
from pathlib import Path
import sqlite3
import stat

from ..common import canonical
from ..models import SESSION_TOOLS
from .source_preview import automatic_source_candidates, cursor_workspace_owner, preview_sources, project_directory

_AUTO_BASELINE_FILE_LIMIT = 10_000


def _source_key(row):
    tool = row.get("tool") if isinstance(row, dict) else None
    if tool not in SESSION_TOOLS:
        raise ValueError("请选择支持的会话来源。")
    locations = row.get("source_path"), row.get("workspace_path")
    if any(not isinstance(value, str) or not Path(value).is_absolute() for value in locations):
        raise ValueError("会话来源和工作目录必须是绝对路径。")
    return tool, *map(Path, locations)


def onboard_project(discovery, config, body):
    if not isinstance(body, dict):
        raise ValueError("请求必须为对象。")
    path = body.get("path")
    project = project_directory(path)
    include_history = body.get("include_history", False)
    name = body.get("name", "")
    requested = body.get("sources")
    if not isinstance(name, str) or type(include_history) is not bool:
        raise ValueError("请检查项目名称和历史补录选项。")
    if not isinstance(requested, list) or not requested:
        raise ValueError("请至少选择一个会话来源。")
    selected = dict.fromkeys(_source_key(row) for row in requested)

    store = discovery.store
    project_id = body.get("project_id")
    with store.lock:
        if project_id is None:
            opened = store.projects.open_or_create(path, name)
            project_id, created = opened["id"], opened["created"]
        else:
            mapping = store.db.execute("SELECT project_id FROM paths WHERE path=?", (canonical(path),)).fetchone()
            if not isinstance(project_id, str) or mapping is None or mapping[0] != project_id:
                raise ValueError("重试目录与已创建的项目不一致。")
            created = False

    candidates = {
        _source_key(row): row for row in preview_sources(discovery, config, path)["sources"]
        if row["workspace_path"] is not None
    }
    results = []
    for (tool, source, workspace) in selected:
        result = {"tool": tool, "source_path": str(source)}
        candidate = candidates.get((tool, source, workspace))
        try:
            if candidate is None or not candidate["exists"]:
                raise ValueError("来源目录已不可用或匹配关系已变化，请重新检查来源。")
            if not candidate["selectable"]:
                name = candidate["claimed_by"]["name"]
                raise ValueError(f"此来源已关联到项目「{name}」。")
            with store.lock:
                if tool == "cursor" and cursor_workspace_owner(store, project, project_id, workspace):
                    raise ValueError("会话的工作目录已关联到其他项目。")
                registered = discovery.register(project_id, tool, str(source), include_history, expected_root=source)
                captured = discovery.has_messages(project_id, registered["id"], tool)
            result.update(status="enabled", discovery_id=registered["id"], has_messages=captured)
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            result.update(status="failed", error=str(exc))
        results.append(result)
    return {"project_id": project_id, "created": created, "sources": results}


def _registered_source(store, project_id, tool):
    return store.db.execute(
        "SELECT id,root,identity,enabled FROM discovery_roots WHERE project_id=? AND tool=? "
        "ORDER BY enabled DESC,created,id LIMIT 1", (project_id, tool),
    ).fetchone()


def _root_identity(root):
    current = root.stat()
    if not stat.S_ISDIR(current.st_mode) or root.resolve() != root:
        raise ValueError("来源目录已变化，请重新检查来源。")
    return f"{current.st_dev}:{current.st_ino}"


def _registered_result(discovery, project_id, tool, source):
    result = {"tool": tool, "source_path": source["root"], "discovery_id": source["id"]}
    if not source["enabled"]:
        return {**result, "status": "paused"}
    try:
        current = _root_identity(Path(source["root"]))
    except (OSError, ValueError, RuntimeError):
        current = None
    if source["identity"] != current:
        return {**result, "status": "needs_confirmation", "message": "已登记的来源不可用或已被替换，请手动核对。"}
    with discovery.store.lock:
        captured = discovery.has_messages(project_id, source["id"], tool)
    return {**result, "status": "enabled", "has_messages": captured}


def _unique_cursor_root(candidates):
    if len(candidates) == 1 and candidates[0]["match"] == "exact" and candidates[0]["selectable"]:
        return Path(candidates[0]["source_path"])
    return None


def _enable_automatic_source(discovery, config, project, project_id, tool):
    store = discovery.store
    with store.lock:
        registered = _registered_source(store, project_id, tool)
    if registered:
        return _registered_result(discovery, project_id, tool, registered)

    candidates = automatic_source_candidates(discovery, config, project, project_id, tool)
    available = [candidate for candidate in candidates if candidate["exists"]]
    if not available:
        result = {"tool": tool, "status": "not_found"}
        if candidates:
            result["source_path"] = candidates[0]["source_path"]
        return result
    candidate = available[0]
    if tool == "cursor" and _unique_cursor_root(available) is None:
        return {"tool": tool, "status": "needs_confirmation",
                "message": "没有唯一且未被占用的精确匹配目录。请核对下方 Cursor 来源。"}

    root = Path(candidate["source_path"])
    identity = _root_identity(root)
    # Enumerate existing files without the store lock. Only new files are collected by default.
    # os.walk skips inaccessible directories by default, so probe read access to the root first.
    with scandir(root) as entries:
        next(entries, None)
    file_snapshot = tuple(map(str, islice(discovery.files(root, tool), _AUTO_BASELINE_FILE_LIMIT + 1)))
    if len(file_snapshot) > _AUTO_BASELINE_FILE_LIMIT:
        return {"tool": tool, "status": "needs_confirmation", "source_path": str(root),
                "message": "来源中的日志超过自动检测上限，请手动选择范围更小的目录。"}
    if tool == "cursor":
        current = automatic_source_candidates(discovery, config, project, project_id, tool)
        if _unique_cursor_root(current) != root:
            return {"tool": tool, "status": "needs_confirmation", "source_path": str(root),
                    "message": "Cursor 来源的匹配关系已变化，请手动核对。"}
    with store.lock:
        store.projects.require(project_id)
        if store.resolve_project(str(project)) != project_id:
            raise ValueError("项目目录归属已变化，请重新检查来源。")
        registered = _registered_source(store, project_id, tool)
        if not registered:
            if tool == "cursor" and discovery.cursor_conflict(project_id, root):
                return {"tool": tool, "status": "needs_confirmation", "source_path": str(root),
                        "message": "Cursor 来源已由其他项目登记，请手动核对。"}
            automatic = store.db.execute(
                "SELECT path FROM auto_projects WHERE project_id=?", (project_id,)
            ).fetchone()
            created = discovery.register(
                project_id, tool, str(root), expected_root=root, expected_identity=identity, file_snapshot=file_snapshot,
                include_history=bool(automatic and config.auto_history and any(
                    Path(automatic[0]).is_relative_to(Path(parent)) for parent in config.auto_roots)),
            )
            source_id = created["id"]
            return {"tool": tool, "status": "enabled", "source_path": str(root), "discovery_id": source_id,
                    "has_messages": discovery.has_messages(project_id, source_id, tool)}
    return _registered_result(discovery, project_id, tool, registered)


def auto_onboard_project(discovery, config, project_id, tools=None):
    """Enable the reliably identified sources of an existing project."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("请选择一个项目。")
    if tools is None:
        requested = SESSION_TOOLS
    elif isinstance(tools, list) and tools and all(tool in SESSION_TOOLS for tool in tools):
        requested = tuple(dict.fromkeys(tools))
    else:
        raise ValueError("请选择支持自动检测的 Agent。")
    store = discovery.store
    with store.lock:
        store.projects.require(project_id)
        paths = store.projects.mapped_paths(project_id)
    if not paths:
        raise ValueError("请先为项目添加本地目录。")
    project = project_directory(paths[0])
    results = []
    for tool in requested:
        try:
            results.append(_enable_automatic_source(discovery, config, project, project_id, tool))
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            results.append({"tool": tool, "status": "failed", "message": str(exc)})
    return {"project_id": project_id, "sources": results}
