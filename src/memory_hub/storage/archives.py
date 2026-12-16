"""Project and project-scoped conversation archive state."""


CONVERSATION_GROUP = "coalesce(parent.id,s.id)"


def parent_conversation_join(*, snapshot=False):
    """With messages m and sessions s, resolve a main conversation in this project."""
    return (
        " LEFT JOIN sessions parent ON parent.id=s.parent_session_id AND parent.kind='main' AND s.kind!='main' "
        "AND EXISTS(SELECT 1 FROM messages pm WHERE pm.project_id=m.project_id AND pm.session_id=parent.id"
        + (" AND pm.seq<=?" if snapshot else "") + ") "
    )


class Archives:
    def __init__(self, store):
        self.store = store

    def get(self, project_id, session_id=""):
        return self.store.db.execute(
            "SELECT * FROM archive_states WHERE project_id=? AND session_id=?",
            (project_id, session_id),
        ).fetchone()

    def version(self, project_id):
        return self.store.db.execute(
            "SELECT coalesce(max(update_seq),0) FROM archive_states WHERE project_id=?",
            (project_id,),
        ).fetchone()[0]

    def conversation_archived(self, project_id, session_id):
        row = self.store.db.execute(
            "SELECT a.archived FROM messages m JOIN sessions s ON s.id=m.session_id"
            + parent_conversation_join()
            + "JOIN archive_states a ON a.project_id=m.project_id "
            f"AND a.session_id={CONVERSATION_GROUP} WHERE m.project_id=? AND m.session_id=? LIMIT 1",
            (project_id, session_id),
        ).fetchone()
        return bool(row and row["archived"])

    def set(self, project_id, archived, *, session_id=None):
        if type(archived) is not bool:
            raise ValueError("archived must be a boolean")
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise ValueError("invalid conversation ID")
        with self.store.transaction():
            db = self.store.db
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ValueError("project not found")
            if session_id is not None and not db.execute(
                "SELECT 1 FROM messages WHERE project_id=? AND session_id=? LIMIT 1",
                (project_id, session_id),
            ).fetchone():
                raise ValueError("conversation not found in this project")
            session_id = session_id or ""
            current = self.get(project_id, session_id)
            if bool(current and current["archived"]) != archived:
                revision = current["revision"] + 1 if current else 1
                self.apply(project_id, session_id, archived, revision, self.store.local_device_id)
                self.store.sync_store.capture_archive(self.get(project_id, session_id))
            return {"archived": archived}

    def apply(self, project_id, session_id, archived, revision, device_id):
        """Apply a newer state under the caller's transaction."""
        current = self.get(project_id, session_id)
        if current and (revision, device_id) <= (current["revision"], current["device_id"]):
            return
        self.store.db.execute(
            "INSERT INTO archive_states VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(project_id,session_id) DO UPDATE SET archived=excluded.archived,"
            "revision=excluded.revision,device_id=excluded.device_id,update_seq=excluded.update_seq",
            (project_id, session_id, archived, revision, device_id, self.version(project_id) + 1),
        )
