"""Run approved attempts outside the event loop, preserving store ownership fences."""

import asyncio
from dataclasses import dataclass, field, replace
import math
import subprocess
from pathlib import Path
from threading import Event
import time
from uuid import uuid4

from ..collaboration_models import RunResult, ExecutionPolicy
from .agent_runner import RunCancelled
from .collaboration_policy import digest, encode, require, resolve_rules, rules_digest
from .process_control import process_identity
from .runner_tools import RunnerTools
from .task_workspace import read_file
from .worker_runner import RunContext
from .workspace_integration import WorkspaceIntegration


@dataclass
class Job:
    project: str
    key: str
    revision: int
    started: float
    budget: int
    cancel: Event = field(default_factory=Event)
    attempt: str | None = None
    reason: str = ""
    task: asyncio.Task | None = None
    heartbeat: int = 0
    context: RunContext | None = None
    runner: object | None = None


class CollaborationWorker:
    def __init__(self, store, manager, registry, clock=time.monotonic, *, agent_registry=None):
        self.c = store.collaboration
        self.manager = manager
        self.registry = registry
        self.agent_registry = agent_registry
        self.clock = clock
        self.epoch = uuid4().hex
        self.jobs = {}
        self.closing = False
        self.paused = False
        self.loop = None
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.unconfirmed = False

    def _resolve_execute(self, name: str):
        if self.agent_registry is not None and self.agent_registry.has_execute(name):
            return self.agent_registry.get_execute(name)
        from ..modules.agents.public import RunnerExecuteAdapter

        return RunnerExecuteAdapter(name, self.registry.resolve(name))

    async def start(self):
        require(self.loop is None and not self.closing)
        self.c.reconcile_queue()
        await self.recover()
        self.loop = asyncio.create_task(self._loop())

    async def _loop(self):
        while not self.closing:
            try:
                await self.tick()
            except Exception as exc:
                await asyncio.to_thread(self.c.store.diagnostic, "collaboration-worker", "error", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), 0.25)
            except TimeoutError:
                pass
            self.wake.clear()

    async def recover(self):
        self.unconfirmed = False
        for row in self.c.interrupted(self.epoch):
            p, key = row["project_id"], row["id"]
            if row["execution_state"] == "claimed":
                self.c.pause_claim(p, key, row["owner_epoch"], "interrupted", 0)
                continue
            if row["pid"]:
                try:
                    alive = await asyncio.to_thread(process_identity, row["pid"]) == row["created"]
                except (OSError, subprocess.SubprocessError):
                    alive = True
                if alive:
                    # Without a live owner handle, never signal a process by PID.
                    self.unconfirmed = True
                    with self.c.store.transaction():
                        t = self.c._task(p, key, enabled=False)
                        if not t["wait_reason"] and not t["stop_requested"]:
                            self.c._update(t, "process_unconfirmed", wait_reason="process_unconfirmed")
                    continue
            with self.c.store.lock:
                a = self.c._one("SELECT revision FROM collaboration_attempts WHERE id=?", row["attempt_id"])
            self.c.finish_attempt(
                p,
                row["attempt_id"],
                RunResult(None, True, "interrupted", "", row["elapsed"] or 0, False),
                a["revision"],
            )

    def _claim(self, row):
        p, key = row["project_id"], row["id"]
        with self.c.store.transaction():
            if self.paused or self.closing:
                return None
            if not self.c.claim_task(p, key, row["state_version"], self.epoch):
                return None
            t = self.c.get_task(p, key)
            policy = self.c.child_policy(key, ExecutionPolicy(**self.c.policy(p)["policy"]))
            return Job(
                p,
                key,
                t["revision"],
                self.clock(),
                min(policy.attempt_seconds, policy.total_seconds - t["execution_seconds"]),
            )

    def _interrupt(self, job, reason):
        if job.reason:
            return
        job.reason = reason
        job.cancel.set()
        if job.runner is not None and job.attempt and hasattr(job.runner, "cancel"):
            job.runner.cancel(job.attempt)
        elif job.context and hasattr(job.runner, "interrupt"):
            job.runner.interrupt(job.context)

    async def tick(self):
        async with self.lock:
            if self.unconfirmed:
                await self.recover()
            for key, job in list(self.jobs.items()):
                if job.task.done():
                    del self.jobs[key]
                    job.task.result()
                    continue
                elapsed = self.clock() - job.started
                if elapsed >= job.budget:
                    self._interrupt(job, "timeout")
                elif not await asyncio.to_thread(self._current, job):
                    self._interrupt(job, "stopped")
                elif job.attempt and int(elapsed) > job.heartbeat:
                    job.heartbeat = int(elapsed)
                    await asyncio.to_thread(self.c.heartbeat, job.attempt, job.heartbeat)
            if self.closing or len(self.jobs) >= 2:
                return
            for row in await asyncio.to_thread(self.c.runnable):
                if self.closing or len(self.jobs) >= 2:
                    break
                if row["id"] in self.jobs:
                    continue
                try:
                    job = await asyncio.to_thread(self._claim, row)
                except (OSError, ValueError):
                    await asyncio.to_thread(self.c.block_invalid_claim, row)
                    continue
                if job:
                    self.jobs[job.key] = job
                    if self.closing:
                        self._interrupt(job, "shutdown")
                    job.task = asyncio.create_task(asyncio.to_thread(self.execute_attempt, job))
                    job.task.add_done_callback(lambda _: self.wake.set())

    def _current(self, job):
        with self.c.store.lock:
            return self.c.execution_current(job.project, job.key, self.epoch, job.revision, job.attempt)

    async def cancel(self, p, key, version=None):
        with self.c.store.transaction():
            t = self.c.get_task(p, key)
            result = self.c.request_cancel(p, key, t["state_version"] if version is None else version)
        if job := self.jobs.get(key):
            self._interrupt(job, "cancelled")
        return result

    async def continue_task(self, p, key, version):
        t = self.c.resume_task(p, key, version)
        self.wake.set()
        return t

    async def drain(self):
        async with self.lock:
            jobs = list(self.jobs.values())
            outcomes = await asyncio.gather(*(job.task for job in jobs), return_exceptions=True)
            for job in jobs:
                self.jobs.pop(job.key, None)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

    def request_stop(self):
        self.closing = True
        self.wake.set()
        for job in list(self.jobs.values()):
            self._interrupt(job, "shutdown")

    async def stop(self):
        self.request_stop()
        if self.loop:
            await self.loop
        await self.drain()

    def execute_attempt(self, job):
        p, key = job.project, job.key
        result = RunResult(None, True, "execution_error", "", 0, False)
        tools = None

        def remaining():
            return job.budget - (self.clock() - job.started)

        def check():
            if remaining() <= 0:
                raise TimeoutError
            if job.cancel.is_set():
                raise RunCancelled
            require(self.c.execution_current(p, key, self.epoch, job.revision, job.attempt, verify=True))
            return True

        try:
            check()
            t = self.c.get_task(p, key)
            spec = t["spec"]
            policy = ExecutionPolicy(**self.c.policy(p)["policy"])
            runner = self._resolve_execute(spec["worker_runner"])
            caps = runner.probe(policy)
            require(
                caps.runner_id == spec["worker_runner"] and caps.structured_events and caps.controlled_tools
            )
            check()
            w = None
            paths = spec["allowed_paths"]
            if t["readonly"]:
                root = Path(policy.registered_root)
                cwd = self.manager.base / ("readonly-" + key)
                cwd.mkdir(parents=True, exist_ok=True)
                require(cwd.resolve() == cwd and not any(cwd.iterdir()))
                if not self.c.has_workspace(key):
                    self.c.bind_workspace(p, key, cwd.name, str(cwd), digest([key, policy.registered_root]))
            else:
                w = (
                    self.manager.load(p, key)
                    if self.c.has_workspace(key)
                    else self.manager.create_workspace(p, key)
                )
                self.manager.collect_task_diff(w)
                root = cwd = w.path

            def authorized():
                check()
                if w:
                    self.manager.verify(w)
                require(rules_digest(root, policy.allowed_paths) == policy.rules_digest)
                return True

            authorized()
            with self.c.store.transaction():
                a = self.c.begin_execution(p, key, self.epoch, job.revision, w.id if w else cwd.name)
                job.attempt = a["id"]
            session = a["session"] if caps.supports_resume else None
            if caps.supports_resume and a["reason"] == "rework":
                require(session, "missing bound session")
            bound = []

            def bind(native, model):
                check()
                require(not session or session == native)
                self.c.record_session(p, key, job.attempt, native, model, not session)
                bound.append(native)

            def emit(event):
                require(event.attempt_id == job.attempt)
                return self.c.runner_event(p, key, event)

            def process(pid, created):
                check()
                self.c.record_process(p, key, job.attempt, pid, created)

            def fact(kind, detail):
                with self.c.store.transaction():
                    current = self.c._task(p, key, enabled=False)
                    self.c._event(current, kind, detail, attempt=job.attempt, revision=job.revision)

            commands = {name: dict(policy.command_argv).get(name) for name in spec["allowed_commands"]}
            tools = RunnerTools(
                root,
                paths,
                commands,
                authorized,
                readonly=t["readonly"],
                cancel=job.cancel,
                remaining=remaining,
                record=lambda name, state: fact("command", dict(operation=name, status=state)),
            )
            rules = {path: read_file(root, path).decode("utf-8-sig") for path in resolve_rules(root, paths)}
            handoff = encode(
                dict(task=spec, review=a["review"], rules=rules, reason=a["reason"], resume=bool(session))
            )
            require(len(handoff.encode()) <= 1024 * 1024)
            fact(
                "runner_prepared",
                dict(
                    runner=caps.runner_id,
                    policy_revision=t["policy_revision"],
                    workspace=w.id if w else cwd.name,
                    resume=bool(session),
                    handoff_digest=digest(handoff),
                ),
            )
            run = RunContext(
                job.attempt,
                cwd,
                policy,
                handoff,
                tools,
                job.cancel,
                remaining,
                bind,
                emit,
                process,
                authorized,
            )
            job.runner = runner
            job.context = run
            authorized()
            result = runner.resume(run, session, policy) if session else runner.start(run, policy)
            check()
            if (
                result.validated
                and not result.is_error
                and result.exit_code == 0
                and result.finish_reason == "success"
            ):
                require(bound, "missing runner identity")
                authorized()
                before = self.manager.collect_task_diff(w) if w else None
                for name in commands:
                    require(tools.call("run", {"operation": name}) == "exit 0", "validation failed")
                authorized()
                if w:
                    delta = self.manager.collect_task_diff(w)
                    require(before == delta and delta.changes, "no stable changes")
                    bodies = {name: read_file(w.path, name) for name, entry in delta.changes.items() if entry}
                    patch = WorkspaceIntegration(self.manager).patch_bytes(
                        w, {"after": delta.changes}, bodies
                    )
                    self.c.artifact(p, key, job.attempt, "diff", patch.decode("utf-8", errors="replace"))
                    fact("diff_verified", dict(digest=delta.code_digest, paths=sorted(delta.changes)))
                    code = delta.code_digest
                else:
                    code = digest([key, job.revision, job.attempt])
                self.c.artifact(
                    p,
                    key,
                    job.attempt,
                    "test",
                    encode(
                        {
                            "code_digest": code,
                            "passed_operations": list(commands),
                            "behavior_validation": "not_run",
                            "checks": [
                                {"operation": name, "exit_code": 0,
                                 "kind": "syntax", "path": argv[-1]}
                                for name, argv in commands.items()
                            ],
                            "validation": "commands_passed" if commands else "no_commands",
                        }
                    ),
                )
                check()
                result = replace(result, code_digest=code)
            else:
                result = replace(result, validated=False, code_digest="")
        except Exception as exc:
            reason = "timeout" if isinstance(exc, TimeoutError) else "runner_error"
            result = RunResult(None, True, reason, "", 0, False)
        finally:
            seconds = math.ceil(self.clock() - job.started)
            reason = job.reason
            if not reason and (seconds > job.budget or (tools and tools.timed_out)):
                reason = "timeout"
            if not reason and tools and tools.denied:
                reason = "permission"
            if reason:
                result = RunResult(None, True, reason, "", seconds, False)
            if job.attempt:
                with self.c.store.transaction():
                    if reason == "permission" and tools and tools.denied:
                        fact("diagnostic", {"reason": tools.denied})
                    self.c.finish_attempt(p, job.attempt, replace(result, seconds=seconds), job.revision)
            else:
                self.c.pause_claim(p, key, self.epoch, result.finish_reason, seconds)
