"""Application use cases for structured handoffs and fixed-condition batch evidence reads."""

from __future__ import annotations

from ..domain.packer import pack_handoff_payload, revalidate_binding
from .ports import HandoffStorePort


class GetStructuredHandoffUseCase:
    """Retrieve a structured handoff with drift revalidation and legacy G3 rollback fallback."""

    def __init__(
        self,
        port: HandoffStorePort,
        *,
        enabled: bool = True,
        experimental_enabled: bool | None = None,
    ) -> None:
        self.port = port
        self.enabled = enabled if experimental_enabled is None else bool(experimental_enabled)

    @property
    def experimental_enabled(self) -> bool:
        return self.enabled

    def execute(
        self,
        handoff_id: str,
        project_id: str,
        *,
        max_chars: int = 12000,
        supports_mcp: bool = False,
        diff_text: str = "",
        failing_test_output: str = "",
    ) -> dict:
        if type(max_chars) is not int or not (256 <= max_chars <= 12000):
            raise ValueError("max_chars must be an integer between 256 and 12000")
        self.port.require_enabled_project(project_id)
        if not self.enabled:
            return {
                "experimental_disabled": True,
                "fallback": "legacy_g3",
                "handoff": self.port.get_legacy_handoff(handoff_id, project_id, max_chars=max_chars),
            }
        synthesized = False
        handoff = self.port.load_structured_handoff(handoff_id, project_id)
        if handoff is None:
            legacy = self.port.get_legacy_handoff(handoff_id, project_id, max_chars=max_chars)
            from ..domain.synthesize import build_default_structured_handoff

            handoff = build_default_structured_handoff(
                handoff_id=legacy["id"],
                project_id=legacy["project_id"],
                from_tool=legacy.get("from_tool") or "unknown",
                to_tool=legacy.get("to_tool") or "unknown",
                title=legacy.get("title") or legacy.get("summary") or handoff_id,
                summary=legacy.get("summary") or "",
                next_steps=legacy.get("next_steps") or (),
                files=legacy.get("files") or (),
                source_session_id=legacy.get("source_session_id"),
            )
            synthesized = True
        state = self.port.get_workspace_state(project_id, handoff.binding.task_id)
        revalidated, drift_reasons = revalidate_binding(
            handoff,
            current_git_head=state.get("git_head", handoff.binding.git_head),
            current_workspace_digest=state.get("workspace_digest", handoff.binding.workspace_digest),
            current_task_version=state.get("task_version", handoff.binding.task_version),
        )
        payload = pack_handoff_payload(
            revalidated,
            max_chars=max_chars,
            supports_mcp=supports_mcp,
            diff_text=diff_text,
            failing_test_output=failing_test_output,
            drift_reasons=drift_reasons,
        )
        if synthesized:
            payload["synthesized_from_legacy"] = True
        return payload


class BatchQueryEvidenceUseCase:
    """Fixed-condition batch evidence query (Round 1 G4; no dynamic hierarchical expansion)."""

    def __init__(self, port: HandoffStorePort) -> None:
        self.port = port

    def execute(
        self,
        project_id: str,
        handoff_id: str,
        evidence_refs: list[str] | tuple[str, ...],
        *,
        max_chars: int = 12000,
    ) -> dict:
        if type(max_chars) is not int or not (256 <= max_chars <= 12000):
            raise ValueError("max_chars must be an integer between 256 and 12000")
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be a non-empty string")
        if not isinstance(handoff_id, str) or not handoff_id.strip():
            raise ValueError("handoff_id must be a non-empty string")
        if not isinstance(evidence_refs, (list, tuple)) or not (1 <= len(evidence_refs) <= 50):
            raise ValueError("evidence_refs must contain between 1 and 50 items")
        cleaned = tuple(ref.strip() for ref in evidence_refs if isinstance(ref, str) and ref.strip())
        if len(cleaned) != len(evidence_refs):
            raise ValueError("evidence_refs entries must be non-empty strings")
        self.port.require_enabled_project(project_id)
        return self.port.read_evidence_batch(
            project_id, handoff_id, cleaned, max_chars=max_chars
        )
