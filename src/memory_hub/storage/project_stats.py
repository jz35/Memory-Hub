"""Transactional project counters. Empty projects have no row."""
from ..retrieval.labels import meaningful_line


def register(db):
    db.create_function("is_turn", 1, lambda text: int(bool(meaningful_line(text))), deterministic=True)


def rebuild(db, project_id=None):
    """Caller holds the write transaction, including during migration."""
    where = "" if project_id is None else " WHERE m.project_id=?"
    args = () if project_id is None else (project_id,)
    db.execute("DELETE FROM project_stats" + where.replace("m.", ""), args)
    db.execute("""
        INSERT INTO project_stats
        SELECT m.project_id,count(*),count(DISTINCT m.session_id),
               sum(CASE WHEN m.role='user' AND s.kind='main' THEN is_turn(m.text) ELSE 0 END),
               max(m.seq),sum(m.revision)
        FROM messages m JOIN sessions s ON s.id=m.session_id
    """ + where + " GROUP BY m.project_id", args)


def install(db):
    register(db)
    db.execute("""CREATE TABLE IF NOT EXISTS project_stats(
        project_id TEXT PRIMARY KEY, messages INTEGER NOT NULL, conversations INTEGER NOT NULL,
        turns INTEGER NOT NULL, last_seq INTEGER NOT NULL, revisions INTEGER NOT NULL)""")
    rebuild(db)
    add = """
        INSERT INTO project_stats VALUES(NEW.project_id,1,
            NOT EXISTS(SELECT 1 FROM messages WHERE project_id=NEW.project_id
                       AND session_id=NEW.session_id AND seq<>NEW.seq),
            CASE WHEN NEW.role='user' AND (SELECT kind FROM sessions WHERE id=NEW.session_id)='main'
                 THEN is_turn(NEW.text) ELSE 0 END, NEW.seq, NEW.revision)
        ON CONFLICT(project_id) DO UPDATE SET messages=messages+1,
            conversations=conversations+excluded.conversations, turns=turns+excluded.turns,
            last_seq=max(last_seq,excluded.last_seq), revisions=revisions+excluded.revisions;
    """
    remove = """
        UPDATE project_stats SET messages=messages-1,
            conversations=conversations-NOT EXISTS(SELECT 1 FROM messages
                WHERE project_id=OLD.project_id AND session_id=OLD.session_id AND seq<>NEW_SEQ),
            turns=turns-CASE WHEN OLD.role='user' AND (SELECT kind FROM sessions WHERE id=OLD.session_id)='main'
                THEN is_turn(OLD.text) ELSE 0 END,
            last_seq=CASE WHEN last_seq=OLD.seq THEN coalesce((SELECT max(seq) FROM messages
                WHERE project_id=OLD.project_id AND seq<>NEW_SEQ),0) ELSE last_seq END,
            revisions=revisions-OLD.revision WHERE project_id=OLD.project_id;
        DELETE FROM project_stats WHERE project_id=OLD.project_id AND messages=0;
    """
    for event, body in (("insert", add), ("delete", remove.replace("NEW_SEQ", "OLD.seq")),
                        ("update", remove.replace("NEW_SEQ", "NEW.seq") + add)):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS project_stats_{event}
            AFTER {event} ON messages BEGIN {body} END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS project_stats_kind AFTER UPDATE OF kind ON sessions
        WHEN (OLD.kind='main')<>(NEW.kind='main') BEGIN
        UPDATE project_stats SET turns=turns+((NEW.kind='main')-(OLD.kind='main'))*(
            SELECT count(*) FROM messages WHERE project_id=project_stats.project_id
            AND session_id=NEW.id AND role='user' AND is_turn(text))
        WHERE project_id IN (SELECT project_id FROM messages WHERE session_id=NEW.id);
        END""")
