"""Public contract for the agents bounded context."""

from .application.capability_matrix import ProjectCapabilityContext, evaluate_project_capabilities
from .application.ports import (
    CaptureAdapter,
    ExecuteAdapter,
    HandoffAdapter,
    RecallAdapter,
    ReviewAdapter,
)
from .application.registry import AgentRegistry, UnifiedAgentAdapter
from .domain.capabilities import (
    CAPABILITIES,
    AgentDescriptor,
    AuthorizationGrant,
    CapabilityState,
    DeviceInstallation,
    resolve_effective_capabilities,
)
from .domain.contracts import (
    AdapterSource,
    CapturedEvent,
    Checkpoint,
    ProjectHint,
    ReadBatch,
    SessionRef,
    WatchSpec,
    check_cursor_compatibility,
    stable_event_id,
)
from .domain.declarative_jsonl import (
    CompiledJsonlConfig,
    extract_jsonl_record,
    validate_declarative_jsonl_config,
)
from .infrastructure.antigravity_adapter import AntigravityCaptureAdapter, lookup_antigravity_summary
from .infrastructure.capability_adapters import RunnerExecuteAdapter
from .infrastructure.custom_spec_adapter import CustomSpecCaptureAdapter
from .infrastructure.declarative_jsonl_adapter import DeclarativeJsonlCaptureAdapter
from .infrastructure.default_registry import build_default_agent_registry
from .infrastructure.jsonl_reader import check_boundary, fallback_session, prefix_hash
from .infrastructure.legacy_compat import (
    checkpoint_from_legacy_dict,
    checkpoint_to_legacy_dict,
    from_legacy_source,
    legacy_source_key,
)

__all__ = [
    "CAPABILITIES",
    "AdapterSource",
    "AgentDescriptor",
    "AgentRegistry",
    "AntigravityCaptureAdapter",
    "AuthorizationGrant",
    "CapabilityState",
    "CaptureAdapter",
    "CapturedEvent",
    "Checkpoint",
    "CompiledJsonlConfig",
    "CustomSpecCaptureAdapter",
    "DeclarativeJsonlCaptureAdapter",
    "DeviceInstallation",
    "ExecuteAdapter",
    "HandoffAdapter",
    "ProjectCapabilityContext",
    "ProjectHint",
    "ReadBatch",
    "RecallAdapter",
    "ReviewAdapter",
    "RunnerExecuteAdapter",
    "SessionRef",
    "UnifiedAgentAdapter",
    "WatchSpec",
    "build_default_agent_registry",
    "check_boundary",
    "check_cursor_compatibility",
    "checkpoint_from_legacy_dict",
    "checkpoint_to_legacy_dict",
    "evaluate_project_capabilities",
    "extract_jsonl_record",
    "fallback_session",
    "from_legacy_source",
    "legacy_source_key",
    "lookup_antigravity_summary",
    "prefix_hash",
    "resolve_effective_capabilities",
    "stable_event_id",
    "validate_declarative_jsonl_config",
]
