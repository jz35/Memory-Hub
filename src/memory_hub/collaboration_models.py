"""Provider-neutral collaboration contracts. No database or process access."""

from dataclasses import dataclass, field
from enum import StrEnum
from uuid import uuid4


class Lifecycle(StrEnum):
    PROPOSED = "proposed"
    AUTHORIZED = "authorized"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = {Lifecycle.COMPLETED, Lifecycle.CANCELLED, Lifecycle.FAILED}
RAW_LIMIT = 50 * 1024**2


@dataclass(frozen=True)
class ExecutionPolicy:
    registered_root: str
    allowed_runners: tuple[str, ...]
    provider_profile_ref: str
    model: str
    allowed_paths: tuple[str, ...]
    allowed_commands: tuple[str, ...]
    rules_digest: str
    raw_bytes: int = RAW_LIMIT
    attempt_seconds: int = 1800
    total_seconds: int = 5400
    rework_limit: int = 2
    enabled: bool = True
    preapproved: bool = False
    approved_lead_digest: str = ""
    command_argv: tuple[tuple[str, tuple[str, ...]], ...] = ()
    codex_auto_review: bool = False
    reviewer: str = ""
    mode: str = "legacy"
    expires_at: int = 0
    auto_accept: bool = False


@dataclass(frozen=True)
class LeadRef:
    lead_tool: str
    host_id: str = ""
    native_thread_id: str = ""
    hub_session_id: str = ""


@dataclass(frozen=True)
class TaskSpec:
    goal: str
    acceptance: str
    worker_runner: str
    allowed_paths: tuple[str, ...]
    allowed_commands: tuple[str, ...]
    lead_ref: LeadRef
    policy_revision: int
    readonly: bool = False
    history_evidence_refs: tuple[str, ...] = ()
    selected_untracked: tuple[str, ...] = ()
    rework_limit: int | None = None


@dataclass(frozen=True)
class RunnerEvent:
    attempt_id: str
    source_key: str
    source_seq: int
    kind: str
    text: str
    tool_call_id: str = ""
    observed_at: str = ""


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    is_error: bool
    finish_reason: str
    code_digest: str
    seconds: int
    validated: bool

    @property
    def successful(self):
        return (
            type(self.exit_code) is int
            and self.exit_code == 0
            and self.is_error is False
            and self.finish_reason == "success"
            and self.validated is True
            and bool(self.code_digest)
        )


@dataclass(frozen=True)
class ReviewDecision:
    attempt_id: str
    revision: int
    code_digest: str
    verdict: str
    findings: str
    validation_refs: tuple[str, ...]
    review_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass(frozen=True)
class WorkspaceSnapshot:
    root: str
    common: str
    head: str
    branch: str
    index_digest: str
    entries: dict
    index: dict
    staged: tuple[str, ...]
    selected: tuple[str, ...]


@dataclass(frozen=True)
class DiffManifest:
    code_digest: str
    changes: dict


def board_column(task):
    if task["state"] in TERMINAL:
        return {"completed": "已完成", "failed": "失败", "cancelled": "已取消"}[task["state"]]
    if task["wait_reason"] or task["state"] == "proposed":
        return "需要你"
    if task["execution_state"] in {"running", "claimed", "rework"}:
        return "执行中"
    if task["review_state"] == "pending":
        return "审查中"
    if task["review_state"] == "approved":
        return "待整合"
    return "排队中"
