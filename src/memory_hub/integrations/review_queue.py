"""Leased read-only review jobs. Worker execution and integration are never retried here."""

import math
import subprocess
import time
from uuid import uuid4

from .collaboration_policy import encode, require
from .review_evidence import fingerprint
from .process_control import process_identity

LEASE = 30
BACKOFF = (5, 15)


def claim(c, clock=time.time):
    with c.store.transaction():
        now = clock()
        row = c._sql(
            """
            SELECT t.project_id,t.id,t.attempt_id,t.review_state,j.phase,j.retries,j.fingerprint,j.spent,j.pid,j.created
            FROM collaboration_tasks t
            JOIN collaboration_projects p ON p.project_id=t.project_id
            JOIN collaboration_revisions r ON r.task_id=t.id AND r.revision=t.revision
            JOIN projects project ON project.id=t.project_id
            LEFT JOIN collaboration_review_jobs j ON j.attempt_id=t.attempt_id
            WHERE project.enabled AND p.revision=r.policy_revision
              AND json_extract(p.policy,'$.enabled')=1
              AND (json_extract(p.policy,'$.reviewer')='codex' OR
                   (json_extract(p.policy,'$.codex_auto_review')=1
                    AND json_extract(r.spec,'$.lead_ref.lead_tool')='codex'))
              AND t.state='active' AND t.execution_state='finished'
              AND t.wait_reason IS NULL AND NOT t.stop_requested AND NOT t.cancel_requested
              AND ((t.review_state='pending' AND (j.phase IS NULL OR
                    (j.phase='running' AND j.lease_until<=?) OR
                    (j.phase='retry' AND j.next_run<=?)))
                OR (t.review_state='approved' AND (t.readonly OR t.integration_state='applied_validated')))
            ORDER BY t.seq LIMIT 1""",
            now,
            now,
        ).fetchone()
        if not row:
            return None
        p, key = row["project_id"], row["id"]
        task = c.task_detail(p, key)
        if row["review_state"] == "approved":
            return task, None
        attempt = task["attempt_id"]
        identity = fingerprint(c, task)
        owner = uuid4().hex
        retries = row["retries"] or 0
        spent = row["spent"] or 0
        if row["phase"] == "running":
            retries += 1
            spent += LEASE
        if retries > len(BACKOFF) or (row["fingerprint"] and identity != row["fingerprint"]):
            c._sql(
                "UPDATE collaboration_review_jobs SET phase='blocked',error='interrupted' WHERE attempt_id=?",
                attempt,
            )
            c._update(
                c._task(p, key, task["state_version"]),
                "auto_review_interrupted",
                {"code": "interrupted"},
                wait_reason="review_unavailable",
            )
            return None
        c._sql(
            """INSERT INTO collaboration_review_jobs
            (attempt_id,revision,fingerprint,phase,owner,heartbeat,lease_until,retries,spent)
            VALUES(?,?,?,'running',?,?,?,?,?)
            ON CONFLICT(attempt_id) DO UPDATE SET phase='running', owner=excluded.owner,
              heartbeat=excluded.heartbeat,lease_until=excluded.lease_until,retries=excluded.retries,
              spent=excluded.spent,next_run=0,coverage='[]',error=NULL""",
            attempt,
            task["revision"],
            identity,
            owner,
            now,
            now + LEASE,
            retries,
            spent,
        )
        c._event(task, "auto_review_started", dict(runner="codex", retry=retries))
        return task, Lease(c, task, clock, owner, identity, retries, spent, row["pid"], row["created"])


