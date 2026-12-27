"""Project identity, path mapping and pause state."""

from pathlib import Path
from uuid import uuid4

from ..common import canonical, utcnow
from .sanitize import sanitize


class Projects:
    def __init__(self, store):
        self.store = store

    def require(self, project_id):
        row = self.store.db.execute(
            "SELECT * FROM projects WHERE id=? AND enabled=1", (project_id,)
        ).fetchone()
        if row is None:
            raise ValueError("project not found or paused; use list_projects")
        return row

    def create(self, name, paths):
        if not name.strip():
            raise ValueError("project name is required")
        pid = str(uuid4())
        with self.store.transaction():
            self.store.db.execute("INSERT INTO projects(id,name) VALUES(?,?)", (pid, name.strip()))
            self.store.clear_tx_cache()
            for path in paths:
                self.map_path(pid, path)
        return pid

    def map_path(self, project_id, path):
        self.require(project_id)
        path = canonical(path)
        with self.store.transaction():
            row = self.store.db.execute("SELECT project_id FROM paths WHERE path=?", (path,)).fetchone()
            if row and row[0] != project_id:
                raise ValueError("path already belongs to another project")
            self.store.db.execute("INSERT OR IGNORE INTO paths VALUES(?,?)", (path, project_id))
            self.store.clear_tx_cache()

    def mapped_paths(self, project_id):
        """Paths in registration order, with the first mapping as the primary directory."""
        return [row[0] for row in self.store.db.execute(
            "SELECT path FROM paths WHERE project_id=? ORDER BY rowid", (project_id,)
        )]

    def match_path(self, path):
        """Return the most specific registered project, including paused projects."""
        if not path:
            return None
        tx = self.store.tx_cache
        if tx is not None:
            canon_cache = tx.setdefault("canonical", {})
            key = canon_cache.get(path)
            if key is None:
                key = canonical(path)
                canon_cache[path] = key
            rows = tx.get("project_paths")
            if rows is None:
                rows = self.store.db.execute(
                    "SELECT p.path,p.project_id,r.enabled FROM paths p JOIN projects r ON r.id=p.project_id "
                    "ORDER BY length(p.path) DESC"
                ).fetchall()
                tx["project_paths"] = rows
        else:
            key = canonical(path)
            rows = self.store.db.execute(
                "SELECT p.path,p.project_id,r.enabled FROM paths p JOIN projects r ON r.id=p.project_id "
                "ORDER BY length(p.path) DESC"
            ).fetchall()
        return next((row for row in rows if key == row["path"] or key.startswith(row["path"] + "/")), None)

    def resolve(self, path, include_paused=False):
        match = self.match_path(path)
        if match is None or not (match["enabled"] or include_paused):
            return None
        return match["project_id"]

    def for_path(self, path):
        if not isinstance(path, str) or len(path) > 4096:
            raise ValueError("path must be a string of at most 4096 characters")
        pid = self.resolve(path)
        if not pid:
            return {"project_id": None,
                    "note": "directory is not inside an enabled Memory Hub project; do not guess another"}
        row = self.require(pid)
        paths = [r[0] for r in self.store.db.execute(
            "SELECT path FROM paths WHERE project_id=? ORDER BY path", (pid,)
        )]
        return {"project_id": pid, "name": row["name"], "paths": paths}

    def list(self):
        with self.store.lock:
            return [dict(r) for r in self.store.db.execute("SELECT id,name,enabled FROM projects ORDER BY name,id")]

    def rename(self, project_id, name):
        if not isinstance(name, str) or len(name) > 200:
            raise ValueError("project name must be text of at most 200 characters")
        name = sanitize(name).strip()
        if not name:
            raise ValueError("project name is required")
        with self.store.transaction():
            if not self.store.db.execute("UPDATE projects SET name=? WHERE id=?", (name, project_id)).rowcount:
                raise ValueError("project not found")
        return name

    def pin(self, project_id, pinned):
        if type(pinned) is not bool:
            raise ValueError("pinned must be a boolean")
        with self.store.transaction():
            update = self.store.db.execute(
                "UPDATE projects SET pinned_at=CASE WHEN ? THEN coalesce(pinned_at,?) END WHERE id=?",
                (pinned, utcnow(), project_id),
            )
            if not update.rowcount:
                raise ValueError("project not found")
        return pinned

    def pause(self, project_id, paused=True):
        with self.store.transaction():
            if not self.store.db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ValueError("project not found")
            if paused:
                self.store.collaboration.stop_project(project_id, "project_paused")
            self.store.db.execute("UPDATE projects SET enabled=? WHERE id=?", (not paused, project_id))
            self.store.clear_tx_cache()

    def open_or_create(self, path, name):
        # Match the selected directory exactly: a child can be its own project.
        with self.store.transaction():
            existing = self.store.db.execute(
                "SELECT project_id FROM paths WHERE path=?", (canonical(path),)
            ).fetchone()
            if existing:
                return {"id": existing[0], "created": False}
            if not isinstance(name, str):
                raise ValueError("项目名称必须为文字")
            name = name.strip() or Path(path).resolve().name or str(Path(path).resolve())
            return {"id": self.create(name, [path]), "created": True}
