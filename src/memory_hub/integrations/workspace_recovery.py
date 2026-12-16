"""Classify interrupted writes without replay. Retire only verified managed worktrees."""

from datetime import datetime, timedelta
from pathlib import Path
import subprocess

from .collaboration_policy import require
from .task_workspace import entries, file_names, git, inspect_checkout, scan, tree_from_bytes
from .workspace_integration import check_source, repo_lock, state


class WorkspaceRecovery:
    def __init__(self, manager, session_active=None):
        self.m = manager
        self.c = manager.c
        # Without a live runner registry a bound session is conservatively busy.
        self.session_active = session_active or self.c.has_workspace_session

    def reconcile_integration(self, w):
        with repo_lock(w):
            j = self.c.journal(w.project, w.task)
            require(w.id == j["workspace_id"])
            plan = j["plan"]
            if plan["mode"] == "patch_only":
                return "patch_only"
            try:
                self.m.verify(w)
                check_source(w, plan)
                actual = state(Path(w.snapshot.root), plan["after"])
            except (OSError, ValueError, subprocess.SubprocessError):
                return "other"
            if actual == plan["after"]:
                return "after"
            if actual == plan["before"]:
                return "before"
            if all(value in (plan["before"][name], plan["after"][name]) for name, value in actual.items()):
                return "mixed"
            return "other"

    def inspect_retention(self, w, now):
        try:
            task = self.c.get_task(w.project, w.task)
            if (
                task["state"] != "completed"
                or task["integration_state"] != "applied_validated"
                or now - datetime.fromisoformat(task["updated_at"]) < timedelta(days=7)
                or self.session_active(w.id)
            ):
                return False
            journal = self.c.journal(w.project, w.task)
            if not (
                journal["workspace_id"] == w.id
                and journal["finished_at"]
                and journal["state"] == "applied_validated"
                and journal["plan"]["code_digest"] == task["code_digest"]
            ):
                return False
            self.m.verify(w)
            if entries(w.path) != entries(w.path, w.base_commit):
                return False
            return self.m.collect_task_diff(w, retention=True).code_digest == task["code_digest"]
        except (ValueError, OSError, subprocess.SubprocessError):
            return False

    def cleanup_workspace(self, w, now):
        with repo_lock(w):
            require(self.inspect_retention(w, now), "workspace must be retained")
            plan = self.c.journal(w.project, w.task)["plan"]
            expected = {k: v for k, v in {**w.snapshot.entries, **plan["after"]}.items() if v}
            records, content = scan(w.path, file_names(w.path), expected)
            require(records == expected)
            tree = tree_from_bytes(w.path, records, content)
            commit = (
                git(w.path, "commit-tree", tree, "-p", w.base_commit, "-m", "Retain reviewed task changes")
                .decode()
                .strip()
            )
            require(self.inspect_retention(w, now), "workspace changed")
            git(w.path, "update-ref", "refs/heads/mh/" + w.task, commit, w.base_commit)
            git(w.path, "read-tree", commit)
            require(inspect_checkout(w.path) == (w.snapshot.common, w.git_dir, commit, "mh/" + w.task))
            require(
                scan(w.path, file_names(w.path), expected)[0] == expected and not self.session_active(w.id)
            )
            root = Path(w.snapshot.root)
            require(inspect_checkout(root)[0] == w.snapshot.common)
            git(root, "worktree", "remove", str(w.path))
            self.c.mark_cleaned(w.project, w.task, w.id)
