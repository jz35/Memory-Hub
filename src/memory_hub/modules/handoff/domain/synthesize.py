"""Pure helper synthesizing default StructuredHandoff records from create/legacy fields."""

from __future__ import annotations

import hashlib
import json

from .models import (
    EvidenceItem,
    RequirementVersion,
    StructuredHandoff,
    WorkspaceBinding,
)


def compute_fallback_digest(project_id: str, title: str, summary: str, files: tuple[str, ...]) -> str:
    """Compute a deterministic fallback workspace digest when git status is unavailable."""
    raw = json.dumps(
        {"project_id": project_id, "title": title, "summary": summary, "files": sorted(files)},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()[:24]


def _coerce_evidence_items(kind: str, raw_items, author_tool: str) -> tuple[EvidenceItem, ...]:
    if not raw_items:
        return ()
    out: list[EvidenceItem] = []
    for entry in raw_items:
        if isinstance(entry, EvidenceItem):
            out.append(entry)
            continue
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                continue
            if kind == "fact":
                out.append(EvidenceItem("fact", text, ("handoff:inline",), author_tool))
            else:
                out.append(EvidenceItem(kind, text, (), author_tool))
            continue
        if isinstance(entry, dict):
            stmt = str(entry.get("statement", "")).strip()
            if not stmt:
                continue
            refs = tuple(str(r).strip() for r in entry.get("evidence_refs", ()) if str(r).strip())
            if kind == "fact" and not refs:
                refs = ("handoff:inline",)
            out.append(
                EvidenceItem(
                    kind=kind,
                    statement=stmt,
                    evidence_refs=refs,
                    author_tool=str(entry.get("author_tool") or author_tool),
                    stale=bool(entry.get("stale", False)),
                    stale_reason=str(entry.get("stale_reason", "")),
                    workspace_dependent=bool(entry.get("workspace_dependent", True)),
                )
            )
    return tuple(out)


def _clean_lines(values) -> tuple[str, ...]:
    if not values:
        return ()
    return tuple(str(v).strip() for v in values if isinstance(v, str) and v.strip())


def build_default_structured_handoff(
    *,
    handoff_id: str,
    project_id: str,
    from_tool: str,
    to_tool: str,
    title: str,
    summary: str = "",
    next_steps=(),
    files=(),
    source_session_id: str | None = None,
    constraints=None,
    acceptance_criteria=None,
    verified_facts=None,
    hypotheses=None,
    decisions=None,
    failed_attempts=None,
    unknowns=None,
    chained_from_handoff_id: str | None = None,
    git_head: str | None = None,
    workspace_digest: str | None = None,
    task_id: str | None = None,
    task_version: int | None = None,
    branch: str | None = None,
) -> StructuredHandoff:
    """Build a valid StructuredHandoff v1 record using safe defaults for legacy or new handoffs."""
    sender = (from_tool or "unknown").strip() or "unknown"
    receiver = (to_tool or "unknown").strip() or "unknown"
    clean_title = (title or "").strip()
    clean_summary = (summary or "").strip()
    clean_files = _clean_lines(files)
    clean_next = _clean_lines(next_steps)
    ref = f"session:{source_session_id}" if source_session_id else f"handoff:{handoff_id}"
    req_text = clean_summary or clean_title
    digest = (workspace_digest or "").strip() or compute_fallback_digest(
        project_id, clean_title, clean_summary, clean_files
    )
    binding = WorkspaceBinding(
        project_id=project_id,
        workspace_digest=digest,
        git_head=git_head,
        branch=branch,
        task_id=task_id,
        task_version=task_version,
    )
    return StructuredHandoff(
        handoff_id=handoff_id,
        project_id=project_id,
        from_tool=sender,
        to_tool=receiver,
        title=clean_title,
        original_requirement_ref=ref,
        requirements=(RequirementVersion(version=1, text=req_text, source_ref=ref),),
        constraints=_clean_lines(constraints),
        acceptance_criteria=_clean_lines(acceptance_criteria),
        progress=(),
        next_steps=clean_next,
        verified_facts=_coerce_evidence_items("fact", verified_facts, sender),
        hypotheses=_coerce_evidence_items("hypothesis", hypotheses, sender),
        decisions=_coerce_evidence_items("decision", decisions, sender),
        failed_attempts=_coerce_evidence_items("failed_attempt", failed_attempts, sender),
        unknowns=_coerce_evidence_items("unknown", unknowns, sender),
        files=clean_files,
        binding=binding,
        chained_from_handoff_id=chained_from_handoff_id,
    )
