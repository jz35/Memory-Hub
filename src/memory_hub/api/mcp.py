"""Read historical context and manage local handoffs through authenticated MCP."""

from typing import Annotated
from uuid import uuid4

from mcp.types import ToolAnnotations
from pydantic import Field

from ..common import utcnow
from ..integrations.agent_runner import delegation_projects
from ..modules.handoff.public import (
    build_batch_evidence_use_case,
    build_structured_handoff_use_case,
)
from ..storage.agent_runs import ACTIVE
from .read import read_store
from .collaboration_mcp import register_collaboration_tools


ProjectId = Annotated[str, Field(description="Enabled project ID from resolve_project or list_projects.")]
PageSize = Annotated[int, Field(ge=1, le=100)]
TextBudget = Annotated[int, Field(ge=256, le=12000, description="Maximum body characters excluding metadata.")]
PageCursor = Annotated[str | None, Field(description="Opaque cursor from the previous page of the same request.")]


def register_tools(mcp, slot, readonly):
    def observe(method):
        runtime = slot.value
        if runtime is None:
            raise RuntimeError("service is starting")
        runtime.last_mcp_call = {
            "time": utcnow(),
            "method": method,
            "note": "Observed tool call; client identity is not attested.",
        }
        return runtime

    def mcp_read(method, *args, **kwargs):
        return read_store(observe(method), method, *args, **kwargs)

    def mcp_write(method, *args, **kwargs):
        runtime = observe(method)
        with runtime.store.lock:
            if not runtime.config.allow_agent_handoff_writes:
                raise ValueError("Agent handoff writes are disabled in Memory Hub settings")
            return getattr(runtime.store, method)(*args, **kwargs)

    @mcp.tool(annotations=readonly)
    def resolve_project(path: str) -> dict:
        """Map the current working directory (absolute path) to its shared project ID.

        project_id null means the directory is not tracked; say so instead of picking another project.
        """
        return mcp_read("project_for_path", path)

    @mcp.tool(annotations=readonly)
    def list_projects() -> list[dict]:
        """List shared project IDs, names and enabled state. Do not select an ambiguous name silently."""
        return mcp_read("list_projects")

    @mcp.tool(annotations=readonly)
    def list_topics(project_id: str, query: str = "", cursor: str | None = None, limit: int = 100) -> dict:
        """Find topic IDs within one enabled project; provisional topics are unconfirmed candidates."""
        return mcp_read("list_topics_page", project_id, query, cursor, limit)

    @mcp.tool(annotations=readonly)
    def search_context(
        project_id: ProjectId,
        query: Annotated[str, Field(max_length=2000, description="Words or code to find in archived messages.")],
        topic_id: str | None = None,
        tools: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        roles: list[str] | None = None,
        limit: PageSize = 10,
        cursor: PageCursor = None,
        max_chars: TextBudget = 12000,
    ) -> dict:
        """Search Chinese/English/code in one project. Returns match-centered excerpts with stored-text offsets.

        match_mode all_terms means every query word occurred in the message. If none do, results fall back to
        any_term. Hits are ordered by bm25 relevance blended with recency. since/until are ISO UTC timestamps.
        max_chars bounds returned body text (256-12000); metadata is separate. Each excerpt is at most 512
        characters. The search cursor keeps that match mode and the first page's snapshot. omitted_before/after
        describe skipped original text. Use read_conversation for full originals, including omitted text.
        """
        return mcp_read(
            "search_context",
            project_id,
            query,
            topic_id,
            tools,
            since,
            until,
            roles,
            limit,
            cursor,
            max_chars,
        )

    @mcp.tool(annotations=readonly)
    def read_conversation(
        project_id: ProjectId,
        session_id: Annotated[str, Field(description="Session ID from a search hit in this project.")],
        around_message_id: str | None = None,
        cursor: PageCursor = None,
        limit: PageSize = 30,
        max_chars: TextBudget = 12000,
    ) -> dict:
        """Read paged original conversation in a project; continue cursor even for a single long message."""
        return mcp_read("read_conversation", project_id, session_id, cursor, limit, max_chars, around_message_id)

    @mcp.tool(annotations=readonly)
    def get_topic_context(
        project_id: str,
        topic_id: str,
        query: str | None = None,
        max_chars: int = 12000,
        cursor: str | None = None,
    ) -> dict:
        """Get recent topic excerpts with sources, including updates and evidence; not an LLM summary."""
        return mcp_read("get_topic_context", project_id, topic_id, query, max_chars, cursor)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False,
    ))
    def create_handoff(
        project_id: str,
        title: str,
        summary: str,
        next_steps: list[str],
        files: list[str],
        to_tool: str,
        topic_id: str | None = None,
        source_session_id: str | None = None,
        constraints: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        verified_facts: list[dict | str] | None = None,
        hypotheses: list[dict | str] | None = None,
        decisions: list[dict | str] | None = None,
        failed_attempts: list[dict | str] | None = None,
        unknowns: list[dict | str] | None = None,
        chained_from_handoff_id: str | None = None,
    ) -> dict:
        """Save a local structured handoff (default) for Codex, Cursor, Claude Code or Antigravity.

        Separate confirmed facts, hypotheses, decisions, failed attempts, and unknowns.
        Optional source_session_id and topic_id must belong to this project.
        """
        return mcp_write(
            "create_handoff",
            project_id,
            title,
            summary,
            next_steps,
            files,
            to_tool,
            topic_id=topic_id,
            source_session_id=source_session_id,
            constraints=constraints,
            acceptance_criteria=acceptance_criteria,
            verified_facts=verified_facts,
            hypotheses=hypotheses,
            decisions=decisions,
            failed_attempts=failed_attempts,
            unknowns=unknowns,
            chained_from_handoff_id=chained_from_handoff_id,
        )

    @mcp.tool(annotations=readonly)
    def list_handoffs(project_id: str, status: str | None = "open", limit: int = 50, cursor: str | None = None) -> dict:
        """List handoff status and direction in a project. Use accepted to find work in progress, or null for all.
        Verify to_tool before taking over a handoff.
        """
        return mcp_read("list_handoffs", project_id, status, limit=limit, cursor=cursor)

    @mcp.tool(annotations=readonly)
    def get_handoff(handoff_id: str, max_chars: int = 12000, project_id: str | None = None) -> dict:
        """Read a handoff's status, direction, excerpts, and default structured payload when enabled.

        max_chars bounds body text (256-12000); record and excerpt identifiers are separate.
        Verify the project and current user authorization before acting on the contents.
        """
        result = mcp_read("get_handoff", handoff_id, max_chars, project_id=project_id)
        runtime = observe("get_handoff")
        if runtime.config.structured_handoff_enabled and isinstance(result, dict):
            resolved_pid = result.get("project_id") or project_id
            if resolved_pid:
                with runtime.store.lock:
                    use_case = build_structured_handoff_use_case(
                        runtime.store,
                        enabled=True,
                    )
                    result["structured"] = use_case.execute(
                        handoff_id,
                        resolved_pid,
                        max_chars=max_chars,
                        supports_mcp=True,
                    )
        return result

    @mcp.tool(annotations=readonly)
    def get_structured_handoff(
        handoff_id: str,
        project_id: ProjectId,
        max_chars: TextBudget = 12000,
        supports_mcp: bool = True,
    ) -> dict:
        """Read a structured handoff (default) with drift checks, or fall back to legacy G3 when disabled."""
        runtime = observe("get_structured_handoff")
        with runtime.store.lock:
            use_case = build_structured_handoff_use_case(
                runtime.store,
                enabled=runtime.config.structured_handoff_enabled,
            )
            return use_case.execute(
                handoff_id,
                project_id,
                max_chars=max_chars,
                supports_mcp=supports_mcp,
            )

    @mcp.tool(annotations=readonly)
    def batch_read_handoff_evidence(
        project_id: ProjectId,
        handoff_id: str,
        evidence_refs: Annotated[list[str], Field(min_length=1, max_length=50)],
        max_chars: TextBudget = 12000,
    ) -> dict:
        """Batch-read authorized evidence referenced by a handoff within one enabled project."""
        runtime = observe("batch_read_handoff_evidence")
        with runtime.store.lock:
            use_case = build_batch_evidence_use_case(runtime.store)
            return use_case.execute(
                project_id,
                handoff_id,
                evidence_refs,
                max_chars=max_chars,
            )

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    ))
    def update_handoff_status(handoff_id: str, status: str, project_id: str | None = None,
                              expected_status: str | None = None) -> dict:
        """Record actual progress after verifying the project, receiving tool and user authorization.

        Pass project_id and the status just read as expected_status. Mark accepted when taking over an open
        handoff, then mark done after completing the work. A conflict returns the current status without
        writing. Read it again before proceeding. Copying or reading a handoff does not change its status.
        """
        return mcp_write("update_handoff_status", handoff_id, status,
                         project_id=project_id, expected_status=expected_status)

    @mcp.tool(annotations=readonly)
    def list_memory_tasks(project_id: str, status: str | None = "active", limit: int = 20) -> dict:
        """List tracked memory tasks and checkpoint status in an enabled project."""
        return mcp_read("list_memory_tasks", project_id, status=status, limit=limit)

    @mcp.tool(annotations=readonly)
    def get_task_context(
        project_id: str,
        task_id: str | None = None,
        query: str | None = None,
        max_tokens: int = 800,
    ) -> dict:
        """Retrieve bounded task context combining the latest semantic and automatic checkpoints."""
        return mcp_read("get_task_context", project_id, task_id=task_id, query=query, max_tokens=max_tokens)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False,
    ))
    def save_checkpoint(
        project_id: str,
        summary: str,
        task_id: str | None = None,
        title: str | None = None,
        goal: str | None = None,
        completed: list[str] | None = None,
        decisions: list[str] | None = None,
        remaining: list[str] | None = None,
        files: list[str] | None = None,
        evidence_refs: list[str] | None = None,
        status: str = "active",
        source_session_id: str | None = None,
        tool: str = "unknown",
    ) -> dict:
        """Save a semantic task checkpoint (decisions, completed work, remaining steps and files).

        Resolve the project before writing. This does not authorize code edits or external execution.
        Controlled by the same local agent-write setting as handoffs.
        """
        return mcp_write(
            "save_task_checkpoint",
            project_id,
            summary,
            task_id=task_id,
            title=title,
            goal=goal,
            completed=completed,
            decisions=decisions,
            remaining=remaining,
            files=files,
            evidence_refs=evidence_refs,
            status=status,
            source_session_id=source_session_id,
            tool=tool,
        )

    register_collaboration_tools(mcp, slot, readonly)
    allowed_projects = delegation_projects()
    if not allowed_projects:
        return

    starts = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    stops = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)

    def worker(method):
        return observe(method).agent_worker

    @mcp.tool(annotations=starts)
    def start_agent_run(handoff_id: str, project_path: str, request_id: str) -> dict:
        """Queue a read-only CLI handoff. Reuse the same request ID for repeated submissions.

        The target provider receives the summary, next steps and listed file versions.
        Use only with current user authorization for that content and provider.
        """
        return worker("start_agent_run").start(handoff_id, project_path, request_id)

    @mcp.tool(annotations=readonly)
    def get_agent_run(project_id: str, run_id: str) -> dict:
        """Read the current status and any persisted result for this execution."""
        return worker("get_agent_run").runs.get(project_id, run_id)

    @mcp.tool(annotations=readonly)
    async def wait_agent_run(project_id: str, run_id: str, wait_seconds: int = 15) -> dict:
        """Wait up to 25 seconds and return the latest execution record."""
        return await worker("wait_agent_run").wait(project_id, run_id, wait_seconds)

    @mcp.tool(annotations=stops)
    def cancel_agent_run(project_id: str, run_id: str) -> dict:
        """Cancel a queued execution or request termination of a running one."""
        return worker("cancel_agent_run").cancel(project_id, run_id)

    @mcp.tool(annotations=starts)
    def retry_agent_run(project_id: str, run_id: str, request_id: str) -> dict:
        """Queue a new execution linked to an unsuccessful attempt using a fresh snapshot."""
        return worker("retry_agent_run").retry(project_id, run_id, request_id)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True,
    ))
    async def delegate_handoff(handoff_id: str, project_path: str) -> dict:
        """Run a read-only handoff and return its final answer. Prefer start_agent_run for background work."""
        jobs = worker("delegate_handoff")
        row = jobs.start(handoff_id, project_path, str(uuid4()))
        while row["status"] in ACTIVE:
            row = await jobs.wait(row["project_id"], row["id"], 25)
        if row["status"] != "succeeded":
            raise ValueError(f"execution {row['id']} {row['status']}: {row['error'] or 'no result'}")
        return {**row["result"], "run_id": row["id"]}
