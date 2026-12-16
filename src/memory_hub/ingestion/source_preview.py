"""Read-only source suggestions for a project directory."""

from pathlib import Path

from ..common import canonical
from ..retrieval.labels import cursor_slug
from .autoproject import cursor_folder_key, resolve_cursor_folder
from .discovery import read_claude_cwd

_MATCH_ORDER = {"exact": 0, "parent": 1, "child": 2, "unknown": 3}
_CLAUDE_PREVIEW_FILES = 96


def _claude_candidate(discovery, root, project):
    project_key = canonical(str(project))
    matched = {}
    exists = limited = False
    try:
        exists = root.is_dir()
        if exists:
            for index, file in enumerate(discovery.files(root, 'claude')):
                if index == _CLAUDE_PREVIEW_FILES:
                    limited = True
                    break
                try:
                    cwd, state = read_claude_cwd(file)
                    if not cwd or not Path(cwd).is_absolute():
                        limited |= state == 'metadata_limit'
                        continue
                    key = canonical(cwd)
                except (OSError, ValueError, RuntimeError):
                    limited = True
                    continue
                if key == project_key:
                    relation = 'exact'
                elif project_key.startswith(key + '/'):
                    relation = 'parent'
                elif key.startswith(project_key + '/'):
                    relation = 'child'
                else:
                    continue
                matched[key] = {'path': cwd, 'match': relation}
    except (OSError, RuntimeError):
        limited = True
    workspaces = sorted(matched.values(), key=lambda row: (_MATCH_ORDER[row['match']], row['path'].casefold()))
    match = 'ambiguous' if len(workspaces) > 1 else workspaces[0]['match'] if workspaces else 'configured'
    return {
        'tool': 'claude', 'workspace_path': str(project), 'source_path': str(root), 'match': match,
        'exists': exists, 'claimed_by': None, 'selectable': exists, 'preselected': match == 'exact' and not limited,
        'matched_workspaces': workspaces, 'preview_limited': limited,
    }


def _workspace_key(directory):
    return cursor_folder_key(cursor_slug(str(directory)))


def _cursor_candidates(project, projects_root):
    root = projects_root.resolve()
    if not root.is_dir():
        return []
    project_key = _workspace_key(project)
    parent_keys = {_workspace_key(parent) for parent in project.parents}
    candidates = []
    for entry in root.iterdir():
        key = cursor_folder_key(entry.name)
        if not key or not (key == project_key or key in parent_keys or key.startswith(project_key + "-")):
            continue
        source = entry / "agent-transcripts"
        try:
            exists = source.resolve() == source and source.is_dir()
        except (OSError, RuntimeError):
            continue
        if not exists:
            continue
        workspace = resolve_cursor_folder(entry.name, folder_key=cursor_folder_key)
        if workspace is None:
            match = "unknown"
        elif workspace == project:
            match = "exact"
        elif workspace in project.parents:
            match = "parent"
        elif project in workspace.parents:
            match = "child"
        else:
            continue  # A shared prefix can also come from a hyphenated sibling.
        candidates.append((source, workspace, match))
    return sorted(candidates, key=lambda item: (_MATCH_ORDER[item[2]], str(item[0]).casefold(), str(item[0])))


def project_directory(path):
    if not isinstance(path, str) or not path or len(path) > 4096:
        raise ValueError("请选择已存在的本地项目目录。")
    original = Path(path)
    if not original.is_absolute() or not original.is_dir():
        raise ValueError("请选择已存在的本地项目目录。")
    return original.resolve()


def cursor_workspace_owner(store, project, project_id, workspace):
    """Account for the prospective project before it has an exact path mapping."""
    if workspace is None:
        return None
    match = store.projects.match_path(str(workspace))
    if match is None or match["project_id"] == project_id:
        return None
    if workspace.is_relative_to(project) and not Path(match["path"]).is_relative_to(project):
        return None  # The new project will own paths below its more specific mapping.
    row = store.db.execute("SELECT id,name FROM projects WHERE id=?", (match["project_id"],)).fetchone()
    return dict(row)


def _configured_candidate(project, root, tool, exists):
    return {
        "tool": tool, "workspace_path": str(project), "source_path": str(root),
        "match": "configured", "exists": exists, "claimed_by": None,
        "selectable": exists, "preselected": exists,
    }


def _cursor_previews(discovery, cursor, project, project_id):
    sources = []
    store = discovery.store
    with store.lock:
        for source, workspace, match in cursor:
            owner = discovery.cursor_conflict(project_id, source)
            claim_reason = "registered" if owner else None
            if not owner:
                owner = cursor_workspace_owner(store, project, project_id, workspace)
                if owner:
                    claim_reason = "workspace"
            selectable = workspace is not None and owner is None
            sources.append({
                "tool": "cursor", "workspace_path": str(workspace) if workspace else None,
                "source_path": str(source), "match": match, "exists": True, "claimed_by": owner,
                "claim_reason": claim_reason,
                "selectable": selectable, "preselected": selectable and match == "exact" and len(cursor) == 1,
            })
    return sources


def automatic_source_candidates(discovery, config, project, project_id, tool):
    if tool == "cursor":
        return _cursor_previews(discovery, _cursor_candidates(project, config.cursor_root), project, project_id)
    root = (config.codex_root if tool == "codex" else config.claude_root).resolve()
    # Discovery verifies the cwd of each log under the configured shared root.
    return [_configured_candidate(project, root, tool, root.is_dir())]


def preview_sources(discovery, config, path):
    project = project_directory(path)
    codex = config.codex_root.absolute()
    try:
        codex = codex.resolve()
        codex_exists = codex.is_dir()
    except (OSError, RuntimeError):
        codex_exists = False
    sources = [_configured_candidate(project, codex, "codex", codex_exists)]
    try:
        cursor = _cursor_candidates(project, config.cursor_root)
    except (OSError, RuntimeError):
        cursor = []
    store = discovery.store
    with store.lock:
        mapping = store.db.execute("SELECT project_id FROM paths WHERE path=?", (canonical(path),)).fetchone()
        project_id = mapping[0] if mapping else None
        sources.extend(_cursor_previews(discovery, cursor, project, project_id))
    try:
        sources.append(_claude_candidate(discovery, config.claude_root, project))
    except (OSError, RuntimeError):
        pass  # An unavailable Claude profile does not prevent previewing other tools.
    return {"project_path": str(project), "sources": sources}
