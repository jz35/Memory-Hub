"""Local execution records and atomic state transitions for handoff attempts."""

import json
from uuid import uuid4

from ..common import utcnow


ACTIVE = ("queued", "running")
RETRYABLE = ("failed", "timed_out", "cancelled", "interrupted")


class AgentRuns:
    def __init__(self, store):
        self.store = store

    def get(self, project_id, run_id):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT r.* FROM agent_runs r JOIN projects p ON p.id=r.project_id"
                " WHERE p.enabled=1 AND r.project_id=? AND r.id=?", (project_id, run_id),
            ).fetchone()
        if row is None:
            raise ValueError("execution not found in this enabled project")
        result = dict(row)
        result["cancel_requested"] = bool(result["cancel_requested"])
        result["result"] = json.loads(result["result"]) if result["result"] else None
        return result

    def list(self, project_id, handoff_id):
        with self.store.lock:
            self.store.handoffs._require(handoff_id, project_id)
            rows = self.store.db.execute(
                "SELECT id FROM agent_runs WHERE project_id=? AND handoff_id=?"
                " ORDER BY created_at DESC,id DESC LIMIT 30", (project_id, handoff_id),
            ).fetchall()
            return [self.get(project_id, row["id"]) for row in rows]

    def create(self, project_id, handoff_id, project_path, request_id, retry_of=None):
        if not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= 128:
            raise ValueError("request_id must contain 1 to 128 characters")
        request_id = request_id.strip()
        with self.store.transaction():
            handoff = self.store.handoffs._require(handoff_id, project_id)
            row = self.store.db.execute(
                "SELECT * FROM agent_runs WHERE project_id=? AND request_id=?", (project_id, request_id),
            ).fetchone()
            if row:
                if (row["handoff_id"], row["project_path"], row["retry_of"]) != (handoff_id, project_path, retry_of):
                    raise ValueError("request_id is already in use for a different execution")
                return self.get(project_id, row["id"]), False
            if retry_of:
                original = self.get(project_id, retry_of)
                if original["handoff_id"] != handoff_id or original["status"] not in RETRYABLE:
                    raise ValueError("only failed, timed-out, cancelled or interrupted attempts can be retried")
            run_id = str(uuid4())
            self.store.db.execute(
                "INSERT INTO agent_runs(id,handoff_id,project_id,request_id,target,project_path,retry_of,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,'queued',?)",
                (run_id, handoff_id, project_id, request_id, handoff["to_tool"], project_path, retry_of, utcnow()),
            )
            return self.get(project_id, run_id), True

    def claim(self, run_id):
        with self.store.transaction():
            return self.store.db.execute(
                "UPDATE agent_runs SET status='running',started_at=? WHERE id=? AND status='queued'",
                (utcnow(), run_id),
            ).rowcount == 1

    def record_snapshot(self, run_id, snapshot_id):
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE agent_runs SET snapshot_id=? WHERE id=? AND status='running'", (snapshot_id, run_id),
            )

    def cancel(self, project_id, run_id):
        with self.store.transaction():
            self.get(project_id, run_id)
            self.store.db.execute(
                "UPDATE agent_runs SET cancel_requested=1,"
                " finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END,"
                " status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END"
                " WHERE id=? AND status IN ('queued','running')", (utcnow(), run_id),
            )
            return self.get(project_id, run_id)

    def finish(self, run_id, status, *, result=None, error=None, accept_handoff=False):
        with self.store.transaction():
            finished = utcnow()
            row = self.store.db.execute(
                "UPDATE agent_runs SET status=CASE WHEN cancel_requested THEN 'cancelled' ELSE ? END,"
                " result=CASE WHEN cancel_requested THEN NULL ELSE ? END,"
                " error=CASE WHEN cancel_requested THEN NULL ELSE ? END, finished_at=?"
                " WHERE id=? AND status='running' RETURNING status,handoff_id",
                (status, json.dumps(result, ensure_ascii=False) if result else None, error, finished, run_id),
            ).fetchone()
            if row and row["status"] == "succeeded" and accept_handoff:
                self.store.db.execute(
                    "UPDATE handoffs SET status='accepted',updated_at=? "
                    "WHERE id=? AND status='open' AND removed_at IS NULL", (finished, row["handoff_id"]),
                )
            return row is not None

    def interrupt_unfinished(self):
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE agent_runs SET status='interrupted',finished_at=?,"
                " error='Memory Hub stopped before the attempt finished' WHERE status IN ('queued','running')",
                (utcnow(),),
            )
