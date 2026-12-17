"""Lead review, guarded local integration and explicit final acknowledgement."""

import asyncio
import hashlib
import math
from pathlib import Path
import tempfile
from threading import Event
import time

from ..collaboration_models import TERMINAL
from .automatic_review import AutomaticReview, codex_review
from .collaboration_policy import clean, digest, encode, require
from .notifications import NotificationService
from .runner_tools import RunnerTools
from .task_workspace import checked_path, read_file
from .workspace_integration import WorkspaceIntegration, check_source, repo_lock, state


class CollaborationLoop:
    def __init__(self, worker, notifications=None, *, reviewer=codex_review, review_slots=2):
        self.worker = worker
        self.c = worker.c
        self.manager = worker.manager
        self.integration = WorkspaceIntegration(self.manager, self.validate)
        self.notifications = notifications or NotificationService(self.c)
        self.pending = set()
        self.closing = asyncio.Event()
        self.monitor = None
        self.reviewer = AutomaticReview(self, reviewer)
        self.review_cancel = Event()
        require(type(review_slots) is int and 1 <= review_slots <= 8)
        self.review_slots = review_slots
        self.review_monitors = []
        self.waiters = set()

    async def start(self):
        loop = asyncio.get_running_loop()
        self.signals = [asyncio.Event() for _ in range(self.review_slots + 1)]

        def wake():
            if not loop.is_closed():
                loop.call_soon_threadsafe(signal_all)

        def signal_all():
            self.worker.wake.set()
            for event in self.signals:
                event.set()

        self.wake = wake
        with self.c.listener_lock:
            self.c.commit_hooks.add(wake)
        self.monitor = asyncio.create_task(self._scan())
        self.review_monitors = [asyncio.create_task(self._scan_reviews(event)) for event in self.signals[1:]]

    async def _scan_reviews(self, signal):
        while not self.closing.is_set():
            try:
                signal.clear()
                await asyncio.to_thread(self.reviewer.step, self.review_cancel)
            except Exception as exc:
                await asyncio.to_thread(self.c.store.diagnostic, "collaboration-review", "error", type(exc).__name__)
            try:
                await asyncio.wait_for(signal.wait(), 1)
            except TimeoutError:
                pass

    async def _scan(self):
        while not self.closing.is_set():
            try:
                self.signals[0].clear()
                await asyncio.to_thread(self.notifications.scan)
            except Exception as exc:
                self.c.store.diagnostic("collaboration-notices", "error", type(exc).__name__)
            try:
                await asyncio.wait_for(self.signals[0].wait(), 1)
            except TimeoutError:
                pass

    def request_stop(self):
        self.closing.set()
        self.review_cancel.set()
        self.notifications.stopping.set()
        if self.monitor:
            with self.c.listener_lock:
                self.c.commit_hooks.discard(self.wake)
            self.wake()
        for waiter in self.waiters:
            waiter.set()

    async def stop(self):
        self.request_stop()
        if self.monitor:
            await self.monitor
        await asyncio.gather(*self.review_monitors)
        await asyncio.gather(*self.pending, return_exceptions=True)

    async def _perform(self, fn, *args):
        # A disconnected HTTP caller cannot abandon an in-flight journal write.
        require(not self.closing.is_set())
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        self.pending.add(task)

        def complete(done):
            self.pending.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(complete)
        return await asyncio.shield(task)

    def detail(self, p, key):
        t = self.c.task_detail(p, key)
        t["resume_summary"] = self.notifications.summary(t)
        require(len(encode(t)) <= 200000, "task response too large")
        return t

    async def wait(self, p, key, expected_version=None, timeout_s=60):
        require(type(timeout_s) in (int, float) and 0 <= timeout_s <= 60)
        require(expected_version is None or type(expected_version) is int)
        deadline = time.monotonic() + timeout_s
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()

        def signal():
            try:
                loop.call_soon_threadsafe(changed.set)
            except RuntimeError:
                pass  # A disconnected MCP client's loop has already closed.

        # Subscribe before reading so a concurrent commit cannot be missed.
        with self.c.listener_lock:
            self.c.listeners.setdefault(key, set()).add(signal)
        self.waiters.add(changed)
        try:
            while True:
                changed.clear()
                t = await asyncio.to_thread(self.detail, p, key)
                v = t["state_version"]
                if (t["state"] in TERMINAL or
                        (expected_version is not None and v != expected_version) or
                        (expected_version is None and (t["wait_reason"] or t["state"] == "proposed"
                                                      or t["review_state"] in ("pending", "approved")))):
                    return dict(t, timed_out=False, resume_version=v)
                expected_version = v
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self.closing.is_set():
                    return dict(t, timed_out=True, resume_version=v)
                try:
                    await asyncio.wait_for(changed.wait(), min(5, remaining))
                except TimeoutError:
                    pass
        finally:
            self.waiters.discard(changed)
            with self.c.listener_lock:
                listeners = self.c.listeners[key]
                listeners.discard(signal)
                if not listeners:
                    del self.c.listeners[key]

    def result(self, p, key):
        with self.c.store.lock:
            task = self.detail(p, key)
            result = {name: task[name] for name in (
                "id", "project_id", "state", "state_version", "revision", "attempt_id",
                "review_state", "integration_state", "execution_state", "wait_reason",
                "code_digest", "evidence_refs", "resume_summary", "last_seq"
            )}
            # A review or wait finding is an event, not a Worker artifact.
            refs = result["evidence_refs"]
            review = self.c._sql("""SELECT evidence_id FROM collaboration_events
                WHERE task_id=? AND revision=? AND attempt_id=? AND source='hub'
                AND kind IN ('review','waiting') AND evidence_id IS NOT NULL ORDER BY seq DESC LIMIT 1""",
                key,task["revision"],task["attempt_id"]).fetchone()
            if review:
                refs["review"] = review[0]
            for kind in ("report", "test", "feedback","review"):
                ref = task["evidence_refs"].get(kind)
                if ref:
                    page = self.c.read_evidence(p, key, ref, max_chars=8192)
                    result[kind] = {k: page[k] for k in ("text","next_cursor","cleared","truncated","digest")}
            job = self.c._sql("""SELECT phase,retries,next_run,error FROM collaboration_review_jobs
                                WHERE attempt_id=?""",task["attempt_id"]).fetchone()
            result["auto_review"] = dict(job) if job else None
            require(len(encode(result)) <= 200000)
            return result

    async def review(self, p, key, decision, version, authorize=None):
        result = await self._perform(self._review, p, key, decision, version, authorize)
        if decision.verdict == "changes_requested":
            self.worker.wake.set()
        return result

    def _review(self, p, key, decision, version, authorize):
        with self.c.store.transaction():
            if authorize:
                authorize()
            prior = self.c._sql(
                "SELECT 1 FROM collaboration_reviews WHERE id=?", decision.review_id
            ).fetchone()
            if not prior:
                require(decision.validation_refs and len(decision.validation_refs) <= 100)
                for ref in decision.validation_refs:
                    self.c._one(
                        """SELECT seq FROM collaboration_events WHERE task_id=? AND attempt_id=?
                                    AND evidence_id=? AND revision=?""",
                        key,
                        decision.attempt_id,
                        ref,
                        decision.revision,
                    )
            t = self.c.record_review(p, key, decision, version)
            if prior:
                return self.detail(p, key)
        if decision.verdict == "approved" and not t["readonly"] and not t["wait_reason"]:
            try:
                w = self.manager.load(p, key)
                commands = t["spec"]["allowed_commands"]
                self.integration.apply_integration(w, commands)
            except Exception:
                self.c.block_integration(p, key, decision.attempt_id, "integration_failed")
        return self.detail(p, key)

    def accept_changes(self, p, key, version, grant):
        with self.c.store.transaction():
            t = self.c._task(p, key, version)
            self.c._current(p, t)
            require(t["wait_reason"] == "accept_changes" and t["review_state"] == "approved")
            self.c._grant(grant, p, "accept_changes", version, key)
            self.c._update(t, "accept_changes", wait_reason=None)
        try:
            w = self.manager.load(p, key)
            self.integration.apply_integration(w, self.c.get_task(p, key)["spec"]["allowed_commands"])
        except Exception:
            self.c.block_integration(p, key, t["attempt_id"], "integration_failed")
        return self.detail(p, key)

    def validate(self, w, plan):
        p, key = w.project, w.task
        t = self.c.get_task(p, key)
        policy = self.c.policy(p)["policy"]
        bindings = dict(policy["command_argv"])
        start = time.monotonic()
        budget = min(policy["attempt_seconds"], policy["total_seconds"] - t["execution_seconds"])

        def remaining():
            return budget - (time.monotonic() - start)

        def check():
            with self.c.store.lock:
                current = self.c._task(p, key)
                self.c._current(p, current)
                require(
                    current["integration_state"] == "planned"
                    and current["attempt_id"] == t["attempt_id"]
                    and current["code_digest"] == plan["code_digest"]
                    and remaining() > 0
                )
            return True

        if not plan["commands"]:
            return False
        try:
            with tempfile.TemporaryDirectory(dir=self.manager.base) as tmp:
                root = Path(tmp)
                tools = RunnerTools(root, t["spec"]["allowed_paths"], bindings, check, remaining=remaining)
                for op in plan["commands"]:
                    check()
                    argv = bindings[op]
                    name = argv[-1]
                    require(name in tools.paths)
                    dest = checked_path(root, name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(read_file(Path(w.snapshot.root), name))
                    begin = time.monotonic()
                    code = -1
                    try:
                        code = 0 if tools.call("run", {"operation": op}) == "exit 0" else 1
                    finally:
                        elapsed = math.ceil(time.monotonic() - begin)
                        if plan["mode"] == "patch_only":
                            self.c.record_patch_check(p, key, t["state_version"], op, code, elapsed)
                        else:
                            self.c.record_command(p, key, op, code, elapsed, "validate")
                    if code:
                        return False
                return check()
        except (OSError, ValueError, TypeError, KeyError):
            return False

    def patch(self, p, key):
        j = self.c.journal(p, key)
        plan = j["plan"]
        require(plan["mode"] == "patch_only")
        path = self.manager.base / ("patch-" + j["workspace_id"]) / "changes.patch"
        require(path.resolve() == path and path.is_file() and path.stat().st_nlink == 1)
        require(hashlib.sha256(path.read_bytes()).hexdigest() == plan["patch_digest"])
        return path

    async def accept_patch(self, p, key, version, grant):
        return await self._perform(self._accept_patch, p, key, version, grant)

    def _accept_patch(self, p, key, version, grant):
        w = self.manager.load(p, key)
        with repo_lock(w):
            t = self.detail(p, key)
            require(t["state_version"] == version and t["wait_reason"] == "patch_confirmation")
            j = self.c.journal(p, key)
            plan = j["plan"]
            grant.check(p, "patch", version, j["integration_id"])
            self.patch(p, key)
            check_source(w, plan)
            root = Path(w.snapshot.root)
            require(state(root, plan["after"]) == plan["after"], "补丁内容尚未匹配，请先在原工作区核对。")
            ok = self.validate(w, plan)
            check_source(w, plan)
            observed = state(root, plan["after"])
            with self.c.store.transaction():
                current = self.c._task(p, key, version)
                self.c._current(p, current)
                require(
                    current["wait_reason"] == "patch_confirmation"
                    and current["attempt_id"] == t["attempt_id"]
                )
                self.c.finish_integration(p, j["integration_id"], digest(observed), ok, grant)
            return self.detail(p, key)

    async def confirm(self, p, key, integration_id, code, summary, version, authorize=None):
        return await self._perform(self._confirm, p, key, integration_id, code, summary, version, authorize)

    def _confirm(self, p, key, integration_id, code, summary, version, authorize):
        if authorize:
            authorize()
        clean(summary, 8192)
        t = self.detail(p, key)
        require(
            t["state_version"] == version
            and t["review_state"] == "approved"
            and t["code_digest"] == code
            and t["integration_id"] == integration_id
            and not t["wait_reason"]
        )
        if not t["readonly"]:
            require(t["integration_state"] == "applied_validated")
            w = self.manager.load(p, key)
            with repo_lock(w):
                plan = self.c.journal(p, key)["plan"]
                try:
                    check_source(w, plan)
                    require(
                        plan["code_digest"] == code
                        and state(Path(w.snapshot.root), plan["after"]) == plan["after"],
                        "integrated code changed",
                    )
                except (OSError, ValueError):
                    self.c.block_integration(p, key, t["attempt_id"], "integrated_code_changed")
                    raise
                return self._complete(p, key, t, summary, authorize)
        return self._complete(p, key, t, summary, authorize)

    def _complete(self, p, key, t, summary, authorize):
        with self.c.store.transaction():
            if authorize:
                authorize()
            current = self.c._task(p, key)
            if current["state"] == "completed" and current["attempt_id"] == t["attempt_id"]:
                return self.detail(p,key)
            ref = self.c.artifact(p, key, t["attempt_id"], "feedback", summary)
            self.c.mark_feedback_complete(p, key, t["code_digest"], ref, t["state_version"])
            return self.detail(p, key)
