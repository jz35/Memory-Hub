from contextlib import closing

import pytest

from memory_hub.retrieval.web_queries import project_state
from memory_hub.storage import migrations
from memory_hub.storage.project_stats import rebuild
from memory_hub.storage.store import HubStore


def test_stats_upgrade_mutations_and_rebuild(tmp_path, monkeypatch):
    path = tmp_path / "stats.db"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 19)
        with closing(HubStore(path)) as hub:
            a, b = [hub.create_project(n, [str(tmp_path / n)]) for n in ("a", "b")]
            for i, (session, text) in enumerate([("s", "hello"), ("s", "world"), ("t", " ")], 1):
                hub.add_message(a, session, "codex", str(i), "user", text, source="test", position=i)

    with closing(HubStore(path)) as hub:
        def check(expected):
            rows = project_state(hub, tmp_path)
            assert [(r["messages"], r["conversations"], r["turns"]) for r in rows] == expected
            sql = "SELECT * FROM project_stats ORDER BY project_id"
            before = hub.db.execute(sql).fetchall()
            with hub.transaction():
                rebuild(hub.db, a)
                rebuild(hub.db)
            assert before == hub.db.execute(sql).fetchall()

        empty = (0, 0, 0)
        check([(3, 2, 2), empty])
        with pytest.raises(RuntimeError), hub.transaction():
            hub.db.execute("DELETE FROM messages")
            assert not hub.db.execute("SELECT * FROM project_stats").fetchall()
            raise RuntimeError
        check([(3, 2, 2), empty])
        hub.db.execute("UPDATE messages SET revision=2,text='updated' WHERE seq=3")
        check([(3, 2, 3), empty])
        hub.db.execute("UPDATE messages SET project_id=? WHERE seq=2", (b,))
        check([(2, 2, 2), (1, 1, 1)])
        hub.db.execute("UPDATE sessions SET kind='subagent' WHERE id='codex:s'")
        check([(2, 2, 1), (1, 1, 0)])
        hub.db.execute("DELETE FROM messages WHERE seq>=2")
        check([(1, 1, 0), empty])
