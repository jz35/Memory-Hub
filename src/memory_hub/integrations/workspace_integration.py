"""Review-bound integration with a durable intent before the first replacement."""

from dataclasses import dataclass
from pathlib import Path
import os
import threading
import tempfile
import hashlib

from .collaboration_policy import digest, encode, require
from .task_workspace import (
    checked_path,
    describe,
    git,
    index_digest,
    inspect_checkout,
    mode_at,
    read_file,
    tree_from_bytes,
    worker_entry,
    entries,
)

# P1 also holds a database-level writer reservation for the entire task.
_locks = {}


def repo_lock(w):
    return _locks.setdefault(w.snapshot.common, threading.RLock())


@dataclass(frozen=True)
class IntegrationResult:
    status: str
    patch: Path | None = None


def state(root, reference):
    result = {}
    for name, entry in reference.items():
        data = read_file(root, name)
        default = entry[0] if entry else "100644"
        result[name] = None if data is None else describe(data, mode_at(root / name, default))
    return result


def check_source(w, plan):
    common, gd, head, branch = inspect_checkout(Path(w.snapshot.root))
    require(
        common == w.snapshot.common
        and (head, branch) == (plan["head"], plan["branch"])
        and index_digest(gd) == plan["index"],
        "source checkout changed",
    )


