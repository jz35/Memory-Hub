"""Public contract for the handoff bounded context."""

from .application.ports import HandoffStorePort
from .application.use_cases import BatchQueryEvidenceUseCase, GetStructuredHandoffUseCase
from .domain.models import (
    EVIDENCE_KINDS,
    UNTRUSTED_HANDOFF_NOTICE,
    EvidenceItem,
    OmittedItem,
    RequirementVersion,
    StructuredHandoff,
    WorkspaceBinding,
)
from .domain.packer import (
    DEFAULT_SNAPSHOT_BYTES_LIMIT,
    pack_handoff_payload,
    rebuild_chained_handoff,
    revalidate_binding,
)
from .domain.synthesize import build_default_structured_handoff
from .infrastructure.sqlite_handoff_port import SqliteHandoffPort, probe_project_workspace_state


def build_structured_handoff_use_case(
    store,
    *,
    enabled: bool = True,
    experimental_enabled: bool | None = None,
    workspace_probe=None,
) -> GetStructuredHandoffUseCase:
    """Assemble GetStructuredHandoffUseCase backed by HubStore SQLite persistence."""
    return GetStructuredHandoffUseCase(
        SqliteHandoffPort(store, workspace_probe=workspace_probe),
        enabled=enabled,
        experimental_enabled=experimental_enabled,
    )


def build_batch_evidence_use_case(store) -> BatchQueryEvidenceUseCase:
    """Assemble BatchQueryEvidenceUseCase backed by HubStore SQLite persistence."""
    return BatchQueryEvidenceUseCase(SqliteHandoffPort(store))


__all__ = [
    "DEFAULT_SNAPSHOT_BYTES_LIMIT",
    "EVIDENCE_KINDS",
    "UNTRUSTED_HANDOFF_NOTICE",
    "BatchQueryEvidenceUseCase",
    "EvidenceItem",
    "GetStructuredHandoffUseCase",
    "HandoffStorePort",
    "OmittedItem",
    "RequirementVersion",
    "SqliteHandoffPort",
    "StructuredHandoff",
    "WorkspaceBinding",
    "build_batch_evidence_use_case",
    "build_default_structured_handoff",
    "build_structured_handoff_use_case",
    "pack_handoff_payload",
    "probe_project_workspace_state",
    "rebuild_chained_handoff",
    "revalidate_binding",
]
