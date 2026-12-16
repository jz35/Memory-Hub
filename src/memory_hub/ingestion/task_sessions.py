"""Resolve exact local worker sessions without registering the managed root."""

from pathlib import Path
from ..common import canonical


def resolve_task_session(store, tool, native, cwd, path=None):
    if not cwd or not native:
        return None
    with store.lock:
        row = store.db.execute(
            """WITH bindings AS (
              SELECT task_id,workspace_id,native_id FROM collaboration_session_bindings WHERE tool=? AND native_id=?
              UNION SELECT a.task_id,e.workspace_id,e.native_id FROM collaboration_executions e
              JOIN collaboration_attempts a ON a.id=e.attempt_id WHERE e.runner=? AND e.native_id=?)
            SELECT b.task_id,t.project_id,w.path,p.enabled,b.native_id
            FROM bindings b JOIN collaboration_tasks t ON t.id=b.task_id
            JOIN collaboration_workspaces w ON w.id=b.workspace_id AND w.task_id=b.task_id
            JOIN projects p ON p.id=t.project_id """,
            (tool, native, tool, native),
        ).fetchone()
        if not row or canonical(row["path"]) != canonical(cwd):
            return None
        if path and tool == "claude" and Path(path).name != native + ".jsonl":
            return None
        return dict(row)


def route(store, source, context, path):
    cwd = context.get("cwd")
    match = store.projects.match_path(cwd) if cwd else None
    binding = resolve_task_session(store, source.tool, context.get("session"), cwd, path)
    if binding:
        if not binding["enabled"] or (match and match["project_id"] != binding["project_id"]):
            raise ValueError("managed session project conflict")
        return binding["project_id"], binding, True
    if (
        cwd
        and store.db.execute("SELECT 1 FROM collaboration_workspaces WHERE path=?", (str(cwd),)).fetchone()
    ):
        # The CLI may have created the log just before the init callback.
        raise ValueError("unbound managed session")
    if match and not match["enabled"]:
        return None, None, False
    return (match["project_id"] if match else None) if cwd else source.project_id, None, True


def link_source_event(store, binding, native, mid):
    task = binding["task_id"]
    sid = binding["native_id"]
    store.db.execute(
        """INSERT OR IGNORE INTO collaboration_source_links
        SELECT ?,?,?,?,(SELECT e.seq FROM collaboration_events e
            JOIN collaboration_executions x ON x.attempt_id=e.attempt_id
            WHERE e.task_id=? AND e.source_key=? AND x.native_id=?
            AND e.kind IN ('assistant','tool_call','tool_result') ORDER BY e.seq LIMIT 1)""",
        (task, sid, native, mid, task, native, sid),
    )
    store.db.execute(
        """UPDATE collaboration_session_bindings SET hub_session_id=
        (SELECT session_id FROM messages WHERE id=?) WHERE task_id=? AND native_id=? AND hub_session_id IS NULL""",
        (mid, task, sid),
    )
