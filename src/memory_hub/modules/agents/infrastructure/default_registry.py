"""Default registry factory wiring all built-in agents as unified capability bundles."""

from ..application.registry import AgentRegistry, UnifiedAgentAdapter
from .antigravity_adapter import AntigravityCaptureAdapter
from .builtin_capture import ClaudeCaptureAdapter, CodexCaptureAdapter, CursorCaptureAdapter
from .capability_adapters import (
    CollaborationReviewAdapter,
    RunnerExecuteAdapter,
    StoreRecallAdapter,
    StructuredHandoffTargetAdapter,
)
from .custom_spec_adapter import CustomSpecCaptureAdapter


def build_default_agent_registry(
    *,
    include_experimental: bool = True,
    store=None,
    runners=None,
) -> AgentRegistry:
    """Create an AgentRegistry registering Codex, Claude Code, Cursor, and Antigravity."""
    registry = AgentRegistry(
        custom_capture_factory=CustomSpecCaptureAdapter,
        execute_adapter_factory=RunnerExecuteAdapter,
    )
    recall = StoreRecallAdapter(store) if store is not None else None
    captures = (
        CodexCaptureAdapter(),
        ClaudeCaptureAdapter(),
        CursorCaptureAdapter(),
        AntigravityCaptureAdapter(),
    )
    for capture in captures:
        agent_id = capture.descriptor.agent_id
        execute = None
        if runners is not None and agent_id in getattr(runners, "_runners", {}):
            execute = RunnerExecuteAdapter(agent_id, runners.resolve(agent_id))
        review = (
            CollaborationReviewAdapter(store, agent_id)
            if (store is not None and "review" in capture.descriptor.supported_capabilities)
            else None
        )
        registry.register_agent(
            UnifiedAgentAdapter(
                descriptor=capture.descriptor,
                capture=capture,
                recall=recall if "recall" in capture.descriptor.supported_capabilities else None,
                handoff=StructuredHandoffTargetAdapter(agent_id),
                execute=execute,
                review=review,
            )
        )
    return registry
