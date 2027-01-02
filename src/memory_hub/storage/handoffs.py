"""Local handoff records and project-scoped excerpts from linked topics."""

import json
from uuid import uuid4

from ..common import utcnow
from ..models import CAPTURE_TOOLS
from .cursors import pack, unpack
from .sanitize import sanitize

_STATUSES = ("open", "accepted", "done")
_NEXT_STATUS = {"open": "accepted", "accepted": "done"}
_METADATA = (
    "id,project_id,topic_id,from_tool,to_tool,title,source_session_id,status,created_at,updated_at"
)


def _text(value, name, limit, *, required=False):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{name} must be text of at most {limit} characters")
    result = sanitize(value).strip()
    if required and not result:
        raise ValueError(f"{name} cannot be empty")
    return result


def _entries(values, name, max_items, max_chars):
    if not isinstance(values, list) or len(values) > max_items:
        raise ValueError(f"{name} must be a list of at most {max_items} entries")
    return [_text(entry, name, max_chars, required=True) for entry in values]


class Handoffs:
    def __init__(self, store):
        self.store = store

    def create(self, project_id, title, summary, next_steps, files, to_tool,
               topic_id=None, source_session_id=None, *, from_tool=None,
               constraints=None, acceptance_criteria=None, verified_facts=None,
               hypotheses=None, decisions=None, failed_attempts=None, unknowns=None,
               chained_from_handoff_id=None, git_head=None, workspace_digest=None,
               allowed_tools=None):
        title = _text(title, "title", 200, required=True)
        summary = _text(summary, "summary", 8000)
        next_steps = _entries(next_steps, "next_steps", 20, 1000)
        files = _entries(files, "files", 100, 512)
        valid_tools = set(allowed_tools) | set(CAPTURE_TOOLS) if allowed_tools is not None else set(CAPTURE_TOOLS)
        if to_tool not in valid_tools:
            raise ValueError(f"to_tool must be one of {sorted(valid_tools)}")
        if from_tool is not None and from_tool not in valid_tools:
            raise ValueError(f"from_tool must be one of {sorted(valid_tools)}")
        with self.store.transaction():
            self.store.projects.require(project_id)
            if topic_id is not None:
                self.store.topics.require(project_id, topic_id)
            if source_session_id is not None:
                source = self.store.db.execute(
                    "SELECT s.tool FROM sessions s WHERE s.id=? AND EXISTS("
                    "SELECT 1 FROM messages m WHERE m.session_id=s.id AND m.project_id=?)",
                    (source_session_id, project_id),
                ).fetchone()
                if source is None:
                    raise ValueError("source session not found in this project")
                if from_tool is not None and from_tool != source["tool"]:
                    raise ValueError("source tool does not match the source session")
                from_tool = source["tool"]
            handoff_id, now = str(uuid4()), utcnow()
            self.store.db.execute(
                "INSERT INTO handoffs(id,project_id,topic_id,from_tool,to_tool,title,summary,next_steps,files,"
                "source_session_id,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (handoff_id, project_id, topic_id, from_tool or "unknown", to_tool, title, summary,
                 json.dumps(next_steps, ensure_ascii=False), json.dumps(files, ensure_ascii=False),
                 source_session_id, "open", now, now),
            )
            has_structured = self.store.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='structured_handoffs'"
            ).fetchone()
            if has_structured is not None:
                from ..modules.handoff.public import SqliteHandoffPort, build_default_structured_handoff

                structured = build_default_structured_handoff(
                    handoff_id=handoff_id,
                    project_id=project_id,
                    from_tool=from_tool or "unknown",
                    to_tool=to_tool,
                    title=title,
                    summary=summary,
                    next_steps=next_steps,
                    files=files,
                    source_session_id=source_session_id,
                    constraints=constraints,
                    acceptance_criteria=acceptance_criteria,
                    verified_facts=verified_facts,
                    hypotheses=hypotheses,
                    decisions=decisions,
                    failed_attempts=failed_attempts,
                    unknowns=unknowns,
                    chained_from_handoff_id=chained_from_handoff_id,
                    git_head=git_head,
                    workspace_digest=workspace_digest,
                )
                SqliteHandoffPort(self.store).save_structured_handoff(structured)
            return {"id": handoff_id, "project_id": project_id, "status": "open"}

    def list(self, project_id, status="open", *, limit=50, cursor=None):
        self.store.projects.require(project_id)
        if status is not None and status not in _STATUSES:
            raise ValueError("unsupported handoff status")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be 1-100")
        scope = f"handoffs:{project_id}:{status}"
        filters, args = ["project_id=?", "removed_at IS NULL"], [project_id]
        if status is not None:
            filters.append("status=?")
            args.append(status)
        if cursor:
            after = unpack(cursor, scope).get("after")
            if not isinstance(after, list) or len(after) != 2 or not all(isinstance(item, str) for item in after):
                raise ValueError("invalid handoff cursor")
            filters.append("(created_at,id)<(?,?)")
            args.extend(after)
        rows = self.store.db.execute(
            f"SELECT {_METADATA} FROM handoffs WHERE " + " AND ".join(filters)
            + " ORDER BY created_at DESC,id DESC LIMIT ?", [*args, limit + 1],
        ).fetchall()
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = pack({"scope": scope, "after": [last["created_at"], last["id"]]})
        return {"items": [dict(row) for row in rows[:limit]], "next_cursor": next_cursor}

    def _require(self, handoff_id, project_id=None, *, include_removed=False):
        row = self.store.db.execute(
            "SELECT h.* FROM handoffs h JOIN projects p ON p.id=h.project_id "
            "WHERE h.id=? AND p.enabled=1 AND (? IS NULL OR p.id=?)"
            + ("" if include_removed else " AND h.removed_at IS NULL"),
            (handoff_id, project_id, project_id),
        ).fetchone()
        if row is None:
            raise ValueError("handoff not found in an enabled project")
        return row

    def get(self, handoff_id, max_chars=12000, *, project_id=None, include_removed=False):
        if max_chars is not None and (type(max_chars) is not int or not 256 <= max_chars <= 12000):
            raise ValueError("max_chars must be 256-12000")
        result = dict(self._require(handoff_id, project_id, include_removed=include_removed))
        result.pop("removed_at")
        for key in ("next_steps", "files"):
            result[key] = json.loads(result[key])
        excerpts = self.store.db.execute(
            "SELECT m.id,m.session_id,m.role,m.timestamp,substr(m.text,1,512) AS text "
            "FROM topics t JOIN links l ON l.topic_id=t.id JOIN messages m ON m.id=l.message_id "
            "WHERE t.id=? AND t.project_id=? AND m.project_id=t.project_id "
            "AND t.state!='archived' AND t.merged_into IS NULL "
            "ORDER BY event_time(m.timestamp,m.collected_at) DESC,m.id LIMIT 5",
            (result["topic_id"], result["project_id"]),
        ).fetchall() if result["topic_id"] else []
        result["topic_excerpts"] = [dict(row) for row in excerpts]
        result["truncated"] = False
        if max_chars is not None:
            remaining = max_chars
            summary = result["summary"]
            result["summary"] = summary[:remaining]
            result["truncated"] = len(summary) > remaining
            remaining -= len(result["summary"])
            for key in ("next_steps", "files", "topic_excerpts"):
                for index, entry in enumerate(result[key]):
                    size = len(entry["text"] if key == "topic_excerpts" else entry)
                    if size > remaining:
                        result[key] = result[key][:index]
                        result["truncated"] = True
                        remaining = 0
                        break
                    remaining -= size
        return result

    def rename(self, project_id, handoff_id, title):
        title = _text(title, "title", 200, required=True)
        with self.store.transaction():
            self._require(handoff_id, project_id)
            self.store.db.execute(
                "UPDATE handoffs SET title=?,updated_at=? WHERE id=? AND title!=?",
                (title, utcnow(), handoff_id, title),
            )
        return {"id": handoff_id, "title": title}

    def remove(self, project_id, handoff_id):
        with self.store.transaction():
            self._require(handoff_id, project_id, include_removed=True)
            self.store.db.execute(
                "UPDATE handoffs SET removed_at=? WHERE id=? AND removed_at IS NULL", (utcnow(), handoff_id),
            )
        return {"id": handoff_id, "removed": True}

    def set_status(self, handoff_id, status, *, project_id=None, expected_status=None):
        if status not in _STATUSES:
            raise ValueError("unsupported handoff status")
        if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
            raise ValueError("project_id must be a nonempty string")
        if expected_status is not None:
            if project_id is None:
                raise ValueError("project_id is required for a guarded handoff update")
            if expected_status not in _STATUSES:
                raise ValueError("unsupported expected handoff status")
        with self.store.transaction():
            row = self._require(handoff_id, project_id)
            result = {"id": handoff_id, "status": row["status"], "updated_at": row["updated_at"]}
            if row["status"] == status:
                return result
            if expected_status is not None:
                if row["status"] != expected_status:
                    return {**result, "conflict": True}
                if _NEXT_STATUS.get(expected_status) != status:
                    raise ValueError("unsupported handoff status transition")
            updated = utcnow()
            self.store.db.execute(
                "UPDATE handoffs SET status=?,updated_at=? WHERE id=?", (status, updated, handoff_id),
            )
            return {"id": handoff_id, "status": status, "updated_at": updated}
