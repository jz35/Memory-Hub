"""Status, backup and project export."""

import json
from pathlib import Path
import sqlite3


class Maintenance:
    def __init__(self, store):
        self.store = store

    def status(self, *, include_projects=True):
        sources = []
        for row in self.store.db.execute("SELECT * FROM diagnostics ORDER BY source_id"):
            source = dict(row)
            metadata = json.loads(source.pop("metadata"))
            sources.append({**metadata, **source})
        return {
            **({"projects": self.store.list_projects()} if include_projects else {}),
            "unassigned": self.store.db.execute("SELECT count(*) FROM unassigned").fetchone()[0],
            "unassigned_sources": self.store.list_unassigned(),
            "messages": self.store.db.execute("SELECT count(*) FROM messages").fetchone()[0],
            "sources": sources,
        }

    def backup(self, target):
        target = Path(target)
        if target.resolve() == self.store.path.resolve() or target.exists():
            raise ValueError("backup target must be a new file")
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.store.lock, sqlite3.connect(target) as output:
            self.store.db.backup(output)

    def export(self, project_id):
        self.store.projects.require(project_id)
        return {
            "project": dict(self.store.projects.require(project_id)),
            "topics": self.store.list_topics(project_id),
            "messages": [
                {**dict(r), "evidence": json.loads(r["evidence"])}
                for r in self.store.db.execute(
                    "SELECT * FROM messages WHERE project_id=? ORDER BY seq", (project_id,)
                )
            ],
        }
