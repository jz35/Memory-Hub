"""Status, backup and project export."""

import json
from pathlib import Path
import sqlite3


class Maintenance:
    def __init__(self, store):
        self.store = store

    def diagnostic_page(self, project_id, offset, limit, issues_only):
        if offset < 0 or not 1 <= limit <= 50:
            raise ValueError("invalid diagnostic page")
        clauses = []
        args = []
        if issues_only:
            clauses.append("status IN ('error','warning','unavailable','quarantined')")
        if project_id:
            clauses.append("EXISTS (SELECT 1 FROM json_each(metadata,'$.project_ids') WHERE value=?)")
            args.append(project_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.store.db.execute(
            "SELECT * FROM diagnostics" + where + " ORDER BY source_id LIMIT ? OFFSET ?",
            (*args, limit + 1, offset),
        ).fetchall()
        return {"sources": self._diagnostics(rows[:limit]), "has_more": len(rows) > limit}

    @staticmethod
    def _diagnostics(rows):
        sources = []
        for row in rows:
            source = dict(row)
            metadata = json.loads(source.pop("metadata"))
            sources.append({**metadata, **source})
        return sources

    def status(self, *, include_projects=True, summary=False):
        if summary:
            sources = self._diagnostics(self.store.db.execute(
                "SELECT * FROM diagnostics WHERE source_id LIKE 'discovery:%' "
                "AND status IN ('error','warning','unavailable','quarantined') ORDER BY source_id"))
        else:
            sources = self._diagnostics(self.store.db.execute("SELECT * FROM diagnostics ORDER BY source_id"))
        return {
            "source_counts": dict(self.store.db.execute("SELECT status,count(*) FROM diagnostics GROUP BY status")),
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
