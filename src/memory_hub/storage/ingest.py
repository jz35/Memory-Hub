"""Collector checkpoints, unassigned holds and per-source diagnostics."""

import json

from ..common import utcnow
from .sanitize import sanitize
from .values import sanitize_value


class IngestState:
    def __init__(self, store):
        self.store = store

    def checkpoint(self, source_id):
        # Collector reads share this connection with UI queries whose SQLite
        # callbacks re-enter Python. Even reads must take the application lock
        # before SQLite can wait on its connection mutex while holding the GIL.
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT state FROM checkpoints WHERE source_id=?", (source_id,)
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def hold_unassigned(self, source_id, data):
        data = sanitize_value(data)
        self.store.db.execute(
            "INSERT OR REPLACE INTO unassigned VALUES(?,?,?)",
            (source_id, data["native_key"], json.dumps(data, ensure_ascii=False)),
        )

    def list_unassigned(self):
        return [
            dict(r)
            for r in self.store.db.execute(
                "SELECT source_id,count(*) AS count FROM unassigned GROUP BY source_id"
            )
        ]

    def assign_unassigned(self, project_id, source_id):
        self.store.projects.require(project_id)
        with self.store.transaction():
            rows = self.store.db.execute(
                "SELECT * FROM unassigned WHERE source_id=? LIMIT 1000", (source_id,)
            ).fetchall()
            for row in rows:
                data = json.loads(row["payload"])
                mid = self.store.add_message(project_id, **data)
                if mid:
                    self.store.assign_topic(project_id, mid)
                self.store.db.execute(
                    "DELETE FROM unassigned WHERE source_id=? AND native_key=?",
                    (source_id, row["native_key"]),
                )
        return {"assigned": len(rows), "remaining": self.list_unassigned()}

    def save_checkpoint(self, source_id, state):
        self.store.db.execute(
            "INSERT OR REPLACE INTO checkpoints VALUES(?,?)", (source_id, json.dumps(state))
        )

    def diagnostic(self, source_id, status, detail="", **metadata):
        with self.store.transaction():
            self.store.db.execute(
                "INSERT OR REPLACE INTO diagnostics(source_id,status,detail,updated_at,metadata) VALUES(?,?,?,?,?)",
                (source_id, status, sanitize(detail[:500]), utcnow(), json.dumps(metadata, ensure_ascii=False)),
            )

    def clear_diagnostic(self, source_id, *, detail=None):
        where = " WHERE source_id=? AND (? IS NULL OR detail=?)"
        args = (source_id, detail, detail)
        with self.store.lock:
            if self.store.db.execute("SELECT 1 FROM diagnostics" + where, args).fetchone():
                with self.store.transaction():
                    self.store.db.execute("DELETE FROM diagnostics" + where, args)
