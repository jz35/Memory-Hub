"""Blocking runner contract. The scheduler owns the executor threads."""

from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable, Protocol
from ..collaboration_models import ExecutionPolicy, RunResult
from .collaboration_policy import identifier, require


@dataclass(frozen=True)
class RunnerCapabilities:
    runner_id: str
    supports_resume: bool
    structured_events: bool = True
    controlled_tools: bool = True


@dataclass(frozen=True)
class RunContext:
    attempt_id: str
    path: Path
    policy: ExecutionPolicy
    handoff: str
    tools: object
    cancel: Event
    remaining: Callable
    bind: Callable
    emit: Callable
    process: Callable
    check: Callable


class WorkerRunner(Protocol):
    def capabilities(self) -> RunnerCapabilities: ...
    def probe(self, policy: ExecutionPolicy) -> RunnerCapabilities: ...
    def start(self, run: RunContext) -> RunResult: ...
    def resume(self, run: RunContext, session: str) -> RunResult: ...
    def interrupt(self, run: RunContext) -> None: ...
    def reconcile_session(self, session: str, path: Path) -> bool: ...


class RunnerRegistry:
    def __init__(self, *runners, on_register: Callable[[WorkerRunner], None] | None = None):
        self._runners = {}
        self._on_register = on_register
        for runner in runners:
            self.register(runner)

    def register(self, runner: WorkerRunner):
        name = identifier(runner.capabilities().runner_id)
        require(name not in self._runners, "duplicate runner")
        self._runners[name] = runner
        if self._on_register is not None:
            self._on_register(runner)

    def resolve(self, name) -> WorkerRunner:
        require(name in self._runners, "runner unavailable")
        return self._runners[name]
