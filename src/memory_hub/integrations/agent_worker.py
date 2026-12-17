"""Execute persisted delegation attempts within the service lifespan."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, RLock

from ..storage.agent_runs import ACTIVE
from .agent_runner import RunCancelled, delegation_projects, run_handoff


class AgentWorker:
    def __init__(self, store, config=None):
        self.store = store
        self.config = config
        self.runs = store.agent_runs
        self.projects = delegation_projects()
        self._pending = {}
        self._lock = RLock()
        self._closed = False
        self.paused = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory-hub-agent")
        self.runs.interrupt_unfinished()

    def _project(self, project_path):
        root = Path(project_path)
        if not root.is_absolute():
            raise ValueError("project_path must be an absolute project root")
        root = root.resolve()
        project = self.store.project_for_path(str(root))
        project_id = project["project_id"]
        if project_id not in self.projects:
            raise ValueError("experimental delegation is disabled for this project")
        if root not in {Path(path).resolve() for path in project["paths"]} or not root.is_dir():
            raise ValueError("project_path must be a registered local directory for this project")
        return project_id, root

    def start(self, handoff_id, project_path, request_id, *, retry_of=None, expected_project=None):
        with self._lock:
            if self._closed:
                raise ValueError("delegation worker is shutting down")
            with self.store.lock:
                if self.paused:
                    raise ValueError("delegation paused during exit")
                project_id, root = self._project(project_path)
                if expected_project is not None and project_id != expected_project:
                    raise ValueError("execution belongs to a different project")
                handoff = self.store.get_handoff(handoff_id, max_chars=256, project_id=project_id)
                if handoff["to_tool"] == "claude":
                    raise ValueError("Claude Code handoffs can be copied to the receiving client for manual pickup")
                row, created = self.runs.create(project_id, handoff_id, str(root), request_id, retry_of)
            if created:
                event = Event()
                self._pending[row["id"]] = event
                self._executor.submit(self._execute, row, root, event)
            return row

    def retry(self, project_id, run_id, request_id, *, project_path=None):
        if project_path is not None and (not isinstance(project_path, str) or not project_path.strip()):
            raise ValueError("project_path must be an absolute project root")
        previous = self.runs.get(project_id, run_id)
        root = previous["project_path"] if project_path is None else project_path
        return self.start(previous["handoff_id"], root, request_id,
                          retry_of=run_id, expected_project=project_id)

    def cancel(self, project_id, run_id):
        with self._lock:
            row = self.runs.cancel(project_id, run_id)
            event = self._pending.get(run_id)
            if event is not None and row["cancel_requested"]:
                event.set()
            return row

    async def wait(self, project_id, run_id, seconds):
        if not 0 <= seconds <= 25:
            raise ValueError("wait_seconds must be between 0 and 25")
        clock = asyncio.get_running_loop().time
        deadline = clock() + seconds
        while True:
            row = self.runs.get(project_id, run_id)
            remaining = deadline - clock()
            if self._closed or row["status"] not in ACTIVE or remaining <= 0:
                return row
            await asyncio.sleep(min(0.2, remaining))

    def _execute(self, row, root, event):
        run_id = row["id"]
        try:
            if not self.runs.claim(run_id):
                return
            try:
                with self.store.lock:
                    project_id, current_root = self._project(root)
                    if project_id != row["project_id"] or root != current_root:
                        raise ValueError("registered project path changed")
                    handoff = self.store.handoffs.get(
                        row["handoff_id"], max_chars=None, project_id=project_id, include_removed=True,
                    )
                result = run_handoff(handoff, root, cancel=event,
                                     on_snapshot=lambda identifier: self.runs.record_snapshot(run_id, identifier))
            except RunCancelled:
                self.runs.finish(run_id, "interrupted", error="Memory Hub stopped the attempt")
            except TimeoutError as exc:
                self.runs.finish(run_id, "timed_out", error=str(exc))
            except (ValueError, RuntimeError) as exc:
                self.runs.finish(run_id, "failed", error=str(exc)[:1000])
            except Exception:
                self.runs.finish(run_id, "failed", error="Unexpected delegation error")
            else:
                with self.store.lock:
                    accept = self.config is None or self.config.allow_agent_handoff_writes
                    self.runs.finish(run_id, "succeeded", result=result, accept_handoff=accept)
        finally:
            with self._lock:
                self._pending.pop(run_id, None)

    def request_stop(self):
        with self._lock:
            self._closed = True
            for event in self._pending.values():
                event.set()

    def close(self):
        self.request_stop()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self.runs.interrupt_unfinished()