class Lease:
    def __init__(self, c, task, clock, owner, identity, retries, spent, pid, created):
        self.c, self.task, self.clock = c, task, clock
        self.owner, self.identity, self.retries, self.spent = owner, identity, retries, spent
        self.attempt = task["attempt_id"]
        self.started = clock()
        self.last = self.started
        self.limit = 0
        self.previous_pid, self.previous_created = pid, created

    def can_restart(self):
        if not self.previous_pid:
            return True
        try:
            return (
                bool(self.previous_created) and process_identity(self.previous_pid) != self.previous_created
            )
        except (OSError, subprocess.SubprocessError):
            return False

    def process(self, pid, created):
        with self.c.store.transaction():
            self.verify(full=False)
            self.c._sql(
                "UPDATE collaboration_review_jobs SET pid=?,created=? WHERE attempt_id=?",
                pid,
                created,
                self.attempt,
            )

    def elapsed(self):
        return self.spent + max(0, self.clock() - self.started)

    def verify(self, *, full=True):
        t = self.task
        current = self.c._task(t["project_id"], t["id"], t["state_version"])
        require(
            current["attempt_id"] == self.attempt
            and current["revision"] == t["revision"]
            and current["code_digest"] == t["code_digest"]
            and current["review_state"] == "pending"
            and not current["wait_reason"]
            and not current["stop_requested"]
        )
        self.c._one(
            """SELECT 1 FROM collaboration_review_jobs WHERE attempt_id=? AND owner=?
                  AND phase='running' AND lease_until>? AND fingerprint=?""",
            self.attempt,
            self.owner,
            self.clock(),
            self.identity,
        )
        if full:
            _, policy = self.c._current(t["project_id"], current)
            require((policy.reviewer == "codex" or policy.codex_auto_review) and fingerprint(self.c, t) == self.identity)
            self.limit = max(0, policy.total_seconds - t["execution_seconds"])
        return current

    def block_invalid(self):
        # Only a still-owned, unchanged pending task can be paused. A concurrent decision wins.
        with self.c.store.transaction():
            current = self.verify(full=False)
            self.c._sql(
                """UPDATE collaboration_review_jobs SET phase='blocked',owner=NULL,lease_until=0,
                error='context_changed' WHERE attempt_id=?""",
                self.attempt,
            )
            self.c._update(
                current, "auto_review_invalidated", {"code": "context_changed"}, wait_reason="rules_conflict"
            )

    def heartbeat(self, coverage=None):
        with self.c.store.transaction():
            self.verify(full=coverage is not None)
            now = self.clock()
            self.c._sql(
                """UPDATE collaboration_review_jobs SET heartbeat=?,lease_until=?,spent=?,
                  coverage=coalesce(?,coverage) WHERE attempt_id=?""",
                now,
                now + LEASE,
                self.elapsed(),
                encode(coverage) if coverage is not None else None,
                self.attempt,
            )
            self.last = now

    def finish(self, phase, error=None, delay=0):
        # Called inside the same transaction as the decision or wait transition.
        current = self.verify()
        self.c._sql(
            """UPDATE collaboration_review_jobs SET phase=?,error=?,owner=NULL,lease_until=0,
                next_run=?,spent=?,retries=retries+? WHERE attempt_id=?""",
            phase,
            error,
            self.clock() + delay if delay else 0,
            self.elapsed(),
            int(bool(delay)),
            self.attempt,
        )
        if not delay:
            # Charge review time once, in the same transaction as record_review or set_wait.
            self.c._sql(
                """UPDATE collaboration_tasks SET execution_seconds=execution_seconds+?
                       WHERE id=?""",
                min(self.limit, math.ceil(self.elapsed())),
                current["id"],
            )
        if error:
            self.c._event(
                current,
                "auto_review_error",
                dict(stage="review", code=error, retryable=bool(delay), delay=delay),
            )

    def fail(self, code, retryable=False, findings=None):
        with self.c.store.transaction():
            self.verify()
            if retryable and self.retries < len(BACKOFF) and self.elapsed() < self.limit:
                self.finish("retry", code, BACKOFF[self.retries])
                return
            self.finish("blocked", code)
            t = self.task
            self.c.set_wait(
                t["project_id"],
                t["id"],
                "user_decision" if findings else "review_unavailable",
                t["state_version"],
                findings=findings or f"自动审查暂停（{code}）。请核对证据或运行环境。",
            )


class ReviewControl:
    """Poll from the process monitor, outside the asyncio loop."""

    def __init__(self, lease, stop):
        self.lease, self.stop = lease, stop

    def remaining(self):
        return self.lease.limit - self.lease.elapsed()

    def is_set(self):
        if self.stop.is_set():
            return True
        if self.lease.clock() - self.lease.last >= 2:
            self.lease.heartbeat()
        if self.remaining() <= 0:
            raise TimeoutError("budget")
        return False

    def wait(self, timeout):
        return self.stop.wait(timeout) or self.is_set()
