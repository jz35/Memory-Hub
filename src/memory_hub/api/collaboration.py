"""Shared service boundary. Transport registration belongs to the MCP and UI stages.

The lead channel must keep a high-entropy per-task capability out of prompts,
logs and worker environments. It proves possession, not a human approval.
Only accept ASGI scope from the local authenticated browser handler.
"""

import secrets

from ..integrations.collaboration_policy import digest, require, verify_local_grant
from .read import read_store


class CollaborationAPI:
    def __init__(self, runtime, browser):
        self.runtime = runtime
        self.browser = browser
        self.tasks = runtime.store.collaboration

    def get(self, project_id, task_id):
        return read_store(self.runtime, "get_collaboration_task", project_id, task_id)

    def proof(self, project_id, token, **scope):
        return self.tasks.lead_proof(project_id, token, **scope)

    def revision(self, project_id, task_id, revision):
        return read_store(self.runtime, "get_collaboration_revision", project_id, task_id, revision)

    def list_tasks(self, project_id, **options):
        return read_store(self.runtime, "list_collaboration_tasks", project_id, **options)

    def events(self, project_id, task_id, **options):
        return read_store(self.runtime, "list_collaboration_events", project_id, task_id, **options)

    def evidence(self, project_id, task_id, evidence_id, **options):
        return read_store(
            self.runtime, "read_collaboration_evidence", project_id, task_id, evidence_id, **options
        )

    def configure(self, scope, project_id, policy, expected_revision):
        grant = verify_local_grant(
            self.browser, scope, project_id, "configure", expected_revision, digest(policy)
        )
        return self.tasks.configure_project(project_id, policy, grant, expected_revision)

    def approve(self, scope, project_id, task_id, expected_version):
        grant = verify_local_grant(self.browser, scope, project_id, "approve", expected_version, task_id)
        return self.tasks.approve_task(project_id, task_id, grant, expected_version)

    def local_cancel(self, scope, project_id, task_id, expected_version):
        verify_local_grant(self.browser, scope, project_id, "cancel", expected_version, task_id)
        return self.tasks.request_cancel(project_id, task_id, expected_version)

    @staticmethod
    def _proof(project_id, proof):
        require(isinstance(proof, str) and 32 <= len(proof) <= 128, "missing lead capability")
        return digest([project_id, proof])

    def propose(self, project_id, spec, request_id, proof, *, token=None):
        return self.tasks.create_task(
            project_id, spec, request_id, lead_digest=self._proof(project_id, proof),
            credential_digest=digest([project_id, token]) if token else ""
        )

    def _lead(self, project_id, task_id, proof):
        with self.runtime.store.lock:
            task = self.tasks._task(project_id, task_id)
            require(
                secrets.compare_digest(task["lead_digest"], self._proof(project_id, proof)),
                "lead capability mismatch",
            )

    def revise(self, project_id, task_id, spec, expected_version, proof):
        self._lead(project_id, task_id, proof)
        return self.tasks.revise_task(project_id, task_id, spec, expected_version)

    def review(self, project_id, task_id, decision, expected_version, proof):
        return self.tasks.record_review_result(
            project_id,
            task_id,
            decision,
            expected_version,
            authorize=lambda: self._lead(project_id, task_id, proof),
        ).task

    def cancel(self, project_id, task_id, expected_version, proof):
        self._lead(project_id, task_id, proof)
        return self.tasks.request_cancel(project_id, task_id, expected_version)

    def confirm(self, project_id, task_id, code_digest, feedback_ref, expected_version, proof):
        self._lead(project_id, task_id, proof)
        return self.tasks.mark_feedback_complete(
            project_id, task_id, code_digest, feedback_ref, expected_version
        )
