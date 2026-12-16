"""Message bodies, revisions, FTS rows and deletion, in one transaction."""

import hashlib
import json

from ..common import utcnow
from ..retrieval.labels import session_title
from ..retrieval.text import tokens
from .sanitize import sanitize
from .values import sanitize_value


class Messages:
    def __init__(self, store):
        self.store = store

    def add(
        self,
        project_id,
        session,
        tool,
        native_key,
        role,
        text,
        *,
        source,
        position,
        timestamp="",
        evidence=None,
        _sync_import=False,
    ):
        self.store.projects.require(project_id)
        if role not in ("user", "assistant", "tool"):
            raise ValueError("unsupported role")
        sid = f"{tool}:{session}"
        mid = hashlib.sha256(f"{sid}\0{native_key}".encode()).hexdigest()[:32]
        text = sanitize(text)
        evidence = sanitize_value(evidence or {})
        encoded = json.dumps(evidence, ensure_ascii=False)
        with self.store.transaction():
            if self.store.db.execute(
                "SELECT 1 FROM exclusions WHERE session_id=? AND native_key=?", (sid, native_key)
            ).fetchone():
                return None
            self.store.db.execute(
                "INSERT OR IGNORE INTO sessions(id,tool,source_session_id) VALUES(?,?,?)",
                (sid, tool, session),
            )
            old = self.store.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not _sync_import:
                owner = self.store.db.execute(
                    "SELECT device_id FROM sync_sessions WHERE local_id=?", (sid,)
                ).fetchone()
                if owner:
                    if owner[0] != self.store.local_device_id:
                        raise ValueError("remote session is read-only")
            if old:
                if old["project_id"] != project_id:
                    raise ValueError("message changed project; explicitly remap it instead")
                if old["text"] == text and old["evidence"] == encoded:
                    return mid
                self.store.db.execute(
                    "INSERT INTO revisions VALUES(?,?,?,?,?)",
                    (mid, old["revision"], old["text"], old["evidence"], utcnow()),
                )
                self.store.db.execute(
                    "UPDATE messages SET text=?,evidence=?,revision=revision+1,collected_at=? WHERE id=?",
                    (text, encoded, utcnow(), mid),
                )
                self.delete_fts(mid)
            else:
                self.store.db.execute(
                    "INSERT INTO messages(id,project_id,session_id,native_key,role,text,timestamp,"
                    "collected_at,source,position,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        mid,
                        project_id,
                        sid,
                        native_key,
                        role,
                        text,
                        timestamp or utcnow(),
                        utcnow(),
                        str(source),
                        position,
                        encoded,
                    ),
                )
            self.index(mid, text)
            self.refresh_title(sid, new_role=None if old else role, project_id=project_id)
            if not _sync_import and self.store.db.execute(
                "SELECT 1 FROM sync_projects WHERE local_id=?", (project_id,)
            ).fetchone():
                self.store.sync_store.capture(mid)
        return mid

    def note_session(self, tool, session, *, kind="main", parent_session="", agent_label=""):
        """Record Codex parent and kind. A later main record does not erase a known child or guardian."""
        if tool not in ("codex", "cursor"):
            raise ValueError("unsupported tool")
        if kind not in ("main", "subagent", "guardian"):
            raise ValueError("unsupported session kind")
        if not session:
            raise ValueError("session id is required")
        sid = f"{tool}:{session}"
        parent = f"{tool}:{parent_session}" if parent_session else None
        if parent == sid:
            parent = None
        label = agent_label.strip()[:200]
        with self.store.transaction():
            self.store.db.execute(
                "INSERT OR IGNORE INTO sessions(id,tool,source_session_id) VALUES(?,?,?)",
                (sid, tool, session),
            )
            current = self.store.db.execute(
                "SELECT kind,parent_session_id,agent_label FROM sessions WHERE id=?", (sid,)
            ).fetchone()
            next_kind = current["kind"] if kind == "main" and current["kind"] in ("subagent", "guardian") else kind
            next_parent = parent or current["parent_session_id"]
            next_label = label or current["agent_label"]
            if (next_kind, next_parent, next_label) == (
                current["kind"], current["parent_session_id"], current["agent_label"]
            ):
                return sid
            self.store.db.execute(
                "UPDATE sessions SET kind=?,parent_session_id=?,agent_label=? WHERE id=?",
                (next_kind, next_parent, next_label, sid),
            )
            if (next_kind, next_label) != (current["kind"], current["agent_label"]):
                self.refresh_title(sid)
        return sid

    def refresh_title(self, sid, *, new_role=None, project_id=None):
        """Refresh a session title inside the caller's write transaction."""
        session = self.store.db.execute(
            "SELECT title_source,kind,agent_label FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        if project_id is None:
            projects = self.store.db.execute(
                "SELECT DISTINCT project_id FROM messages WHERE session_id=? LIMIT 2", (sid,)
            ).fetchall()
            project_id = projects[0][0] if projects else None
            shared = len(projects) > 1
        else:
            shared = self.store.db.execute(
                "SELECT 1 FROM messages WHERE session_id=? AND project_id!=? LIMIT 1", (sid, project_id)
            ).fetchone()
        source = session["title_source"]
        if shared or project_id is None:
            if source:
                self.store.db.execute("UPDATE sessions SET title='',title_source='' WHERE id=?", (sid,))
            return source if not shared else ""
        if source == "manual":
            return source
        if new_role and (source == "user" or (
            new_role != "user" and source in ("subagent", "resume")
        ) or (new_role == "tool" and source == "assistant")):
            return source
        rows = self.store.db.execute(
            "SELECT role,CASE WHEN role='tool' THEN '' ELSE text END,"
            "json_extract(evidence,'$.call_id') FROM messages WHERE project_id=? AND session_id=? ORDER BY seq",
            (project_id, sid),
        )
        title, source = session_title(rows, kind=session["kind"], agent_label=session["agent_label"])
        self.store.db.execute("UPDATE sessions SET title=?,title_source=? WHERE id=?", (title, source, sid))
        return source

    def rename_session(self, project_id, sid, title):
        self.store.projects.require(project_id)
        if not isinstance(title, str):
            raise ValueError("session title must be text")
        title = " ".join(title.split())
        if not 1 <= len(title) <= 200:
            raise ValueError("session title must contain 1-200 characters")
        title = sanitize(title)
        with self.store.transaction():
            projects = self.store.db.execute(
                "SELECT DISTINCT project_id FROM messages WHERE session_id=? LIMIT 2", (sid,)
            ).fetchall()
            if not any(row[0] == project_id for row in projects):
                raise ValueError("session not found in this project")
            if len(projects) > 1:
                raise ValueError("sessions shared across projects cannot be renamed")
            self.store.db.execute(
                "UPDATE sessions SET title=?,title_source='manual' WHERE id=?", (title, sid)
            )

    def pin_session(self, project_id, session_id, pinned):
        if type(pinned) is not bool:
            raise ValueError("pinned must be a boolean")
        with self.store.transaction():
            version = self.store.projects.require(project_id)["pin_version"]
            if not self.store.db.execute(
                "SELECT 1 FROM sessions s WHERE s.id=? AND s.kind='main' AND EXISTS("
                "SELECT 1 FROM messages m WHERE m.project_id=? AND m.session_id=s.id)",
                (session_id, project_id),
            ).fetchone():
                raise ValueError("main conversation not found in this project")
            if pinned:
                update = self.store.db.execute(
                    "INSERT OR IGNORE INTO session_pins VALUES(?,?,?)", (project_id, session_id, version + 1),
                )
            else:
                update = self.store.db.execute(
                    "DELETE FROM session_pins WHERE project_id=? AND session_id=?", (project_id, session_id),
                )
            if update.rowcount:
                self.store.db.execute("UPDATE projects SET pin_version=? WHERE id=?", (version + 1, project_id))
        return pinned

    def delete_fts(self, message_id: str) -> None:
        with self.store.transaction():
            self.store.db.execute(
                "DELETE FROM message_fts WHERE rowid IN ("
                "SELECT fts_rowid FROM message_chunks WHERE message_id=?)",
                (message_id,),
            )
            self.store.db.execute("DELETE FROM message_chunks WHERE message_id=?", (message_id,))

    def index(self, message_id: str, text: str) -> None:
        with self.store.transaction():
            for chunk, start in enumerate(range(0, max(1, len(text)), 1024)):
                body = " ".join(tokens(text[max(0, start - 64):start + 1024]))
                row = self.store.db.execute(
                    "INSERT INTO message_fts VALUES(?,?,?)", (message_id, chunk, body)
                )
                self.store.db.execute(
                    "INSERT INTO message_chunks(fts_rowid,message_id,chunk) VALUES(?,?,?)",
                    (row.lastrowid, message_id, chunk),
                )

    def delete(self, project_id, message_ids, *, _sync_import=False):
        self.store.projects.require(project_id)
        with self.store.transaction():
            sessions = set()
            for mid in message_ids:
                row = self.store.db.execute(
                    "SELECT * FROM messages WHERE id=? AND project_id=?", (mid, project_id)
                ).fetchone()
                if not row:
                    raise ValueError("message not found in this project")
                if not _sync_import and self.store.db.execute(
                    "SELECT 1 FROM sync_projects WHERE local_id=?", (project_id,)
                ).fetchone():
                    self.store.sync_store.delete(row)
                self.store.db.execute(
                    "INSERT OR IGNORE INTO exclusions VALUES(?,?)", (row["session_id"], row["native_key"])
                )
                self.delete_fts(mid)
                self.store.db.execute("DELETE FROM revisions WHERE message_id=?", (mid,))
                self.store.db.execute("DELETE FROM sync_message_metadata WHERE local_id=?", (mid,))
                self.store.db.execute("DELETE FROM messages WHERE id=?", (mid,))
                sessions.add(row["session_id"])
            for sid in sessions:
                self.refresh_title(sid)

    def deletion_preview(self, project_id, message_ids):
        self.store.projects.require(project_id)
        result = {
            "messages": [],
            "warning": "deletes shared original messages, not just topic links",
        }
        for mid in message_ids:
            row = self.store.db.execute(
                "SELECT id,session_id FROM messages WHERE id=? AND project_id=?", (mid, project_id)
            ).fetchone()
            if not row:
                raise ValueError("message not found in this project")
            topics = [
                r[0]
                for r in self.store.db.execute("SELECT topic_id FROM links WHERE message_id=?", (mid,))
            ]
            result["messages"].append({**dict(row), "affected_topics": topics})
        return result
