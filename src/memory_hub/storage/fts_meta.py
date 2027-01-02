"""Compact FTS5 companion metadata table for fast project-scoped search joins."""

ROLE_CODES = {"user": 0, "assistant": 1, "tool": 2}


def install(db):
    """Create and backfill fts_meta purely in SQL without retokenizing message_fts."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS fts_meta(
            fts_rowid INTEGER PRIMARY KEY,
            msg_seq INTEGER NOT NULL,
            project_rowid INTEGER NOT NULL,
            session_rowid INTEGER NOT NULL,
            role_code INTEGER NOT NULL,
            event_ts REAL NOT NULL
        )"""
    )
    db.execute(
        """INSERT OR REPLACE INTO fts_meta(
            fts_rowid, msg_seq, project_rowid, session_rowid, role_code, event_ts
        )
        SELECT mc.fts_rowid, m.seq, p.rowid, s.rowid,
               CASE m.role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 ELSE 2 END,
               event_time(m.timestamp, m.collected_at)
        FROM message_chunks mc
        JOIN messages m ON m.id = mc.message_id
        JOIN projects p ON p.id = m.project_id
        JOIN sessions s ON s.id = m.session_id"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS fts_meta_chunk_delete
        AFTER DELETE ON message_chunks BEGIN
            DELETE FROM fts_meta WHERE fts_rowid = OLD.fts_rowid;
        END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS fts_meta_msg_update
        AFTER UPDATE OF timestamp, collected_at, project_id, session_id, role ON messages BEGIN
            UPDATE fts_meta
            SET project_rowid = (SELECT rowid FROM projects WHERE id = NEW.project_id),
                session_rowid = (SELECT rowid FROM sessions WHERE id = NEW.session_id),
                role_code = CASE NEW.role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 ELSE 2 END,
                event_ts = event_time(NEW.timestamp, NEW.collected_at)
            WHERE fts_rowid IN (SELECT fts_rowid FROM message_chunks WHERE message_id = NEW.id);
        END"""
    )
