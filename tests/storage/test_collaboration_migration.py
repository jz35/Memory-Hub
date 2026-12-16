from contextlib import closing
import sqlite3

import pytest

from memory_hub.storage import migrations
from memory_hub.storage.store import HubStore


def legacy(path, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 14)
        with closing(HubStore(path)) as hub:
            p = hub.create_project("old", [str(path.parent)])
            h = hub.create_handoff(p, "Review", "", [], [], "codex")["id"]
            run, _ = hub.agent_runs.create(p, h, str(path.parent), "fixture")
            hub.add_message(p, "s", "codex", "1", "user", "history", source="fixture", position=0)
            return p, h, run["id"]


def schema(db):
    return db.execute(
        "SELECT name,sql FROM sqlite_master WHERE name LIKE 'collaboration_%' ORDER BY name"
    ).fetchall()


def test_upgrade_and_fresh_schema(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    p, h, run = legacy(path, monkeypatch)
    with closing(HubStore(path)) as hub, closing(HubStore(tmp_path / "fresh.db")) as fresh:
        assert hub.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
        assert schema(hub.db) and schema(hub.db) == schema(fresh.db)
        assert hub.get_handoff(h)["title"] == "Review"
        assert hub.agent_runs.get(p, run)["status"] == "queued"
        assert hub.read_conversation(p, "codex:s")["items"][0]["text"] == "history"
        assert hub.db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert hub.collaboration.policy(p) is None
    with closing(sqlite3.connect(next(tmp_path.glob("pre-v15-*.sqlite3")))) as db:
        assert not schema(db) and db.execute("PRAGMA user_version").fetchone()[0] == 14
    monkeypatch.setattr(migrations, "SCHEMA_VERSION", 14)
    with pytest.raises(ValueError, match="newer"):
        HubStore(path)


def test_rollback_v15(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    legacy(path, monkeypatch)

    def fail(db):
        migrations.v15_schema(db)
        raise RuntimeError("rollback")

    monkeypatch.setitem(migrations.MIGRATIONS, 15, fail)
    with pytest.raises(RuntimeError, match="rollback"):
        HubStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 14
        assert not schema(db)


def test_v16_upgrade_backup_and_rollback(tmp_path, monkeypatch):
    path = tmp_path / "v15.db"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 15)
        with closing(HubStore(path)) as hub:
            project = hub.create_project("existing", [])

    def fail(db):
        migrations.v16_schema(db)
        raise RuntimeError("rollback")

    with monkeypatch.context() as broken:
        broken.setitem(migrations.MIGRATIONS, 16, fail)
        with pytest.raises(RuntimeError, match="rollback"):
            HubStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 15
        assert "collaboration_journal" not in dict(schema(db))
    with closing(HubStore(path)) as hub:
        assert hub.projects.require(project)["name"] == "existing"
        assert "collaboration_journal" in dict(schema(hub.db))
    assert list(tmp_path.glob("pre-v16-*.sqlite3"))


def test_v17_upgrade_and_atomic_rollback(tmp_path, monkeypatch):
    path = tmp_path / "prior.db"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 16)
        with closing(HubStore(path)) as hub:
            p = hub.create_project("retained", [])

    def fail(db):
        migrations.v17_schema(db)
        raise RuntimeError("rollback")

    with monkeypatch.context() as broken:
        broken.setitem(migrations.MIGRATIONS, 17, fail)
        with pytest.raises(RuntimeError, match="rollback"):
            HubStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 16
        assert "collaboration_executions" not in dict(schema(db))
    with closing(HubStore(path)) as hub:
        assert hub.projects.require(p)["name"] == "retained"
        assert "collaboration_source_links" in dict(schema(hub.db))
    assert list(tmp_path.glob("pre-v17-*.sqlite3"))


def test_v18_upgrade_and_atomic_rollback(tmp_path, monkeypatch):
    path = tmp_path / "prior.db"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 17)
        with closing(HubStore(path)) as hub:
            p = hub.create_project("retained", [])

    def fail(db):
        migrations.v18_schema(db)
        raise RuntimeError("rollback")

    with monkeypatch.context() as broken:
        broken.setitem(migrations.MIGRATIONS, 18, fail)
        with pytest.raises(RuntimeError, match="rollback"):
            HubStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 17
        assert "collaboration_leads" not in dict(schema(db))
    with closing(HubStore(path)) as hub:
        assert hub.projects.require(p)["name"] == "retained"
        assert hub.collaboration.leads(p) == []
    assert list(tmp_path.glob("pre-v18-*.sqlite3"))


def test_v19_upgrade_and_atomic_rollback(tmp_path, monkeypatch):
    path = tmp_path / "prior.db"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 18)
        with closing(HubStore(path)) as hub:
            p = hub.create_project("retained", [])

    def fail(db):
        migrations.v19_schema(db)
        raise RuntimeError("rollback")

    with monkeypatch.context() as broken:
        broken.setitem(migrations.MIGRATIONS, 19, fail)
        with pytest.raises(RuntimeError, match="rollback"):
            HubStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 18
        assert "collaboration_review_jobs" not in dict(schema(db))
    with closing(HubStore(path)) as hub:
        assert hub.projects.require(p)["name"] == "retained"
        assert "collaboration_review_jobs" in dict(schema(hub.db))
    assert list(tmp_path.glob("pre-v19-*.sqlite3"))
