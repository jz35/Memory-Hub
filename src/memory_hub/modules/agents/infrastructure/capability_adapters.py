"""Thin capability adapter wrappers wiring Store, Handoff, Runner, and Collaboration."""

from dataclasses import asdict
from threading import Lock

from ...collaboration.public import ReviewTaskCommand, build_review_task_use_case


class StoreRecallAdapter:
    """RecallAdapter delegating strictly to HubStore.search_context within one project."""

    def __init__(self, store) -> None:
        self._store = store

    def recall(self, project_id: str, query: str, *, limit: int = 10) -> list[dict]:
        return list(self._store.search_context(project_id, query, limit=limit).get("items", []))


class StructuredHandoffTargetAdapter:
    """HandoffAdapter describing structured v1 handoff delivery capabilities for an agent."""

    def __init__(self, agent_id: str, *, supports_mcp: bool = True, max_chars: int = 12000) -> None:
        self.agent_id = agent_id
        self.supports_mcp = supports_mcp
        self.max_chars = max_chars

    def describe_handoff_target(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "default_format": "structured_v1",
            "supports_mcp": self.supports_mcp,
            "batch_evidence_tool": "batch_read_handoff_evidence" if self.supports_mcp else None,
            "max_chars": self.max_chars,
            "fallback_format": "legacy_g3",
        }


class RunnerExecuteAdapter:
    """ExecuteAdapter wrapping an existing WorkerRunner without altering isolation semantics."""

    def __init__(self, agent_id: str, runner) -> None:
        self.agent_id = agent_id
        self._runner = runner
        self._lock = Lock()
        self._active: dict[str, object] = {}

    def probe(self, policy):
        caps = self._runner.probe(policy)
        if isinstance(policy, dict) and hasattr(caps, "__dataclass_fields__"):
            return asdict(caps)
        return caps

    def start(self, task, policy=None):
        return self._run_call(task, lambda: self._runner.start(task))

    def resume(self, task, session: str, policy=None):
        return self._run_call(task, lambda: self._runner.resume(task, session))

    def _run_call(self, task, fn):
        run_id = getattr(task, "attempt_id", None) or (task.get("attempt_id") if isinstance(task, dict) else "")
        if run_id:
            with self._lock:
                self._active[run_id] = task
        try:
            result = fn()
            if isinstance(task, dict) and hasattr(result, "__dataclass_fields__"):
                return asdict(result)
            return result
        finally:
            if run_id:
                with self._lock:
                    self._active.pop(run_id, None)

    def cancel(self, run_id: str) -> None:
        with self._lock:
            run = self._active.get(run_id)
        if run is not None:
            self._runner.interrupt(run)


class CollaborationReviewAdapter:
    """ReviewAdapter reusing the P1 ReviewTaskUseCase authorization and idempotency rules."""

    def __init__(self, store, agent_id: str) -> None:
        self._store = store
        self.agent_id = agent_id

    def review(self, request: dict) -> dict:
        use_case = build_review_task_use_case(self._store.collaboration)
        cmd = ReviewTaskCommand(
            project_id=request["project_id"],
            task_id=request["task_id"],
            attempt_id=request["attempt_id"],
            review_id=request["review_id"],
            expected_version=request["expected_version"],
            decision=request["decision"],
            reviewer=request.get("reviewer") or self.agent_id,
            caller_kind=request.get("caller_kind", "agent"),
            allowed_tools=tuple(request.get("allowed_tools", ())),
        )
        result = use_case.execute(cmd)
        return {
            "review_id": result.review_id,
            "task_id": result.task_id,
            "status": result.status,
            "state_version": result.state_version,
            "replayed": result.replayed,
        }
