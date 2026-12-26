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
    "StructuredHandoff",
    "WorkspaceBinding",
    "pack_handoff_payload",
    "rebuild_chained_handoff",
    "revalidate_binding",
]