def replace_file(root, name, expected, body, verify):
    dest = checked_path(root, name)

    def guard():
        verify()
        require(state(root, {name: expected})[name] == expected, "user changed file")

    guard()
    if body is None:
        dest.unlink()
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
        tmp = Path(out.name)
        out.write(body)
        out.flush()
        os.fsync(out.fileno())
    try:
        if expected:
            tmp.chmod(dest.stat().st_mode & 0o777)
        else:
            tmp.chmod(0o644)
        guard()
        if expected:
            os.replace(tmp, dest)
        elif os.name == "nt":
            os.rename(tmp, dest)  # Windows rename fails if the target already exists.
        else:
            # A racing creator must never get overwritten.
            os.link(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


class WorkspaceIntegration:
    def __init__(self, manager, validator=None):
        self.m = manager
        self.c = manager.c
        self.validator = validator

    def plan_integration(self, w, commands):
        t, policy = self.c.workspace_context(w.project, w.task)
        require(t["review_state"] == "approved" and t["integration_state"] == "none")
        require(
            commands
            and isinstance(commands, (list, tuple))
            and set(commands) <= dict(policy.command_argv).keys()
            and set(commands) <= set(t["spec"]["allowed_commands"]),
            "validation required",
        )
        delta = self.m.collect_task_diff(w)
        require(delta.changes and delta.code_digest == t["code_digest"], "reviewed code changed")
        snap = w.snapshot
        root = Path(snap.root)
        common, gd, head, branch = inspect_checkout(root)
        require(common == snap.common, "wrong repository")
        index = index_digest(gd)
        reasons = []
        if (head, branch, index) != (snap.head, snap.branch, snap.index_digest):
            reasons.append("checkout_changed")
        before = {n: snap.entries.get(n) for n in delta.changes}
        bodies = {}
        images = {}
        worker_index = entries(w.path)
        for name, after in delta.changes.items():
            old = before[name]
            mode, data = worker_entry(w.path, name, worker_index, snap.entries)
            require(describe(data, mode) == after, "worker changed file")
            if mode in ("120000", "160000"):
                reasons.append("special_entry")
            if data is not None:
                bodies[name] = data
            try:
                previous = read_file(root, name)
            except ValueError:
                reasons.append("unsupported_destination")
                continue
            if (
                state(root, {name: old})[name] != old
                or describe(previous, old[0] if old else "100644") != old
            ):
                reasons.append("concurrent_change")
                continue
            images[name] = previous
            if any(
                b"\0" in item or item.decode("utf-8", "ignore").encode() != item
                for item in (previous or b"", data or b"")
            ):
                reasons.append("binary")
            if old and after and old[0] != after[0] or not old and after and after[0] != "100644":
                reasons.append("mode")
            if name in snap.staged:
                staged = snap.index.get(name)
                if previous is None or not staged:
                    reasons.append("mixed_index")
                else:
                    blob = b"blob " + str(len(previous)).encode() + b"\0" + previous
                    if (
                        hashlib.new("sha1" if len(staged[1]) == 40 else "sha256", blob).hexdigest()
                        != staged[1]
                        or old[0] != staged[0]
                    ):
                        reasons.append("mixed_index")
        plan = dict(
            head=head,
            branch=branch,
            index=index,
            before=before,
            after=delta.changes,
            code_digest=delta.code_digest,
            commands=list(commands),
            reasons=sorted(set(reasons)),
            mode="patch_only" if reasons else "auto_apply",
        )
        return plan, images, bodies, t["state_version"]

    def patch_bytes(self, w, plan, bodies):
        # Build a tree from reviewed bytes so the patch excludes all pre-existing edits.
        records = {**w.snapshot.entries, **plan["after"]}
        records = {n: e for n, e in records.items() if e}
        content = {n: bodies[n] if n in bodies else read_file(w.path, n) for n in records}
        require(all(describe(content[n], e[0]) == e for n, e in records.items()), "patch changed")
        tree = tree_from_bytes(w.path, records, content)
        patch = git(
            w.path,
            "diff-tree",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--binary",
            "--full-index",
            "-p",
            w.base_commit,
            tree,
        )
        require(patch, "empty patch")
        return patch

    def export_patch(self, w, plan, bodies):
        patch = self.patch_bytes(w, plan, bodies)
        plan["patch_digest"] = hashlib.sha256(patch).hexdigest()
        folder = self.m.base / ("patch-" + w.id)
        folder.mkdir()
        path = folder / "changes.patch"
        with path.open("xb") as out:
            out.write(patch)
        with path.with_suffix(".json").open("x", encoding="utf-8") as out:
            out.write(encode(plan))
        return path

    def apply_integration(self, w, commands):
        with repo_lock(w):
            plan, images, bodies, version = self.plan_integration(w, commands)
            patch = None
            if plan["mode"] == "patch_only":
                patch = self.export_patch(w, plan, bodies)
            else:
                # Materialize and verify the proposed result away from the source checkout.
                with tempfile.TemporaryDirectory(dir=self.m.base) as tmp:
                    preview = Path(tmp)
                    for name, body in bodies.items():
                        dest = checked_path(preview, name)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(body)
                        if plan["after"][name][0] == "100755":
                            dest.chmod(0o755)
                    require(state(preview, plan["after"]) == plan["after"])
            iid = self.c.start_journal(w.project, w.task, w.id, plan, images, version)
            if patch:
                return IntegrationResult("patch_only", patch)
            self.m.fault("planned")
            return self._write(w, iid, plan, bodies)

    def resume_integration(self, w):
        """Explicit continuation only for a completely untouched, still-approved plan."""
        with repo_lock(w):
            j = self.c.journal(w.project, w.task)
            plan = j["plan"]
            require(
                j["state"] == "planned"
                and j["workspace_id"] == w.id
                and not j["writes"]
                and plan["mode"] == "auto_apply",
                "manual reconciliation required",
            )
            delta = self.m.collect_task_diff(w)
            require(delta.code_digest == plan["code_digest"] and delta.changes == plan["after"])
            bodies = {}
            for name, entry in delta.changes.items():
                if entry:
                    body = read_file(w.path, name)
                    require(describe(body, entry[0]) == entry)
                    bodies[name] = body
            return self._write(w, j["integration_id"], plan, bodies)

    def _write(self, w, iid, plan, bodies):
        root = Path(w.snapshot.root)

        def guard():
            t, _ = self.c.workspace_context(w.project, w.task)
            require(t["integration_state"] == "planned" and t["code_digest"] == plan["code_digest"])
            check_source(w, plan)

        try:
            guard()
            require(state(root, plan["before"]) == plan["before"], "concurrent edit")
            for name, expected in plan["before"].items():
                self.m.fault("before_write")
                replace_file(root, name, expected, bodies.get(name), guard)
                self.m.fault("written")
                self.c.record_write(iid, name)
            self.m.fault("applied")
            return self.verify_integration(w)
        except (ValueError, OSError):
            self.c.close_cancelled_integration(w.project, w.task, iid)
            raise

    def verify_integration(self, w):
        with repo_lock(w):
            j = self.c.journal(w.project, w.task)
            plan = j["plan"]
            require(j["workspace_id"] == w.id and j["state"] == "planned" and plan["mode"] == "auto_apply")
            self.m.verify(w)
            root = Path(w.snapshot.root)
            check_source(w, plan)
            require(state(root, plan["after"]) == plan["after"], "unexpected checkout content")
            scope = {**w.snapshot.entries, **plan["after"]}
            before = state(root, scope)
            ok = (
                self.validator(w, plan)
                if self.validator
                else self.m.run_commands(w, plan["commands"], "validate")
            )
            check_source(w, plan)
            observed = state(root, plan["after"])
            ok = ok and before == state(root, scope)
            result = self.c.finish_integration(w.project, j["integration_id"], digest(observed), ok)
            return IntegrationResult(result["integration_state"] if result else "stopped")
