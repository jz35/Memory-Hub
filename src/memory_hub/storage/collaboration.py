"""Local-only collaboration journal. All mutations share the HubStore transaction."""

from functools import wraps
from threading import Lock
import json
import time
from uuid import uuid4

from ..collaboration_models import (
    ExecutionPolicy,
    ReviewDecision,
    RunnerEvent,
    RunResult,
    TERMINAL,
    board_column,
)
from .delegation import Delegation
from ..common import canonical, utcnow
from ..integrations.collaboration_policy import (
    VerifiedGrant,
    authorize_task,
    clean,
    common_dir,
    digest,
    encode,
    identifier,
    redact,
    require,
    safe_path,
    validate_policy,
)
from .cursors import pack, unpack

CHUNK = 8192
_UNSET = object()
_WAITS = {"user_decision", "permission", "offline", "rules_conflict", "review_unavailable"}


def uid():
    return str(uuid4())


def atomic(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.store.transaction():
            return method(self, *args, **kwargs)

    return wrapped


class Collaboration(Delegation):
    def __init__(self, store):
        self.store = store
        self.listeners = {}
        self.commit_hooks = set()
        self.listener_lock = Lock()

    def _sql(self, sql, *args):
        return self.store.db.execute(sql, args)

    def _one(self, sql, *args):
        row = self._sql(sql, *args).fetchone()
        require(row is not None, "record unavailable in this project")
        return dict(row)

    def _task(self, p, key, version=_UNSET, *, enabled=True):
        if enabled:
            self.store._project(p)
        t = self._one("SELECT * FROM collaboration_tasks WHERE project_id=? AND id=?", p, key)
        if version is not _UNSET:
            require(type(version) is int and t["state_version"] == version, "stale state version")
        return t

    def _spec(self, t):
        return json.loads(
            self._one(
                "SELECT spec FROM collaboration_revisions WHERE task_id=? AND revision=?",
                t["id"],
                t["revision"],
            )["spec"]
        )

    def _public(self, t):
        view = {
            k: v
            for k, v in t.items()
            if k not in ("request_digest", "lead_digest", "owner_epoch", "common_dir")
        }
        return dict(view, column=board_column(t), spec=self._spec(t))

    def get_task(self, project_id, task_id):
        with self.store.lock:
            return self._public(self._task(project_id, task_id))

    def get_revision(self, project_id, task_id, revision):
        with self.store.lock:
            self._task(project_id, task_id)
            require(type(revision) is int and 0 < revision < 2**63)
            row = self._one(
                "SELECT * FROM collaboration_revisions WHERE task_id=? AND revision=?", task_id, revision
            )
            return dict(row, spec=json.loads(row["spec"]))

    def _event(
        self,
        t,
        kind,
        payload,
        *,
        attempt=None,
        source="hub",
        source_key=None,
        source_seq=None,
        fingerprint=None,
        gap=False,
        evidence=None,
        revision=None,
    ):
        seq = self._sql(
            "SELECT coalesce(max(seq),0)+1 FROM collaboration_events WHERE task_id=?", t["id"]
        ).fetchone()[0]
        self._sql(
            """INSERT INTO collaboration_events
            (task_id,seq,revision,attempt_id,source,source_key,source_seq,kind,payload,digest,gap,created_at,evidence_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            t["id"],
            seq,
            revision or t["revision"],
            attempt or t["attempt_id"],
            source,
            source_key or uid(),
            source_seq,
            kind,
            encode(payload),
            fingerprint or digest(payload),
            int(gap),
            utcnow(),
            evidence,
        )
        return {"seq": seq, "evidence_id": evidence}

    def _update(self, t, kind, detail=None, *, evidence=None, **changes):
        if "wait_reason" in changes and changes["wait_reason"] != t["wait_reason"]:
            changes["waiting_since"] = utcnow() if changes["wait_reason"] else None
        changes.update(state_version=t["state_version"] + 1, updated_at=utcnow())
        fields = ",".join(k + "=?" for k in changes)
        changed = self._sql(
            f"UPDATE collaboration_tasks SET {fields} WHERE id=? AND state_version=?",
            *changes.values(),
            t["id"],
            t["state_version"],
        )
        require(changed.rowcount == 1, "stale state version")
        if t["attempt_id"] and (changes.get("stop_requested") or "revision" in changes
                or changes.get("review_state") in ("approved","changes_requested")):
            self._sql("""UPDATE collaboration_review_jobs SET phase='superseded',owner=NULL,lease_until=0,
                        next_run=0 WHERE attempt_id=? AND phase IN ('running','retry')""",t["attempt_id"])
        t.update(changes)
        with self.listener_lock:
            self.store.database.after_commit.update(self.commit_hooks)
            self.store.database.after_commit.update(self.listeners.get(t["id"], ()))
        public = {k: v for k, v in changes.items() if k not in ("owner_epoch", "common_dir")}
        self._event(t, kind, dict(public, **(detail or {})), evidence=evidence)
        if changes.get("state") in TERMINAL and kind != "dependency_failed":
            self.settle(t)
        return self._public(t)

    def enabled_policies(self):
        """Read capability flags for visible projects without loading private policy fields."""
        with self.store.lock:
            return {
                row["id"]: bool(row["enabled"])
                for row in self._sql("""SELECT p.id, json_extract(c.policy, '$.enabled') AS enabled
                    FROM projects p LEFT JOIN collaboration_projects c ON c.project_id=p.id
                    WHERE p.enabled=1""")
            }

    def policy(self, project_id):
        with self.store.lock:
            self.store._project(project_id)
            row = self._sql("SELECT * FROM collaboration_projects WHERE project_id=?", project_id).fetchone()
            if row:
                return dict(row, policy=json.loads(row["policy"]))

    def _boundaries(self, p, policy, repo):
        for relative in policy.allowed_paths:
            path = safe_path(policy.registered_root, relative)
            require(self.store.projects.resolve(str(path)) == p, "project boundary changed")
            require(common_dir(path if path.is_dir() else path.parent) == repo, "repository boundary changed")

    def active_lead(self, p, policy):
        return policy.expires_at > time.time() and self._sql(
            "SELECT 1 FROM collaboration_leads WHERE project_id=? AND token_digest=? AND revoked_at IS NULL",
            p, policy.approved_lead_digest,
        ).fetchone() is not None

    def _current(self, p, t=None):
        row = self.policy(p)
        require(row and row["policy"]["enabled"], "collaboration disabled")
        policy = ExecutionPolicy(**row["policy"])
        validate_policy(policy)
        require(
            self.store.projects.resolve(policy.registered_root) == p
            and common_dir(policy.registered_root) == row["common_dir"],
            "project root changed",
        )
        self._boundaries(p, policy, row["common_dir"])
        if t:
            if policy.mode in ("semi", "autonomous") and t["grant_id"] == row["grant_id"]:
                require(self.active_lead(p, policy), "lead expired or revoked")
            require(
                t["policy_revision"] == row["revision"]
                and not t["cancel_requested"]
                and not t["stop_requested"]
                and t["grant_id"]
                and t["state"] not in TERMINAL,
                "task not authorized",
            )
            policy = self.child_policy(t["id"], policy)
        return row, policy

    def _grant(self, grant, p, action, version, subject, policy=None):
        require(type(grant) is VerifiedGrant, "local approval required")
        grant.check(p, action, version, subject)
        require(
            not self._sql("SELECT 1 FROM collaboration_grants WHERE id=?", grant.id).fetchone(),
            "grant reused",
        )
        self._sql(
            "INSERT INTO collaboration_grants VALUES(?,?,?,?,?,?,?)",
            grant.id,
            p,
            action,
            subject,
            version,
            grant.issued_at,
            policy,
        )
        return grant.id

    @atomic
    def configure_project(self, project_id, policy, grant, expected_revision):
        p = project_id
        old = self.policy(p)
        require(
            type(expected_revision) is int and (old["revision"] if old else 0) == expected_revision,
            "stale policy",
        )
        require(isinstance(policy, ExecutionPolicy))
        if policy.enabled is False:
            # Revocation remains possible if the checkout or its rules disappeared.
            require(
                old and encode(policy) == encode(ExecutionPolicy(**dict(old["policy"], enabled=False))), "invalid revocation"
            )
            repo = old["common_dir"]
        else:
            validate_policy(policy)
            if policy.mode in ("semi", "autonomous"):
                require(self.active_lead(p, policy), "lead expired or revoked")
            require(
                canonical(policy.registered_root) in self.store.projects.mapped_paths(p), "unregistered root"
            )
            repo = common_dir(policy.registered_root)
            self._boundaries(p, policy, repo)
        gid = self._grant(grant, p, "configure", expected_revision, digest(policy), encode(policy))
        if old:
            self.stop_project(p, "policy_changed")
        self._sql(
            """INSERT INTO collaboration_projects VALUES(?,?,?,?,?)
            ON CONFLICT(project_id) DO UPDATE SET revision=excluded.revision,policy=excluded.policy,
            common_dir=excluded.common_dir,grant_id=excluded.grant_id""",
            p,
            expected_revision + 1,
            encode(policy),
            repo,
            gid,
        )
        return self.policy(p)

    @atomic
    def stop_project(self, p, reason):
        tasks = self._sql(
            """SELECT * FROM collaboration_tasks WHERE project_id=?
            AND state NOT IN ('completed','cancelled','failed')""",
            p,
        ).fetchall()
        for row in tasks:
            fields = {}
            if row["execution_state"] == "claimed":
                fields.update(execution_state="stopped", owner_epoch=None)
            self._update(
                dict(row), "stop_requested", stop_requested=1, wait_reason=reason, grant_id=None, **fields
            )

    def _revision(self, key, version, spec):
        self._sql(
            "INSERT INTO collaboration_revisions VALUES(?,?,?,?,?)",
            key,
            version,
            encode(spec),
            spec.policy_revision,
            utcnow(),
        )

    @atomic
    def create_task(self, project_id, spec, request_id, *, lead_digest="", credential_digest=""):
        p = project_id
        identifier(request_id)
        self.store._project(p)
        old = self._sql(
            "SELECT * FROM collaboration_tasks WHERE project_id=? AND request_id=?", p, request_id
        ).fetchone()
        if old:
            require(
                old["request_digest"] == digest(spec) and old["lead_digest"] == lead_digest,
                "request conflict",
            )
            return self._public(dict(old))
        row, policy = self._current(p)
        authorize_task(policy, spec, row["revision"], row["common_dir"])
        key = uid()
        now = utcnow()
        trusted = policy.preapproved and (
            lead_digest == policy.approved_lead_digest if policy.mode == "legacy"
            else credential_digest == policy.approved_lead_digest and self.active_lead(p, policy)
        )
        gid = row["grant_id"] if trusted else None
        self._sql(
            """INSERT INTO collaboration_tasks(id,project_id,request_id,request_digest,lead_digest,
            revision,policy_revision,state,grant_id,readonly,common_dir,created_at,updated_at)
            VALUES(?,?,?,?,?,1,?,?,?,?,?,?,?)""",
            key,
            p,
            request_id,
            digest(spec),
            lead_digest,
            spec.policy_revision,
            "authorized" if gid else "proposed",
            gid,
            int(spec.readonly),
            row["common_dir"],
            now,
            now,
        )
        self._revision(key, 1, spec)
        t = self._task(p, key)
        with self.listener_lock:
            self.store.database.after_commit.update(self.commit_hooks)
        self._event(t, "created", {"state": t["state"], "grant_id": gid})
        return self._public(t)

    @atomic
    def approve_task(self, p, key, grant, expected_version):
        t = self._task(p, key, expected_version)
        row, _ = self._current(p)
        require(
            t["revision"]
            and t["policy_revision"] == row["revision"]
            and not t["cancel_requested"]
            and (t["state"] == "proposed" or t["wait_reason"] == "project_paused")
            and t["execution_state"] not in ("claimed", "running")
            and t["integration_state"] == "none"
        )
        gid = self._grant(grant, p, "approve", expected_version, key)
        finished = t["review_state"] in ("approved", "pending")
        return self._update(
            t,
            "authorized",
            state="active" if finished else "authorized",
            grant_id=gid,
            wait_reason=None,
            stop_requested=0,
            execution_state="finished" if finished else "idle",
        )

    @atomic
    def revise_task(self, p, key, spec, expected_version):
        t = self._task(p, key, expected_version)
        require(not self._sql("SELECT 1 FROM delegation_children WHERE child=? UNION SELECT 1 FROM delegation_batches WHERE root=?", key, key).fetchone(), "delegate a replacement batch")
        require(t["state"] not in TERMINAL and t["integration_state"] == "none")
        row, policy = self._current(p)
        authorize_task(policy, spec, row["revision"], row["common_dir"])
        require(encode(spec.lead_ref) == encode(self._spec(t)["lead_ref"]) and t["readonly"] == spec.readonly)
        require(not t["occupied"] or row["common_dir"] == t["common_dir"], "workspace changed")
        self._revision(key, t["revision"] + 1, spec)
        running = t["execution_state"] == "running"
        return self._update(
            t,
            "revised",
            revision=t["revision"] + 1,
            policy_revision=row["revision"],
            common_dir=row["common_dir"],
            state="proposed",
            grant_id=None,
            wait_reason="approval",
            stop_requested=int(running),
            code_digest=None,
            execution_state="running" if running else "idle",
            review_state="none",
            notification_state="none",
            attempt_id=t["attempt_id"] if running else None,
            owner_epoch=t["owner_epoch"] if running else None,
        )

    @atomic
    def claim_task(self, p, key, expected_version, owner_epoch):
        t = self._task(p, key)
        if (
            type(expected_version) is not int
            or t["state_version"] != expected_version
            or t["state"] != "authorized"
            or t["wait_reason"]
            or t["execution_state"] not in ("idle", "rework", "recovery")
        ):
            return False
        _, policy = self._current(p, t)
        if self._sql("""SELECT 1 FROM delegation_edges e JOIN collaboration_tasks t ON t.id=e.prerequisite
                        WHERE e.child=? AND t.state!='completed'""", key).fetchone():
            return False
        identifier(owner_epoch)
        if t["execution_seconds"] >= policy.total_seconds:
            return False
        if (
            not t["readonly"]
            and self._sql(
                """SELECT 1 FROM collaboration_tasks WHERE occupied=1
            AND readonly=0 AND id<>? AND (project_id=? OR common_dir=?)""",
                key,
                p,
                t["common_dir"],
            ).fetchone()
        ):
            return False
        if (
            self._sql("""SELECT count(*) FROM collaboration_tasks
            WHERE execution_state IN ('claimed','running')""").fetchone()[0]
            >= 2
        ):
            return False
        self._update(
            t, "claimed", state="active", occupied=1, owner_epoch=owner_epoch, execution_state="claimed"
        )
        return True

    @atomic
    def start_attempt(self, p, key, reason, expected_revision, owner_epoch):
        t = self._task(p, key)
        _, policy = self._current(p, t)
        require(
            type(expected_revision) is int
            and t["revision"] == expected_revision
            and t["owner_epoch"] == owner_epoch
            and not t["wait_reason"]
            and t["execution_state"] == "claimed"
        )
        previous = self._sql(
            "SELECT reason FROM collaboration_attempts WHERE task_id=? AND revision=?", key, t["revision"]
        ).fetchone()
        expected = (
            "rework" if t["review_state"] == "changes_requested" else ("recovery" if previous else "initial")
        )
        require(reason == expected, "unexpected attempt reason")
        count = t["rework_count"] + int(reason == "rework")
        limit = self._spec(t)["rework_limit"]
        require(
            count <= (policy.rework_limit if limit is None else limit)
            and t["execution_seconds"] < policy.total_seconds
        )
        aid = uid()
        self._sql(
            """INSERT INTO collaboration_attempts(id,task_id,revision,reason,owner_epoch,started_at)
                    VALUES(?,?,?,?,?,?)""",
            aid,
            key,
            t["revision"],
            reason,
            owner_epoch,
            utcnow(),
        )
        self._update(
            t,
            "started",
            {"reason": reason},
            attempt_id=aid,
            execution_state="running",
            rework_count=count,
            review_state="none",
            notification_state="none",
            code_digest=None,
        )
        return {
            "id": aid,
            "revision": t["revision"],
            "seconds_left": min(policy.attempt_seconds, policy.total_seconds - t["execution_seconds"]),
        }

    @atomic
    def finish_attempt(self, p, attempt_id, result, expected_revision):
        a = self._one("SELECT * FROM collaboration_attempts WHERE id=?", attempt_id)
        t = self._task(p, a["task_id"], enabled=False)
        require(
            type(expected_revision) is int
            and a["revision"] == expected_revision
            and isinstance(result, RunResult)
        )
        require(type(result.seconds) is int and 0 <= result.seconds < 2**31)
        require(
            type(result.is_error) is bool
            and type(result.validated) is bool
            and (result.exit_code is None or type(result.exit_code) is int)
            and isinstance(result.code_digest, str)
        )
        identifier(result.finish_reason)
        if result.code_digest:
            identifier(result.code_digest)
        if a["ended_at"]:
            require(a["result"] == encode(result), "conflicting result")
            return self._public(t)
        self._sql(
            "UPDATE collaboration_attempts SET ended_at=?,result=? WHERE id=?",
            utcnow(),
            encode(result),
            attempt_id,
        )
        elapsed = t["execution_seconds"] + result.seconds
        if (
            t["revision"] != expected_revision
            or t["stop_requested"]
            or t["cancel_requested"]
            or t["attempt_id"] != attempt_id
        ):
            self._event(
                t,
                "late_result",
                {"reason": result.finish_reason},
                attempt=attempt_id,
                revision=expected_revision,
            )
            self._update(
                t,
                "stopped",
                execution_seconds=elapsed,
                execution_state="stopped",
                owner_epoch=None,
                occupied=0 if t["cancel_requested"] else t["occupied"],
                attempt_id=None,
            )
        else:
            policy = json.loads(
                self._one("SELECT policy FROM collaboration_projects WHERE project_id=?", p)["policy"]
            )
            policy["total_seconds"] = self.child_policy(t["id"], ExecutionPolicy(**policy)).total_seconds
            success = (
                result.successful
                and result.seconds <= policy["attempt_seconds"]
                and elapsed <= policy["total_seconds"]
            )
            # Reuse the sanitized final event. Never substitute intermediate text or tool output.
            if success:
                self._sql("""INSERT INTO collaboration_artifacts(attempt_id,kind,evidence_id)
                    SELECT attempt_id,'report',min(evidence_id) FROM collaboration_events
                    WHERE task_id=? AND revision=? AND attempt_id=? AND source=? AND kind='result'
                    GROUP BY attempt_id HAVING count(*)=1""", t["id"], expected_revision, attempt_id, attempt_id)
            exhausted = not success and elapsed >= policy["total_seconds"]
            self._update(
                t,
                "finished",
                {"reason": "execution_limit" if exhausted else result.finish_reason},
                execution_seconds=elapsed,
                owner_epoch=None,
                state="failed" if exhausted else t["state"],
                occupied=0 if exhausted else t["occupied"],
                execution_state="finished" if success else "error",
                review_state="pending" if success else "none",
                code_digest=result.code_digest if success else None,
                wait_reason=None if exhausted else (t["wait_reason"] if success else "execution_error"),
            )
        return (
            self.get_task(p, t["id"])
            if self._sql("SELECT enabled FROM projects WHERE id=?", p).fetchone()[0]
            else None
        )

    @atomic
    def set_wait(self, p, key, reason, expected_version, evidence_ref=None, *, findings=None):
        t = self._task(p, key, expected_version)
        self._current(p, t)
        require(reason in _WAITS and not t["wait_reason"])
        detail = {} if evidence_ref is None else {"evidence_ref": identifier(evidence_ref)}
        evidence = self._save_evidence(t, "review", findings, False)[0] if findings else None
        return self._update(t, "waiting", detail, evidence=evidence, wait_reason=reason)

    @atomic
    def clear_wait(self, p, key, expected_version):
        t = self._task(p, key, expected_version)
        self._current(p, t)
        require(t["wait_reason"] in _WAITS)
        return self._update(t, "wait_ended", {"since": t["waiting_since"]}, wait_reason=None)

    @atomic
    def retry_auto_review(self, p, key, version, grant):
        t = self._task(p, key, version)
        _, policy = self._current(p, t)
        require((policy.reviewer == "codex" or policy.codex_auto_review) and t["review_state"] == "pending"
                and t["wait_reason"] == "review_unavailable")
        self._grant(grant, p, "retry_review", version, key)
        self._sql("DELETE FROM collaboration_notices WHERE task_id=? AND marker=?",
                  key, "codex-review:" + t["attempt_id"])
        self._sql("DELETE FROM collaboration_review_jobs WHERE attempt_id=?", t["attempt_id"])
        return self.clear_wait(p, key, version)

    @atomic
    def resume_task(self, p, key, expected_version):
        t = self._task(p, key, expected_version)
        _, policy = self._current(p, t)
        require(t["wait_reason"] == "execution_error" and t["execution_seconds"] < policy.total_seconds)
        return self._update(
            t, "recovery_requested", state="authorized", execution_state="recovery", wait_reason=None
        )

    @atomic
    def request_cancel(self, p, key, expected_version):
        t = self._task(p, key, expected_version)
        require(t["state"] not in TERMINAL)
        running = t["execution_state"] == "running"
        cancelled = self._update(
            t,
            "cancelled",
            state="cancelled",
            cancel_requested=1,
            stop_requested=1,
            wait_reason=None,
            execution_state="running" if running else "stopped",
            occupied=int(
                running or (t["integration_state"] == "planned" and t["wait_reason"] != "patch_confirmation")
            ),
        )

        for child in self._sql("""SELECT id,state_version FROM collaboration_tasks JOIN delegation_children
                ON child=id WHERE root=? AND state NOT IN ('completed','cancelled','failed')""", key).fetchall():
            self.request_cancel(p, child["id"], child["state_version"])
        return cancelled

    @atomic
    def record_review(self, p, key, decision, expected_version):
        t = self._task(p, key)
        require(isinstance(decision, ReviewDecision))
        identifier(decision.review_id)
        previous = self._sql("SELECT * FROM collaboration_reviews WHERE id=?", decision.review_id).fetchone()
        if previous:
            require(
                previous["task_id"] == key and previous["decision"] == encode(decision), "review conflict"
            )
            return self._public(t)
        _, policy = self._current(p, t)
        require(
            type(expected_version) is int
            and type(decision.revision) is int
            and t["state_version"] == expected_version
            and t["review_state"] == "pending"
            and t["revision"] == decision.revision
            and t["attempt_id"] == decision.attempt_id
            and t["code_digest"] == decision.code_digest
            and not t["wait_reason"]
        )
        require(
            decision.verdict in ("approved", "changes_requested")
            and isinstance(decision.findings, str)
            and isinstance(decision.validation_refs, (list, tuple))
            and 0 < len(decision.validation_refs) <= 1024
        )
        for ref in decision.validation_refs:
            identifier(ref)
        if decision.findings or decision.verdict == "changes_requested":
            clean(decision.findings, 16384)
        self._sql(
            "INSERT INTO collaboration_reviews VALUES(?,?,?,?,?)",
            decision.review_id,
            key,
            t["attempt_id"],
            encode(decision),
            utcnow(),
        )
        fields = {"review_state": decision.verdict}
        if decision.verdict == "changes_requested":
            limit = self._spec(t)["rework_limit"]
            if t["rework_count"] >= (policy.rework_limit if limit is None else limit):
                fields.update(wait_reason="rework_limit")
            elif t["execution_seconds"] >= policy.total_seconds:
                fields.update(wait_reason="execution_limit")
            else:
                fields.update(state="authorized", execution_state="rework")
        evidence = None
        if decision.findings:
            evidence, _ = self._save_evidence(t, "review", decision.findings, False)
        if decision.verdict == "approved" and not t["readonly"] and policy.mode != "legacy":
            row = self.policy(p)
            if not (policy.auto_accept and t["grant_id"] == row["grant_id"]):
                fields["wait_reason"] = "accept_changes"
        return self._update(t, "review", {"review_id": decision.review_id}, evidence=evidence, **fields)

    @atomic
    def begin_integration(self, p, key, code_digest, before, after, expected_version, mode="auto_apply"):
        t = self._task(p, key, expected_version)
        self._current(p, t)
        require(
            not t["readonly"]
            and t["review_state"] == "approved"
            and not t["wait_reason"]
            and t["integration_state"] == "none"
            and t["code_digest"] == code_digest
            and mode in ("auto_apply", "patch_only")
        )
        iid = uid()
        self._sql(
            """INSERT INTO collaboration_integrations
                   (id,task_id,revision,attempt_id,code_digest,before_digest,after_digest,mode,state)
                   VALUES(?,?,?,?,?,?,?,?,'planned')""",
            iid,
            key,
            t["revision"],
            t["attempt_id"],
            code_digest,
            identifier(before),
            identifier(after),
            mode,
        )
        self._update(t, "integration_planned", {"integration_id": iid}, integration_state="planned")
        return {"id": iid}

    @atomic
    def finish_integration(self, p, integration_id, observed, validation, grant=None):
        i = self._one("SELECT * FROM collaboration_integrations WHERE id=?", integration_id)
        t = self._task(p, i["task_id"], enabled=False)
        require(i["state"] == "planned" and type(validation) is bool)
        if i["mode"] == "patch_only":
            self._grant(grant, p, "patch", t["state_version"], integration_id)
        valid = validation and i["after_digest"] == identifier(observed)
        status = "applied_validated" if valid else "needs_verification"
        self._sql(
            "UPDATE collaboration_journal SET finished_at=? WHERE integration_id=?", utcnow(), integration_id
        )
        self._sql(
            "UPDATE collaboration_integrations SET state=?,observed=?,validated=? WHERE id=?",
            status,
            observed,
            int(validation),
            integration_id,
        )
        if t["stop_requested"]:
            self._update(
                t,
                "integration_observed_after_stop",
                integration_state=status,
                occupied=0 if t["cancel_requested"] else t["occupied"],
            )
            return None
        require(t["revision"] == i["revision"] and t["code_digest"] == i["code_digest"])
        return self._update(
            t,
            "integration_checked",
            integration_state=status,
            review_state=t["review_state"] if valid else "invalidated",
            wait_reason=None if valid else "integration_failed",
        )

    @atomic
    def mark_feedback_complete(self, p, key, code_digest, evidence, expected_version):
        t = self._task(p, key, expected_version)
        self._current(p, t)
        require(
            t["review_state"] == "approved"
            and t["code_digest"] == code_digest
            and not t["wait_reason"]
            and (t["readonly"] or t["integration_state"] == "applied_validated")
        )
        return self._update(
            t, "feedback_complete", {"feedback_ref": identifier(evidence)}, state="completed", occupied=0
        )

    @atomic
    def prepare_delivery(self, p, key, kind, payload_ref, expected_revision):
        t = self._task(p, key)
        self._current(p, t)
        require(
            type(expected_revision) is int
            and not t["wait_reason"]
            and t["revision"] == expected_revision
            and t["attempt_id"]
            and kind in ("result", "rework_context", "final_feedback")
        )
        require(
            {
                "result": t["review_state"] == "pending",
                "rework_context": t["review_state"] == "changes_requested",
                "final_feedback": t["review_state"] == "approved"
                and (t["readonly"] or t["integration_state"] == "applied_validated"),
            }[kind]
        )
        row = self._sql(
            "SELECT * FROM collaboration_deliveries WHERE attempt_id=? AND kind=?", t["attempt_id"], kind
        ).fetchone()
        if row:
            require(row["payload_ref"] == payload_ref)
            return {"id": row["id"], "created": False}
        did = uid()
        self._sql(
            "INSERT INTO collaboration_deliveries VALUES(?,?,?,?,?,?,'pending',NULL)",
            did,
            key,
            t["revision"],
            t["attempt_id"],
            kind,
            identifier(payload_ref),
        )
        self._update(t, "delivery_prepared", {"delivery_id": did}, notification_state="pending")
        return {"id": did, "created": True}

    @atomic
    def update_delivery(self, p, delivery_id, state, receipt):
        d = self._one("SELECT * FROM collaboration_deliveries WHERE id=?", delivery_id)
        t = self._task(p, d["task_id"])
        if d["state"] == state and d["receipt"] == receipt and state != "pending":
            return self._public(t)
        require(
            state in ("acknowledged", "unknown", "rejected", "fallback")
            and d["state"] in ("pending", "unknown")
        )
        self._sql(
            "UPDATE collaboration_deliveries SET state=?,receipt=? WHERE id=?",
            state,
            identifier(receipt),
            delivery_id,
        )
        latest = self._sql(
            "SELECT id FROM collaboration_deliveries WHERE task_id=? ORDER BY rowid DESC LIMIT 1", t["id"]
        ).fetchone()[0]
        if (
            latest == delivery_id
            and t["attempt_id"] == d["attempt_id"]
            and t["revision"] == d["revision"]
            and not t["stop_requested"]
        ):
            return self._update(t, "delivery_receipt", {"delivery_id": delivery_id}, notification_state=state)
        self._event(
            t, "late_receipt", {"delivery_id": delivery_id}, attempt=d["attempt_id"], revision=d["revision"]
        )

    @atomic
    def register_baseline(self, p, key, workspace, expected_version):
        self._task(p, key, expected_version)
        self.bind_workspace(p, key, workspace.id, str(workspace.path), digest(workspace.snapshot))
        self._sql(
            "INSERT INTO collaboration_baselines VALUES(?,?,?,?,NULL)",
            workspace.id,
            encode(workspace.snapshot),
            workspace.base_commit,
            workspace.git_dir,
        )

    def workspace_record(self, p, key):
        with self.store.lock:
            self._task(p, key)
            return self._one(
                """SELECT w.*,b.* FROM collaboration_workspaces w JOIN collaboration_baselines b
                   ON w.id=b.workspace_id WHERE w.task_id=? AND b.cleaned_at IS NULL""",
                key,
            )

    def has_workspace(self, key):
        with self.store.lock:
            return (
                self._sql("SELECT 1 FROM collaboration_workspaces WHERE task_id=?", key).fetchone()
                is not None
            )

    def has_workspace_session(self, workspace_id):
        with self.store.lock:
            return (
                self._sql(
                    "SELECT 1 FROM collaboration_session_bindings WHERE workspace_id=?", workspace_id
                ).fetchone()
                is not None
            )

    def workspace_context(self, p, key):
        with self.store.lock:
            t = self._task(p, key)
            _, policy = self._current(p, t)
            require(t["occupied"] and not t["readonly"] and not t["wait_reason"], "workspace unavailable")
            return self._public(t), policy

    @atomic
    def record_patch_check(self, p, key, version, op, code, seconds):
        t = self._task(p, key, version)
        self._current(p, t)
        require(t["wait_reason"] == "patch_confirmation" and op in self._spec(t)["allowed_commands"])
        self._sql(
            "UPDATE collaboration_tasks SET execution_seconds=execution_seconds+? WHERE id=?", seconds, key
        )
        self._event(t, "workspace_command", dict(stage="patch", command=op, exit_code=code, seconds=seconds))

    @atomic
    def record_command(self, p, key, command, exit_code, seconds, stage):
        t = self._task(p, key, enabled=False)
        total = t["execution_seconds"] + seconds
        detail = {"command": identifier(command), "exit_code": exit_code, "seconds": seconds, "stage": stage}
        fields = {}
        if not t["stop_requested"] and stage == "prepare":
            policy = self.policy(p)["policy"]
            if exit_code != 0 or total >= policy["total_seconds"] or seconds >= policy["attempt_seconds"]:
                fields.update(wait_reason="preparation_failed", execution_state="error", owner_epoch=None)
        return self._update(t, "workspace_command", detail, execution_seconds=total, **fields)

    @atomic
    def start_journal(self, p, key, workspace_id, plan, images, version):
        require(self.workspace_record(p, key)["id"] == workspace_id)
        iid = self.begin_integration(
            p, key, plan["code_digest"], digest(plan["before"]), digest(plan["after"]), version, plan["mode"]
        )["id"]
        self._sql(
            "INSERT INTO collaboration_journal VALUES(?,?,?,?,NULL)",
            iid,
            workspace_id,
            encode(plan),
            utcnow(),
        )
        self.store.db.executemany(
            "INSERT INTO collaboration_writes VALUES(?,?,?,NULL)",
            ((iid, name, data) for name, data in images.items()),
        )
        if plan["mode"] == "patch_only":
            self._update(
                self._task(p, key),
                "patch_exported",
                {"integration_id": iid, "reasons": plan["reasons"], "patch_digest": plan["patch_digest"]},
                wait_reason="patch_confirmation",
            )
        return iid

    def journal(self, p, key):
        with self.store.lock:
            self._task(p, key)
            row = self._one(
                """SELECT j.*,i.state FROM collaboration_journal j JOIN collaboration_integrations i
                   ON j.integration_id=i.id WHERE i.task_id=? ORDER BY j.rowid DESC LIMIT 1""",
                key,
            )
            writes = self._sql(
                "SELECT count(*) FROM collaboration_writes WHERE integration_id=? AND written_at IS NOT NULL",
                row["integration_id"],
            ).fetchone()[0]
            return dict(row, plan=json.loads(row["plan"]), writes=writes)

    @atomic
    def close_cancelled_integration(self, p, key, iid):
        t = self._task(p, key, enabled=False)
        if t["cancel_requested"] and t["integration_state"] == "planned":
            self._one(
                "SELECT id FROM collaboration_integrations WHERE task_id=? AND id=? AND mode='auto_apply'",
                key,
                iid,
            )
            self.finish_integration(p, iid, "interrupted", False)

    @atomic
    def record_write(self, iid, name):
        require(
            self._sql(
                """UPDATE collaboration_writes SET written_at=?
                    WHERE integration_id=? AND path=? AND written_at IS NULL""",
                utcnow(),
                iid,
                name,
            ).rowcount
            == 1
        )

    @atomic
    def mark_cleaned(self, p, key, workspace_id):
        t = self._task(p, key)
        require(t["state"] == "completed" and self.workspace_record(p, key)["id"] == workspace_id)
        self._sql(
            "UPDATE collaboration_baselines SET cleaned_at=? WHERE workspace_id=?", utcnow(), workspace_id
        )
        self._event(t, "workspace_cleaned", {"workspace_id": workspace_id})

    @atomic
    def bind_workspace(self, p, key, workspace_id, path, base_digest):
        t = self._task(p, key)
        row, _ = self._current(p, t)
        require(t["occupied"] and t["execution_state"] == "claimed")
        self._sql(
            "INSERT INTO collaboration_workspaces VALUES(?,?,?,?,?)",
            identifier(workspace_id),
            key,
            row["policy"]["registered_root"],
            clean(path, 4096),
            identifier(base_digest),
        )
        self._event(t, "workspace_bound", {"workspace_id": workspace_id})

    @atomic
    def bind_session(self, p, key, tool, native_id, hub_session_id, workspace_id):
        t = self._task(p, key)
        self._current(p, t)
        require(t["execution_state"] == "running" and self._spec(t)["worker_runner"] == tool)
        self._one("SELECT id FROM collaboration_workspaces WHERE id=? AND task_id=?", workspace_id, key)
        if hub_session_id is not None:
            self._one(
                """SELECT s.id FROM sessions s JOIN messages m ON m.session_id=s.id
                         WHERE s.id=? AND m.project_id=? AND s.source_session_id=? AND s.tool=?""",
                hub_session_id,
                p,
                native_id,
                tool,
            )
        old = self._sql(
            "SELECT * FROM collaboration_session_bindings WHERE task_id=? OR (tool=? AND native_id=?)",
            key,
            tool,
            native_id,
        ).fetchone()
        if old:
            require(
                old["task_id"] == key
                and old["tool"] == tool
                and old["native_id"] == native_id
                and old["workspace_id"] == workspace_id
                and old["hub_session_id"] in (None, hub_session_id)
            )
            if old["hub_session_id"] == hub_session_id:
                return
            self._sql(
                "UPDATE collaboration_session_bindings SET hub_session_id=? WHERE task_id=?",
                hub_session_id,
                key,
            )
        else:
            self._sql(
                "INSERT INTO collaboration_session_bindings VALUES(?,?,?,?,?)",
                key,
                tool,
                identifier(native_id),
                hub_session_id,
                workspace_id,
            )
        self._event(t, "session_bound", {"tool": tool, "workspace_id": workspace_id})

    def recover_candidates(self, p, owner_epoch):
        with self.store.lock:
            self.store._project(p)
            return [
                dict(row)
                for row in self._sql(
                    """SELECT id,execution_state,integration_state,notification_state,
                state_version,stop_requested FROM collaboration_tasks WHERE project_id=? AND
                ((execution_state IN ('running','claimed') AND owner_epoch<>?) OR integration_state='planned'
                OR EXISTS(SELECT 1 FROM collaboration_deliveries d WHERE d.task_id=collaboration_tasks.id
                          AND d.state IN ('pending','unknown')))""",
                    p,
                    identifier(owner_epoch),
                )
            ]

    def _save_evidence(self, t, kind, text, raw):
        size = len(text.encode())
        content_digest = digest(text)
        if raw:
            limit = self.policy(t["project_id"])["policy"]["raw_bytes"]
            remaining = max(0, limit - t["raw_used"])
            if size > remaining:
                text = text.encode()[:remaining].decode("utf-8", "ignore")
            self._sql(
                "UPDATE collaboration_tasks SET raw_used=raw_used+? WHERE id=?", len(text.encode()), t["id"]
            )
        eid = uid()
        truncated = len(text.encode()) < size
        self._sql(
            """INSERT INTO collaboration_evidence
            (id,task_id,kind,digest,original_bytes,chars,truncated) VALUES(?,?,?,?,?,?,?)""",
            eid,
            t["id"],
            kind,
            content_digest,
            size,
            len(text),
            int(truncated),
        )
        self.store.db.executemany(
            "INSERT INTO collaboration_chunks VALUES(?,?,?)",
            ((eid, i // CHUNK, text[i : i + CHUNK]) for i in range(0, len(text), CHUNK)),
        )
        return eid, truncated

    @atomic
    def append_event(self, p, key, event):
        t = self._task(p, key)
        require(
            isinstance(event, RunnerEvent)
            and event.kind
            in (
                "assistant",
                "tool_call",
                "tool_result",
                "diff",
                "test",
                "handoff",
                "diagnostic",
                "usage",
                "result",
            )
        )
        a = self._one("SELECT * FROM collaboration_attempts WHERE id=? AND task_id=?", event.attempt_id, key)
        require(type(event.source_seq) is int and 0 < event.source_seq < 2**63)
        identifier(event.source_key)
        require(isinstance(event.tool_call_id, str) and isinstance(event.observed_at, str))
        if event.tool_call_id:
            identifier(event.tool_call_id)
        if event.observed_at:
            clean(event.observed_at, 64)
        source = a["id"]
        fingerprint = digest(event)
        old = self._sql(
            """SELECT * FROM collaboration_events WHERE task_id=? AND source=?
                         AND (source_key=? OR source_seq=?)""",
            key,
            source,
            event.source_key,
            event.source_seq,
        ).fetchone()
        if old:
            require(old["digest"] == fingerprint, "event conflict")
            return {"seq": old["seq"], "evidence_id": old["evidence_id"]}
        last = self._sql(
            "SELECT coalesce(max(source_seq),0) FROM collaboration_events WHERE task_id=? AND source=?",
            key,
            source,
        ).fetchone()[0]
        text = redact(event.text)
        eid, truncated = self._save_evidence(t, event.kind, text, event.kind == "tool_result")
        payload = dict(
            tool_call_id=event.tool_call_id,
            observed_at=event.observed_at,
            truncated=truncated,
            redacted=text != event.text,
            late=bool(a["ended_at"] or event.source_seq < last),
            runner=json.loads(
                self._one(
                    "SELECT spec FROM collaboration_revisions WHERE task_id=? AND revision=?",
                    key,
                    a["revision"],
                )["spec"]
            )["worker_runner"],
        )
        saved = self._event(
            t,
            event.kind,
            payload,
            attempt=source,
            source=source,
            source_key=event.source_key,
            source_seq=event.source_seq,
            fingerprint=fingerprint,
            gap=event.source_seq > last + 1,
            evidence=eid,
            revision=a["revision"],
        )
        if event.kind in ("assistant", "tool_call", "tool_result"):
            self._sql(
                """UPDATE collaboration_source_links SET event_seq=?
                WHERE task_id=? AND native_key=? AND event_seq IS NULL
                AND native_id=(SELECT native_id FROM collaboration_executions WHERE attempt_id=?)""",
                saved["seq"],
                key,
                event.source_key,
                event.attempt_id,
            )
        return saved

    def list_events(self, project_id, task_id, after_seq=0, limit=50):
        require(
            type(limit) is int and 1 <= limit <= 100 and type(after_seq) is int and 0 <= after_seq < 2**63
        )
        with self.store.lock:
            self._task(project_id, task_id)
            rows = self._sql(
                """SELECT e.*,l.message_id AS source_message_id FROM collaboration_events e
                              LEFT JOIN collaboration_source_links l ON l.task_id=e.task_id AND l.event_seq=e.seq
                              WHERE e.task_id=? AND e.seq>?
                              ORDER BY seq LIMIT ?""",
                task_id,
                after_seq,
                limit + 1,
            ).fetchall()
            items = [dict(r, payload=json.loads(r["payload"])) for r in rows[:limit]]
            return {
                "items": items,
                "next_seq": items[-1]["seq"] if items else after_seq,
                "has_more": len(rows) > limit,
            }

    def read_evidence(self, project_id, task_id, evidence_id, cursor=None, max_chars=12000):
        require(type(max_chars) is int and 1 <= max_chars <= 30000)
        with self.store.lock:
            self._task(project_id, task_id)
            e = self._one(
                "SELECT * FROM collaboration_evidence WHERE task_id=? AND id=?", task_id, evidence_id
            )
            scope = [project_id, task_id, evidence_id, e["digest"]]
            pos = unpack(cursor, scope).get("offset") if cursor is not None else 0
            require(type(pos) is int and 0 <= pos <= e["chars"])
            if e["cleared"]:
                return dict(e, text="", next_cursor=None)
            end = min(e["chars"], pos + max_chars)
            parts = self._sql(
                """SELECT body FROM collaboration_chunks WHERE evidence_id=?
                               AND part BETWEEN ? AND ? ORDER BY part""",
                evidence_id,
                pos // CHUNK,
                (end - 1) // CHUNK,
            )
            text = "".join(r[0] for r in parts)[pos % CHUNK : pos % CHUNK + max_chars]
            require(len(text) == end - pos, "missing evidence chunk")
            return dict(
                e,
                text=text,
                next_cursor=pack({"scope": scope, "offset": end})
                if end < e["chars"]
                else None,
            )

    def list_tasks(self, project_id, filters=None, cursor=None, limit=50, *, view=None, query_text=""):
        filters = {} if filters is None else filters
        require(
            type(limit) is int
            and 1 <= limit <= 100
            and isinstance(filters, dict)
            and set(filters) <= {"state", "runner"}
        )
        scope = ["collaboration", project_id, filters]
        if view is not None:
            require(
                view in ("board", "history", "completed", "cancelled", "failed") and len(query_text) <= 200
            )
            scope = ["board", project_id, view, digest(query_text)]
        with self.store.lock:
            self.store._project(project_id)
            before = unpack(cursor, scope).get("before") if cursor is not None else 2**63 - 1
            require(type(before) is int and 0 < before < 2**63)
            query = """SELECT t.id,t.seq,t.state,t.execution_state,t.review_state,t.wait_reason,t.revision,
                t.readonly,t.waiting_since,t.created_at,
                t.state_version,t.notification_state,t.integration_state,t.updated_at,t.rework_count,
                json_extract(r.spec,'$.rework_limit') AS rework_limit,
                t.execution_seconds,substr(json_extract(r.spec,'$.goal'),1,256) AS goal,
                json_extract(r.spec,'$.worker_runner') AS runner,json_extract(r.spec,'$.lead_ref.lead_tool') AS lead
                FROM collaboration_tasks t JOIN collaboration_revisions r ON r.task_id=t.id AND r.revision=t.revision
                WHERE t.project_id=? AND t.seq<?"""
            args = [project_id, before]
            for name in ("state", "runner"):
                if name in filters:
                    query += " AND " + name + "=?"
                    args.append(identifier(filters[name]))
            if view == "board":
                query += """ AND (t.state NOT IN ('cancelled','failed','completed')
                    OR (t.state='completed' AND julianday(t.updated_at)>=julianday('now','-7 days')))"""
            elif view == "history":
                query += " AND t.state IN ('completed','cancelled','failed')"
            elif view is not None:
                query += " AND t.state=?"
                args.append(view)
            if query_text:
                query += """ AND (instr(lower(t.id),?) OR instr(lower(json_extract(r.spec,'$.goal')),?)
                               OR instr(lower(lead),?) OR instr(lower(runner),?))"""
                args.extend([query_text.lower()] * 4)
            rows = self._sql(query + " ORDER BY t.seq DESC LIMIT ?", *args, limit + 1).fetchall()
            return {
                "items": [dict(r, column=board_column(r)) for r in rows[:limit]],
                "next_cursor": pack({"scope": scope, "before": rows[limit - 1]["seq"]})
                if len(rows) > limit
                else None,
            }

    def runnable(self):
        with self.store.lock:
            return [
                dict(r)
                for r in self._sql("""SELECT t.project_id,t.id,t.state_version
                FROM collaboration_tasks t JOIN projects p ON p.id=t.project_id
                WHERE p.enabled AND t.state='authorized' AND t.grant_id IS NOT NULL
                AND NOT t.stop_requested AND t.wait_reason IS NULL
                AND NOT EXISTS (SELECT 1 FROM delegation_edges e JOIN collaboration_tasks dep
                    ON dep.id=e.prerequisite WHERE e.child=t.id AND dep.state!='completed')
                AND t.execution_state IN ('idle','rework','recovery') ORDER BY t.seq""")
            ]

    @atomic
    def reconcile_queue(self):
        # Restored approvals and interrupted external effects need an explicit decision.
        for row in self.runnable():
            t = self._task(row["project_id"], row["id"], row["state_version"])
            # No attempt was started. A still-valid project grant survives an ordinary restart.
            scope = self.policy(t["project_id"])
            if (scope and scope["grant_id"] == t["grant_id"] and t["execution_state"] == "idle"
                    and not t["attempt_id"] and not t["occupied"]
                    and scope["policy"].get("mode") in ("semi", "autonomous")):
                try:
                    self._current(t["project_id"], t)
                except (ValueError, OSError):
                    pass
                else:
                    continue
            self._update(t, "queue_recovered", state="proposed", grant_id=None, wait_reason="approval")
        for row in self._sql("""SELECT d.id,t.project_id FROM collaboration_deliveries d
                JOIN collaboration_tasks t ON t.id=d.task_id JOIN projects p ON p.id=t.project_id
                WHERE d.state='pending' AND p.enabled""").fetchall():
            self.update_delivery(row["project_id"], row["id"], "unknown", "interrupted")
        # Never replay writes across a crash between approval and journal creation.
        for row in self._sql("""SELECT * FROM collaboration_tasks WHERE state='active'
                AND review_state='approved' AND NOT readonly AND integration_state='none'
                AND wait_reason IS NULL AND NOT stop_requested""").fetchall():
            self._update(dict(row), "integration_interrupted", wait_reason="integration_unknown")
        for row in self._sql("""SELECT * FROM collaboration_tasks WHERE integration_state='planned'
                AND wait_reason IS NULL AND NOT stop_requested""").fetchall():
            self._update(dict(row), "integration_interrupted", wait_reason="integration_unknown")

    @atomic
    def block_invalid_claim(self, row):
        t = self._task(row["project_id"], row["id"], enabled=False)
        if t["state_version"] == row["state_version"] and t["state"] == "authorized":
            self._update(t, "authorization_changed", state="proposed", grant_id=None, wait_reason="approval")

    def interrupted(self, epoch):
        with self.store.lock:
            return [
                dict(r)
                for r in self._sql(
                    """SELECT t.*,e.pid,e.created,e.elapsed
                FROM collaboration_tasks t LEFT JOIN collaboration_executions e ON e.attempt_id=t.attempt_id
                WHERE t.execution_state IN ('claimed','running') AND t.owner_epoch<>?""",
                    epoch,
                )
            ]

    @atomic
    def pause_claim(self, p, key, epoch, reason, seconds):
        t = self._task(p, key, enabled=False)
        if t["owner_epoch"] != epoch or t["execution_state"] != "claimed":
            return
        return self._update(
            t,
            "preparation_stopped",
            {"reason": identifier(reason)},
            execution_state="error",
            owner_epoch=None,
            wait_reason="execution_error",
            execution_seconds=t["execution_seconds"] + seconds,
        )

    @atomic
    def begin_execution(self, p, key, epoch, revision, workspace):
        t = self._task(p, key)
        last = self._sql(
            """SELECT 1 FROM collaboration_attempts WHERE task_id=? AND revision=? LIMIT 1""", key, revision
        ).fetchone()
        reason = "rework" if t["review_state"] == "changes_requested" else ("recovery" if last else "initial")
        a = self.start_attempt(p, key, reason, revision, epoch)
        spec = self._spec(t)
        self._sql(
            """INSERT INTO collaboration_executions(attempt_id,runner,policy_revision,workspace_id)
            VALUES(?,?,?,?)""",
            a["id"],
            spec["worker_runner"],
            t["policy_revision"],
            workspace,
        )
        review = self._sql(
            """SELECT decision FROM collaboration_reviews r JOIN collaboration_attempts a
            ON a.id=r.attempt_id WHERE a.task_id=? AND a.revision=? ORDER BY r.rowid DESC LIMIT 1""",
            key,
            revision,
        ).fetchone()
        previous = self._sql(
            """SELECT e.native_id FROM collaboration_executions e
            JOIN collaboration_attempts a ON a.id=e.attempt_id WHERE a.task_id=? AND a.revision=?
            AND e.native_id IS NOT NULL ORDER BY a.rowid DESC LIMIT 1""",
            key,
            revision,
        ).fetchone()
        return dict(
            a,
            reason=reason,
            session=previous[0] if previous else None,
            review=json.loads(review[0]) if review else None,
        )

    def execution_current(self, p, key, epoch, revision, attempt=None, *, verify=False):
        with self.store.lock:
            t = self._task(p, key, enabled=False)
            if verify:
                self._current(p, t)
            return (
                t["revision"] == revision
                and t["owner_epoch"] == epoch
                and t["grant_id"]
                and not t["wait_reason"]
                and not t["stop_requested"]
                and (
                    t["execution_state"] == "claimed"
                    if not attempt
                    else t["execution_state"] == "running" and t["attempt_id"] == attempt
                )
            )

    @atomic
    def record_process(self, p, key, attempt, pid, created):
        t = self._task(p, key)
        self._current(p, t)
        require(t["attempt_id"] == attempt and t["execution_state"] == "running" and not t["wait_reason"])
        require(created and type(pid) is int and pid > 0)
        self._sql(
            "UPDATE collaboration_executions SET pid=?,created=? WHERE attempt_id=?", pid, created, attempt
        )

    @atomic
    def record_session(self, p, key, attempt, native, model, allow_new):
        t = self._task(p, key)
        _, policy = self._current(p, t)
        require(t["attempt_id"] == attempt and t["execution_state"] == "running" and not t["wait_reason"])
        e = self._one("SELECT * FROM collaboration_executions WHERE attempt_id=?", attempt)
        expected = "cli-default" if e["runner"] in ("codex", "cursor") else policy.model
        require(model == expected and e["native_id"] in (None, native))
        identifier(native)
        require(
            not self._sql(
                """SELECT 1 FROM collaboration_executions e JOIN collaboration_attempts a
            ON e.attempt_id=a.id WHERE e.runner=? AND e.native_id=? AND (a.task_id<>? OR a.revision<>?)""",
                e["runner"],
                native,
                key,
                t["revision"],
            ).fetchone(),
            "session already used",
        )
        if e["workspace_id"]:
            old = self._sql("SELECT * FROM collaboration_session_bindings WHERE task_id=?", key).fetchone()
            if old and old["native_id"] != native:
                require(allow_new)
                self._sql("DELETE FROM collaboration_session_bindings WHERE task_id=?", key)
                old = None
            self.bind_session(
                p, key, e["runner"], native, old["hub_session_id"] if old else None, e["workspace_id"]
            )
        self._sql(
            "UPDATE collaboration_executions SET native_id=?,model=? WHERE attempt_id=?",
            native,
            model,
            attempt,
        )

    @atomic
    def heartbeat(self, attempt, elapsed):
        self._sql(
            "UPDATE collaboration_executions SET elapsed=max(elapsed,?) WHERE attempt_id=?", elapsed, attempt
        )

    @atomic
    def runner_event(self, p, key, event):
        t = self._task(p, key)
        require(t["attempt_id"] == event.attempt_id and t["execution_state"] == "running")
        if event.kind in ("assistant", "tool_call", "tool_result"):
            old = self._sql(
                """SELECT e.seq,e.kind,v.digest FROM collaboration_events e
                JOIN collaboration_evidence v ON v.id=e.evidence_id
                JOIN collaboration_executions x ON x.attempt_id=e.attempt_id
                JOIN collaboration_executions y ON y.attempt_id=? AND y.native_id=x.native_id
                WHERE e.task_id=? AND e.source_key=? LIMIT 1""",
                event.attempt_id,
                key,
                event.source_key,
            ).fetchone()
            if old:
                require(
                    old["kind"] == event.kind and old["digest"] == digest(redact(event.text)),
                    "replay conflict",
                )
                return False
        return self.append_event(p, key, event)

    @atomic
    def issue_lead(self, p, label, grant):
        import secrets

        self.store._project(p)
        clean(label, 80)
        self._grant(grant, p, "issue_lead", 0, digest(label))
        token = secrets.token_urlsafe(32)
        key = uid()
        self._sql(
            "INSERT INTO collaboration_leads VALUES(?,?,?,?,?,NULL)",
            key,
            p,
            label,
            digest([p, token]),
            utcnow(),
        )
        return dict(id=key, token=token)

    @atomic
    def revoke_lead(self, p, key, grant):
        self.store._project(p)
        self._grant(grant, p, "revoke_lead", 0, key)
        require(
            self._sql(
                """UPDATE collaboration_leads SET revoked_at=? WHERE project_id=? AND id=?
                AND revoked_at IS NULL""",
                utcnow(),
                p,
                key,
            ).rowcount
            == 1
        )
        row = self.policy(p)
        if row and row["policy"].get("mode") in ("semi", "autonomous"):
            revoked = self._one("SELECT token_digest FROM collaboration_leads WHERE project_id=? AND id=?", p, key)
            if revoked["token_digest"] == row["policy"]["approved_lead_digest"]:
                for task in self._sql("""SELECT * FROM collaboration_tasks WHERE project_id=? AND grant_id=?
                        AND state IN ('authorized','active')""", p, row["grant_id"]).fetchall():
                    self._update(dict(task), "lead_revoked", stop_requested=1, grant_id=None, wait_reason="lead_revoked")
        return {"revoked": True}

    def leads(self, p):
        with self.store.lock:
            self.store._project(p)
            return [
                dict(r)
                for r in self._sql(
                    """SELECT id,label,created_at FROM collaboration_leads
                        WHERE project_id=? AND revoked_at IS NULL ORDER BY created_at""",
                    p,
                )
            ]

    def lead_proof(self, p, token, *, key=None, request_id=None):
        import hmac

        with self.store.lock:
            self.store._project(p)
            require(
                token
                and self._sql(
                    """SELECT 1 FROM collaboration_leads WHERE project_id=?
                AND token_digest=? AND revoked_at IS NULL""",
                    p,
                    digest([p, token]),
                ).fetchone(),
                "project lead credential required",
            )
            if key is not None:
                request_id = self._task(p, key)["request_id"]
            identifier(request_id)
            return hmac.digest(token.encode(), encode([p, request_id]).encode(), "sha256").hex()

    @atomic
    def artifact(self, p, key, attempt, kind, text):
        t = self._task(p, key)
        self._current(p, t)
        require(t["attempt_id"] == attempt and kind in ("diff", "test", "feedback", "patch"))
        require(len(text.encode()) <= 8 * 1024 * 1024, "artifact too large")
        body = redact(text)
        eid, _ = self._save_evidence(t, kind, body, False)
        self._sql("INSERT INTO collaboration_artifacts VALUES(?,?,?)", attempt, kind, eid)
        self._event(t, kind, {"redacted": text != body}, evidence=eid)
        return eid

    def board_context(self, p, key, revision):
        """Only recorded policy, rule digest and explicitly linked sessions. No filesystem probes."""
        with self.store.lock:
            spec = self.get_revision(p, key, revision)["spec"]
            grant = self._sql(
                """SELECT policy FROM collaboration_grants WHERE project_id=?
                AND action='configure' AND version=?""",
                p,
                spec["policy_revision"] - 1,
            ).fetchone()
            policy = json.loads(grant[0]) if grant else {}
            checks = dict(policy.get("command_argv", []))
            lead = spec["lead_ref"]
            worker = self._sql(
                """SELECT tool,native_id,hub_session_id FROM collaboration_session_bindings
                WHERE task_id=?""",
                key,
            ).fetchone()
            links = []

            def link(role, tool, native, sid):
                if not (native or sid):
                    return
                session = self._sql(
                    """SELECT s.id FROM sessions s
                    WHERE s.tool=? AND (s.id=? OR (?='' AND s.source_session_id=?))
                    AND (?='' OR s.source_session_id=?)
                    AND EXISTS(SELECT 1 FROM messages m WHERE m.session_id=s.id AND m.project_id=?)
                    LIMIT 2""",
                    tool,
                    sid,
                    sid,
                    native,
                    native,
                    native,
                    p,
                ).fetchall()
                links.append(
                    dict(
                        role=role,
                        tool=tool,
                        native_id=native,
                        session_id=session[0][0] if len(session) == 1 else None,
                    )
                )

            link("lead", lead["lead_tool"], lead["native_thread_id"], lead["hub_session_id"])
            if worker:
                link("worker", worker["tool"], worker["native_id"], worker["hub_session_id"] or "")
            return dict(
                sessions=links,
                policy=dict(
                    model=policy.get("model"),
                    root=policy.get("registered_root"),
                    rules_digest=policy.get("rules_digest"),
                    rework_limit=policy.get("rework_limit"),
                    checks={
                        op: checks[op][-1]
                        for op in spec["allowed_commands"]
                        if op in checks and checks[op][1:5] == ["-I", "-S", "-m", "py_compile"]
                    },
                ),
            )

    def task_detail(self, p, key):
        with self.store.lock:
            t = self.get_task(p, key)
            diff = self._sql(
                """SELECT json_array_length(payload,'$.paths') FROM collaboration_events
                WHERE task_id=? AND attempt_id=? AND source='hub' AND kind='diff_verified'
                ORDER BY seq DESC LIMIT 1""",
                key,
                t["attempt_id"],
            ).fetchone()
            t["changed_file_count"] = diff[0] if diff else None
            t["evidence_refs"] = dict(
                self._sql(
                    "SELECT kind,evidence_id FROM collaboration_artifacts WHERE attempt_id=?", t["attempt_id"]
                )
            )
            row = self._sql(
                "SELECT id FROM collaboration_integrations WHERE task_id=? AND attempt_id=?",
                key,
                t["attempt_id"],
            ).fetchone()
            t["integration_id"] = row[0] if row else None
            t["last_seq"] = self._sql(
                "SELECT max(seq) FROM collaboration_events WHERE task_id=?", key
            ).fetchone()[0]
            return t

    @atomic
    def block_integration(self, p, key, attempt, reason):
        t = self._task(p, key, enabled=False)
        if t["attempt_id"] != attempt:
            return
        # The integration thread has exited. Never leave an abandoned auto-apply
        # journal looking like a live writer after a late checkout change.
        if t["integration_state"] == "planned":
            row = self._sql(
                """SELECT id FROM collaboration_integrations
                   WHERE task_id=? AND attempt_id=? AND state='planned' AND mode='auto_apply'""",
                key,
                attempt,
            ).fetchone()
            if row:
                self.finish_integration(p, row[0], "interrupted", False)
            return
        if not t["stop_requested"] and not t["wait_reason"] and t["state"] == "active":
            self._update(t, "integration_blocked", wait_reason=reason, review_state="invalidated")

    @atomic
    def claim_notice(self, p, key, version, marker):
        t = self._task(p, key)
        if t["state_version"] != version:
            return False
        return (
            self._sql(
                "INSERT OR IGNORE INTO collaboration_notices VALUES(?,?,?,?)",
                key,
                marker,
                "unknown",
                utcnow(),
            ).rowcount
            == 1
        )

    @atomic
    def finish_notice(self, p, key, marker, outcome):
        t = self._task(p, key, enabled=False)
        self._sql(
            "UPDATE collaboration_notices SET state=? WHERE task_id=? AND marker=?", outcome, key, marker
        )
        self._event(t, "notice", dict(marker=marker, status=outcome))

    def notice_candidates(self):
        with self.store.lock:
            return [
                dict(r)
                for r in self._sql("""SELECT t.project_id,t.id,t.state_version FROM collaboration_tasks t
                JOIN projects p ON p.id=t.project_id WHERE p.enabled AND t.state NOT IN ('completed','cancelled')
                AND (t.state IN ('proposed','failed') OR t.wait_reason IS NOT NULL OR t.review_state='pending'
                    OR t.integration_state='applied_validated' OR (t.readonly AND t.review_state='approved'))
                AND NOT EXISTS (SELECT 1 FROM collaboration_notices n WHERE n.task_id=t.id
                    AND n.marker=t.id||':'||t.state_version) ORDER BY t.seq LIMIT 32""")
            ]
