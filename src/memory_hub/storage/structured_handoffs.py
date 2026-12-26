"""Schema v23 structured handoff records bound to existing handoffs and projects."""


def install(db):
    """Create v23 structured_handoffs table and index transactionally."""
    statements = (
        """CREATE TABLE IF NOT EXISTS structured_handoffs(
            handoff_id TEXT PRIMARY KEY REFERENCES handoffs(id) ON DELETE CASCADE,
            project_id TEXT NOT NULL REFERENCES projects(id),
            schema_version INTEGER NOT NULL DEFAULT 1,
            payload_json TEXT NOT NULL,
            task_id TEXT,
            task_version INTEGER,
            git_head TEXT,
            workspace_digest TEXT NOT NULL,
            chained_from_handoff_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS structured_handoffs_project
           ON structured_handoffs(project_id, updated_at DESC, handoff_id DESC)""",
    )
    for stmt in statements:
        db.execute(stmt)
