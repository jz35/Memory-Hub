"""Pure domain logic for drift revalidation, chained handoffs, and bounded packing."""

from __future__ import annotations

from dataclasses import replace

from .models import (
    UNTRUSTED_HANDOFF_NOTICE,
    EvidenceItem,
    OmittedItem,
    RequirementVersion,
    StructuredHandoff,
    WorkspaceBinding,
)

DEFAULT_SNAPSHOT_BYTES_LIMIT = 80_000


def _dedupe(items: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _clip_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", bool(text)
    clipped = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return clipped, True


def revalidate_binding(
    handoff: StructuredHandoff,
    *,
    current_git_head: str | None,
    current_workspace_digest: str,
    current_task_version: int | None = None,
) -> tuple[StructuredHandoff, tuple[str, ...]]:
    """Compare stored binding with current state and mark workspace-dependent facts stale on drift."""
    reasons: list[str] = []
    if handoff.binding.git_head != current_git_head:
        reasons.append("git_head_changed")
    if handoff.binding.workspace_digest != current_workspace_digest:
        reasons.append("workspace_digest_changed")
    if (
        handoff.binding.task_version is not None
        and current_task_version is not None
        and handoff.binding.task_version != current_task_version
    ):
        reasons.append("task_version_changed")

    if not reasons:
        return handoff, ()

    reason_text = "; ".join(reasons)
    updated_facts: list[EvidenceItem] = []
    stale_refs = list(handoff.stale_evidence_refs)
    for fact in handoff.verified_facts:
        if fact.workspace_dependent:
            updated_facts.append(replace(fact, stale=True, stale_reason=reason_text))
            stale_refs.extend(fact.evidence_refs)
        else:
            updated_facts.append(fact)

    return (
        replace(
            handoff,
            verified_facts=tuple(updated_facts),
            stale_evidence_refs=_dedupe(tuple(stale_refs)),
        ),
        tuple(reasons),
    )


def rebuild_chained_handoff(
    previous: StructuredHandoff,
    *,
    new_handoff_id: str,
    new_from_tool: str,
    new_to_tool: str,
    current_binding: WorkspaceBinding,
    requirement_update: RequirementVersion | None = None,
    added_constraints: tuple[str, ...] = (),
    progress: tuple[str, ...] | None = None,
    next_steps: tuple[str, ...] | None = None,
    new_facts: tuple[EvidenceItem, ...] = (),
    new_decisions: tuple[EvidenceItem, ...] = (),
    new_failed_attempts: tuple[EvidenceItem, ...] = (),
    new_unknowns: tuple[EvidenceItem, ...] = (),
    files: tuple[str, ...] | None = None,
) -> StructuredHandoff:
    """Rebuild a chained handoff from original requirement refs and current workspace state."""
    if current_binding.project_id != previous.project_id:
        raise ValueError("chained handoff must remain in the same project")

    revalidated, _ = revalidate_binding(
        previous,
        current_git_head=current_binding.git_head,
        current_workspace_digest=current_binding.workspace_digest,
        current_task_version=current_binding.task_version,
    )

    requirements = revalidated.requirements
    if requirement_update is not None:
        active_ver = requirements[-1].version
        if requirement_update.version <= active_ver:
            raise ValueError("requirement_update version must exceed current active requirement version")
        if requirement_update.supersedes is None:
            requirement_update = replace(requirement_update, supersedes=active_ver)
        requirements = (*requirements, requirement_update)

    constraints = _dedupe((*revalidated.constraints, *added_constraints))

    return StructuredHandoff(
        handoff_id=new_handoff_id,
        project_id=revalidated.project_id,
        from_tool=new_from_tool,
        to_tool=new_to_tool,
        title=revalidated.title,
        original_requirement_ref=revalidated.original_requirement_ref,
        requirements=requirements,
        constraints=constraints,
        acceptance_criteria=revalidated.acceptance_criteria,
        progress=revalidated.progress if progress is None else progress,
        next_steps=revalidated.next_steps if next_steps is None else next_steps,
        verified_facts=(*revalidated.verified_facts, *new_facts),
        hypotheses=revalidated.hypotheses,
        decisions=(*revalidated.decisions, *new_decisions),
        failed_attempts=(*revalidated.failed_attempts, *new_failed_attempts),
        unknowns=(*revalidated.unknowns, *new_unknowns),
        files=revalidated.files if files is None else files,
        binding=current_binding,
        stale_evidence_refs=revalidated.stale_evidence_refs,
        chained_from_handoff_id=previous.handoff_id,
        schema_version=revalidated.schema_version,
    )


def _format_evidence_line(item: EvidenceItem) -> str:
    refs = f" [refs: {', '.join(item.evidence_refs)}]" if item.evidence_refs else ""
    if item.kind == "fact":
        prefix = f"[STALE: {item.stale_reason}] " if item.stale else ""
        return f"- {prefix}{item.statement}{refs}"
    if item.kind == "hypothesis":
        return f"- [NON-AUTHORITATIVE HYPOTHESIS] {item.statement}{refs}"
    if item.kind == "unknown":
        return f"- [UNKNOWN] {item.statement}{refs}"
    return f"- {item.statement}{refs}"


def _all_evidence_refs(handoff: StructuredHandoff) -> tuple[str, ...]:
    refs: list[str] = []
    for group in (
        handoff.verified_facts,
        handoff.decisions,
        handoff.failed_attempts,
        handoff.hypotheses,
        handoff.unknowns,
    ):
        for item in group:
            refs.extend(item.evidence_refs)
    return _dedupe(tuple(refs))


def pack_handoff_payload(
    handoff: StructuredHandoff,
    *,
    max_chars: int = 12000,
    supports_mcp: bool = False,
    snapshot_bytes_limit: int = DEFAULT_SNAPSHOT_BYTES_LIMIT,
    diff_text: str = "",
    failing_test_output: str = "",
    drift_reasons: tuple[str, ...] = (),
) -> dict:
    """Pack a StructuredHandoff within strict char and snapshot byte budgets."""
    if type(max_chars) is not int or not (256 <= max_chars <= 12000):
        raise ValueError("max_chars must be an integer between 256 and 12000")
    if type(snapshot_bytes_limit) is not int or snapshot_bytes_limit < 0:
        raise ValueError("snapshot_bytes_limit must be an integer >= 0")

    omitted: list[OmittedItem] = []

    # Enforce snapshot UTF-8 byte ceiling across diff + failing test output before packing.
    remaining_bytes = snapshot_bytes_limit
    bounded_test, test_clipped = _clip_utf8_bytes(failing_test_output, remaining_bytes)
    remaining_bytes = max(0, remaining_bytes - len(bounded_test.encode("utf-8")))
    bounded_diff, diff_clipped = _clip_utf8_bytes(diff_text, remaining_bytes)
    if test_clipped:
        omitted.append(
            OmittedItem(
                section="failing_test_output",
                count=1,
                reason="snapshot_bytes_limit",
                query_hint="Fetch full test output from workspace logs within authorized scope.",
            )
        )
    if diff_clipped:
        omitted.append(
            OmittedItem(
                section="diff_text",
                count=1,
                reason="snapshot_bytes_limit",
                query_hint="Run scoped git diff or query authorized snapshot evidence.",
            )
        )

    active = handoff.active_requirement
    supersedes_note = f" (supersedes v{active.supersedes})" if active.supersedes is not None else ""
    mandatory_lines = [
        UNTRUSTED_HANDOFF_NOTICE,
        (
            f"Handoff: {handoff.handoff_id} | Project: {handoff.project_id} | "
            f"{handoff.from_tool} -> {handoff.to_tool}"
        ),
        (
            f"Binding: git_head={handoff.binding.git_head or 'none'} "
            f"digest={handoff.binding.workspace_digest} "
            f"task_version={handoff.binding.task_version if handoff.binding.task_version is not None else 'none'}"
        ),
    ]
    if drift_reasons:
        mandatory_lines.append(f"DRIFT WARNING: {', '.join(drift_reasons)}")
    if handoff.chained_from_handoff_id:
        mandatory_lines.append(f"Chained From: {handoff.chained_from_handoff_id}")
    mandatory_lines.append(f"Original Requirement Ref: {handoff.original_requirement_ref}")
    mandatory_lines.append(f"Active Requirement (v{active.version}{supersedes_note}): {active.text}")
    if handoff.constraints:
        mandatory_lines.append("Constraints:")
        mandatory_lines.extend(f"- {c}" for c in handoff.constraints)
    if handoff.acceptance_criteria:
        mandatory_lines.append("Acceptance Criteria:")
        mandatory_lines.extend(f"- {ac}" for ac in handoff.acceptance_criteria)

    rendered = "\n".join(mandatory_lines)
    if len(rendered) > max_chars:
        raise ValueError("mandatory constraints and requirement exceed max_chars")

    truncated = bool(test_clipped or diff_clipped)
    remaining = max_chars - len(rendered)
    sections_out: list[str] = []

    def _try_append_lines(section_name: str, header: str, lines: list[str], query_hint: str) -> None:
        nonlocal remaining, truncated
        if not lines:
            return
        added_header = False
        kept = 0
        for line in lines:
            chunk = f"\n\n{header}\n{line}" if not added_header else f"\n{line}"
            if len(chunk) > remaining:
                omitted_count = len(lines) - kept
                omitted.append(
                    OmittedItem(
                        section=section_name,
                        count=omitted_count,
                        reason="budget_exceeded",
                        query_hint=query_hint,
                    )
                )
                truncated = True
                return
            sections_out.append(chunk)
            remaining -= len(chunk)
            added_header = True
            kept += 1

    all_refs = _all_evidence_refs(handoff)
    batch_hint = (
        f"Call batch_read_handoff_evidence(project_id={handoff.project_id!r}, "
        f"handoff_id={handoff.handoff_id!r}, evidence_refs=...)."
    )

    # Priority 1: next_steps and progress
    _try_append_lines("next_steps", "Next Steps:", [f"- {s}" for s in handoff.next_steps], batch_hint)
    _try_append_lines("progress", "Progress:", [f"- {p}" for p in handoff.progress], batch_hint)

    # Priority 2: verified facts, failed attempts, decisions
    _try_append_lines(
        "verified_facts",
        "Verified Facts:",
        [_format_evidence_line(i) for i in handoff.verified_facts],
        batch_hint,
    )
    _try_append_lines(
        "failed_attempts",
        "Failed Attempts:",
        [_format_evidence_line(i) for i in handoff.failed_attempts],
        batch_hint,
    )
    _try_append_lines(
        "decisions",
        "Decisions:",
        [_format_evidence_line(i) for i in handoff.decisions],
        batch_hint,
    )

    # Priority 3: hypotheses and unknowns
    _try_append_lines(
        "hypotheses",
        "Hypotheses (unverified):",
        [_format_evidence_line(i) for i in handoff.hypotheses],
        batch_hint,
    )
    _try_append_lines(
        "unknowns",
        "Unknowns:",
        [_format_evidence_line(i) for i in handoff.unknowns],
        batch_hint,
    )

    # Priority 4: files, failing test output, diff text
    _try_append_lines("files", "Files:", [f"- {f}" for f in handoff.files], batch_hint)

    mcp_evidence_queries: list[dict] = []
    if supports_mcp:
        mcp_evidence_queries.append(
            {
                "tool": "batch_read_handoff_evidence",
                "project_id": handoff.project_id,
                "handoff_id": handoff.handoff_id,
                "evidence_refs": list(all_refs[:50]),
                "files": list(handoff.files[:100]),
            }
        )
        if bounded_test:
            omitted.append(
                OmittedItem(
                    section="failing_test_output",
                    count=1,
                    reason="deferred_to_mcp",
                    query_hint=batch_hint,
                )
            )
            truncated = True
        if bounded_diff:
            omitted.append(
                OmittedItem(
                    section="diff_text",
                    count=1,
                    reason="deferred_to_mcp",
                    query_hint=batch_hint,
                )
            )
            truncated = True
    else:
        for sec_name, header, content in (
            ("failing_test_output", "Failing Test Output:", bounded_test),
            ("diff_text", "Diff:", bounded_diff),
        ):
            if not content:
                continue
            prefix = f"\n\n{header}\n"
            if len(prefix) >= remaining:
                omitted.append(
                    OmittedItem(
                        section=sec_name,
                        count=1,
                        reason="budget_exceeded",
                        query_hint=f"Increase max_chars or inspect {sec_name} in the workspace.",
                    )
                )
                truncated = True
                continue
            avail = remaining - len(prefix)
            if len(content) <= avail:
                chunk = prefix + content
                sections_out.append(chunk)
                remaining -= len(chunk)
            else:
                marker = "...[omitted]"
                keep = max(0, avail - len(marker))
                chunk = prefix + content[:keep] + marker if avail >= len(marker) else prefix
                sections_out.append(chunk[:remaining])
                remaining -= len(chunk[:remaining])
                omitted.append(
                    OmittedItem(
                        section=sec_name,
                        count=1,
                        reason="budget_exceeded",
                        query_hint=f"Increase max_chars or inspect {sec_name} in the workspace.",
                    )
                )
                truncated = True

    rendered_text = rendered + "".join(sections_out)
    return {
        "format": "structured_v1",
        "authority_level": handoff.authority_level,
        "handoff_id": handoff.handoff_id,
        "project_id": handoff.project_id,
        "from_tool": handoff.from_tool,
        "to_tool": handoff.to_tool,
        "supports_mcp": supports_mcp,
        "drift_reasons": list(drift_reasons),
        "stale_evidence_refs": list(handoff.stale_evidence_refs),
        "rendered_text": rendered_text,
        "rendered_chars": len(rendered_text),
        "truncated": truncated,
        "omitted": [o.to_dict() for o in omitted],
        "mcp_evidence_queries": mcp_evidence_queries,
        "structured": handoff.to_dict(),
    }
