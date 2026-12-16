"""Single-level, atomic delegation. A batch reserves its execution budget up front."""
from dataclasses import replace

from ..collaboration_models import TERMINAL
from ..integrations.collaboration_policy import digest, require


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS delegation_batches(
        root TEXT PRIMARY KEY REFERENCES collaboration_tasks(id), fingerprint TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS delegation_children(
        child TEXT PRIMARY KEY REFERENCES collaboration_tasks(id),
        root TEXT NOT NULL REFERENCES delegation_batches(root), budget INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS delegation_root ON delegation_children(root)")
    db.execute("""CREATE TABLE IF NOT EXISTS delegation_edges(
        child TEXT NOT NULL REFERENCES delegation_children(child),
        prerequisite TEXT NOT NULL REFERENCES delegation_children(child), PRIMARY KEY(child,prerequisite))""")


class Delegation:
    def delegate(self, p, request, root_spec, children, credential, proof):
        with self.store.transaction():
            require(1 <= len(children) <= 16)
            identity = digest(
                [digest(root_spec), [(digest(spec), deps, seconds) for spec, deps, seconds in children]]
            )
            old = self._sql("SELECT id,lead_digest FROM collaboration_tasks WHERE project_id=? AND request_id=?",
                            p, request).fetchone()
            if old:
                require(old["lead_digest"] == proof(request))
                require(self._one("SELECT fingerprint FROM delegation_batches WHERE root=?", old["id"])[
                    "fingerprint"] == identity, "request conflict")
                return self.subtasks(p, old["id"])
            _, policy = self._current(p)
            require(policy.mode == "autonomous" and self.active_lead(p, policy)
                    and credential == policy.approved_lead_digest, "trusted autonomous lead required")
            remaining = policy.total_seconds

            def create(spec, rid):
                require(not self._sql("SELECT 1 FROM collaboration_tasks WHERE project_id=? AND request_id=?",
                                      p, rid).fetchone())
                task = self.create_task(p, spec, rid, lead_digest=proof(rid), credential_digest=credential)
                require(task["state"] == "authorized")
                return task["id"]

            root = create(root_spec, request)
            self._sql("INSERT INTO delegation_batches VALUES(?,?)", root, identity)
            ids = []
            for spec, deps, seconds in children:
                require(type(seconds) is int and 0 < seconds <= remaining, "shared budget exceeded")
                remaining -= seconds
                require(isinstance(deps, list) and all(type(i) is int and 0 <= i < len(ids) for i in deps)
                        and len(set(deps)) == len(deps), "dependencies must refer to earlier siblings")
                require(spec.lead_ref == root_spec.lead_ref and set(spec.allowed_paths) <= set(root_spec.allowed_paths))
                require(not root_spec.readonly or spec.readonly)
                require(set(spec.allowed_commands) <= set(root_spec.allowed_commands))
                require(set(spec.selected_untracked) <= set(root_spec.selected_untracked))
                require(set(spec.history_evidence_refs) <= set(root_spec.history_evidence_refs))
                if root_spec.rework_limit is not None:
                    require(spec.rework_limit is not None and spec.rework_limit <= root_spec.rework_limit)
                child = create(spec, digest([root, len(ids)]))
                self._sql("INSERT INTO delegation_children VALUES(?,?,?)", child, root, seconds)
                for i in deps:
                    self._sql("INSERT INTO delegation_edges VALUES(?,?)", child, ids[i])
                ids.append(child)
            self._update(self._task(p, root), "delegated", {"children": ids}, state="active",
                         execution_state="coordinating")
            return self.subtasks(p, root)

    def subtasks(self, p, root):
        with self.store.lock:
            parent = self._task(p, root)
            self._one("SELECT root FROM delegation_batches WHERE root=?", root)
            items = [dict(r) for r in self._sql("""
                SELECT t.id,t.state,t.wait_reason,t.review_state,t.attempt_id,t.execution_seconds,
                       t.code_digest,d.budget FROM delegation_children d JOIN collaboration_tasks t ON t.id=d.child
                WHERE d.root=? AND t.project_id=? ORDER BY t.seq""", root, p)]
            for item in items:
                item["depends_on"] = [r[0] for r in self._sql(
                    "SELECT prerequisite FROM delegation_edges WHERE child=?", item["id"])]
                item["evidence"] = [dict(r) for r in self._sql(
                    "SELECT kind,evidence_id FROM collaboration_artifacts WHERE attempt_id=?", item["attempt_id"])]
            return dict(root_task_id=root, state=parent["state"], state_version=parent["state_version"],
                        spent=sum(i["execution_seconds"] for i in items), items=items)

    def child_policy(self, key, policy):
        row = self._sql("SELECT budget FROM delegation_children WHERE child=?", key).fetchone()
        return replace(policy, total_seconds=min(row[0], policy.total_seconds)) if row else policy

    def settle(self, task):
        row = self._sql("SELECT root FROM delegation_children WHERE child=?", task["id"]).fetchone()
        if not row:
            return
        p, root = task["project_id"], row[0]
        parent = self._task(p, root, enabled=False)
        if parent["state"] in TERMINAL or parent["stop_requested"]:
            return
        if task["state"] != "completed":
            for child in self._sql("""WITH RECURSIVE blocked(id) AS (
                SELECT child FROM delegation_edges WHERE prerequisite=?
                UNION SELECT child FROM delegation_edges JOIN blocked ON prerequisite=blocked.id)
                SELECT * FROM collaboration_tasks WHERE id IN blocked AND state IN ('authorized','proposed')""",
                                   task["id"]).fetchall():
                self._update(dict(child), "dependency_failed", {"dependency": task["id"]},
                             state="failed", wait_reason="dependency_failed")
        states = [r[0] for r in self._sql("""SELECT state FROM collaboration_tasks
                   JOIN delegation_children ON id=child WHERE root=?""", root)]
        if all(s in TERMINAL for s in states):
            self._update(parent, "delegation_finished", {"states": states}, execution_state="finished",
                         state="completed" if all(s == "completed" for s in states) else "failed")
