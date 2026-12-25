"""Default registry factory wiring built-in and optional experimental capture adapters."""

from ..application.registry import AgentRegistry
from .antigravity_adapter import AntigravityCaptureAdapter
from .builtin_capture import ClaudeCaptureAdapter, CodexCaptureAdapter, CursorCaptureAdapter


def build_default_agent_registry(*, include_experimental: bool = True) -> AgentRegistry:
    """Create an AgentRegistry pre-populated with Codex, Claude Code, Cursor, and optional Antigravity."""
    registry = AgentRegistry()
    registry.register_capture(CodexCaptureAdapter())
    registry.register_capture(ClaudeCaptureAdapter())
    registry.register_capture(CursorCaptureAdapter())
    if include_experimental:
        registry.register_capture(AntigravityCaptureAdapter())
    return registry
