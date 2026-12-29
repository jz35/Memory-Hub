"""SQLite adapter implementing HandoffStorePort over HubStore."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

from ....common import utcnow
from ....storage.sanitize import sanitize
from ..domain.models import StructuredHandoff


def probe_project_workspace_state(store, project_id: str, task_id: str | None = None) -> dict:
    """Safely probe git HEAD and dirty status digest for a project's primary root."""
    del task_id
    try:
        proj = store.projects.require(project_id)
    except Exception:
        return {}
    roots = proj.get("roots") or []
    if not roots:
        return {}
    root = Path(roots[0])
    if not root.is_dir():
        return {}
    try:
        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if head_proc.returncode != 0:
            return {}
        head = head_proc.stdout.strip() or None
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        digest = "sha256:" + hashlib.sha256(
            f"{head or ''}\n{status_proc.stdout}".encode("utf-8", errors="replace")
        ).hexdigest()[:24]
        return {"git_head": head, "workspace_digest": digest}
    except (OSError, subprocess.SubprocessError):
        return {}


def _sanitize_handoff(handoff: StructuredHandoff) -> StructuredHandoff:
    data = handoff.to_dict()
    data["title"] = sanitize(data["title"])
    data["original_requirement_ref"] = sanitize(data["original_requirement_ref"])
    for req in data["requirements"]:
        req["text"] = sanitize(req["text"])
        req["source_ref"] = sanitize(req["source_ref"])
    for key in ("constraints", "acceptance_criteria", "progress", "next_steps", "files"):
        data[key] = [sanitize(item) for item in data[key]]
    for group in ("verified_facts", "hypotheses", "decisions", "failed_attempts", "unknowns"):
        for item in data[group]:
            item["statement"] = sanitize(item["statement"])
            item["evidence_refs"] = [sanitize(ref) for ref in item["evidence_refs"]]
            item["stale_reason"] = sanitize(item["stale_reason"])
    return StructuredHandoff.from_dict(data)


class SqliteHandoffPort:
    """Adapts HandoffStorePort to HubStore without bypassing project or pause checks."""

    def __init__(self, store, *, workspace_probe=None) -> None:
        self.store = store
        self.workspace_probe = workspace_probe

    def require_enabled_project(self, project_id: str) -> dict:
        return dict(self.store.projects.require(project_id))

    def get_legacy_handoff(self, handoff_id: str, project_id: str, *, max_chars: int = 12000) -> dict:
        return self.store.get_handoff(handoff_id, max_chars=max_chars, project_id=project_id)

    def save_structured_handoff(self, handoff: StructuredHandoff) -> dict:
        clean = _sanitize_handoff(handoff)
        payload = json.dumps(clean.to_dict(), ensure_ascii=False, sort_keys=True)
        now = utcnow()
        with self.store.transaction():
            self.store.projects.require(clean.project_id)
            row = self.store.db.execute(
                "SELECT id FROM handoffs WHERE id=? AND project_id=? AND removed_at IS NULL",
                (clean.handoff_id, clean.project_id),
            ).fetchone()
            if row is None:
                raise ValueError("handoff not found in this project")
            self.store.db.execute(
                "INSERT INTO structured_handoffs("
                "handoff_id,project_id,schema_version,payload_json,task_id,task_version,"
                "git_head,workspace_digest,chained_from_handoff_id,created_at,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(handoff_id) DO UPDATE SET "
                "schema_version=excluded.schema_version,"
                "payload_json=excluded.payload_json,"
                "task_id=excluded.task_id,"
                "task_version=excluded.task_version,"
                "git_head=excluded.git_head,"
                "workspace_digest=excluded.workspace_digest,"
                "chained_from_handoff_id=excluded.chained_from_handoff_id,"
                "updated_at=excluded.updated_at "
                "WHERE structured_handoffs.project_id=excluded.project_id",
                (
                    clean.handoff_id,
                    clean.project_id,
                    clean.schema_version,
                    payload,
                    clean.binding.task_id,
                    clean.binding.task_version,
                    clean.binding.git_head,
                    clean.binding.workspace_digest,
                    clean.chained_from_handoff_id,
                    now,
                    now,
                ),
            )
        return {
            "handoff_id": clean.handoff_id,
            "project_id": clean.project_id,
            "schema_version": clean.schema_version,
            "updated_at": now,
        }

    def load_structured_handoff(self, handoff_id: str, project_id: str) -> StructuredHandoff | None:
        row = self.store.db.execute(
            "SELECT sh.payload_json FROM structured_handoffs sh "
            "JOIN handoffs h ON h.id=sh.handoff_id "
            "JOIN projects p ON p.id=sh.project_id "
            "WHERE sh.handoff_id=? AND sh.project_id=? AND p.enabled=1 AND h.removed_at IS NULL",
            (handoff_id, project_id),
        ).fetchone()
        if row is None:
            return None
        return StructuredHandoff.from_dict(json.loads(row["payload_json"]))

    def get_workspace_state(self, project_id: str, task_id: str | None = None) -> dict:
        state: dict = {}
        if self.workspace_probe is not None:
            probed = self.workspace_probe(project_id, task_id)
            if isinstance(probed, dict):
                state.update(probed)
        if task_id is not None and "task_version" not in state:
            row = self.store.db.execute(
                "SELECT state_version FROM collaboration_tasks WHERE id=? AND project_id=?",
                (task_id, project_id),
            ).fetchone()
            if row is not None:
                state["task_version"] = row["state_version"]
        return state

    def read_evidence_batch(
        self,
        project_id: str,
        handoff_id: str,
        evidence_refs: tuple[str, ...],
        *,
        max_chars: int = 12000,
    ) -> dict:
        self.store.projects.require(project_id)
        handoff_row = self.store.db.execute(
            "SELECT id FROM handoffs WHERE id=? AND project_id=? AND removed_at IS NULL",
            (handoff_id, project_id),
        ).fetchone()
        if handoff_row is None:
            raise ValueError("handoff not found in this project")

        embedded_by_ref: dict[str, list[dict]] = {}
        structured = self.load_structured_handoff(handoff_id, project_id)
        if structured is not None:
            for group_name, items in (
                ("fact", structured.verified_facts),
                ("decision", structured.decisions),
                ("failed_attempt", structured.failed_attempts),
                ("hypothesis", structured.hypotheses),
                ("unknown", structured.unknowns),
            ):
                for item in items:
                    for ref in item.evidence_refs:
                        embedded_by_ref.setdefault(ref, []).append(
                            {
                                "source": "structured_handoff",
                                "kind": group_name,
                                "statement": item.statement,
                                "stale": item.stale,
                                "stale_reason": item.stale_reason,
                            }
                        )

        remaining = max_chars
        items_out: list[dict] = []
        missing_refs: list[str] = []
        truncated = False

        for ref in evidence_refs:
            found_entry: dict | None = None
            msg = self.store.db.execute(
                "SELECT id, session_id, role, timestamp, text FROM messages "
                "WHERE project_id=? AND (id=? OR native_key=?) LIMIT 1",
                (project_id, ref, ref),
            ).fetchone()
            if msg is not None:
                found_entry = {
                    "ref": ref,
                    "source": "message",
                    "id": msg["id"],
                    "session_id": msg["session_id"],
                    "role": msg["role"],
                    "timestamp": msg["timestamp"],
                    "text": sanitize(msg["text"]),
                }
            else:
                ev = self.store.db.execute(
                    "SELECT e.id, e.task_id, e.kind, e.cleared FROM collaboration_evidence e "
                    "JOIN collaboration_tasks t ON t.id=e.task_id "
                    "WHERE e.id=? AND t.project_id=? LIMIT 1",
                    (ref, project_id),
                ).fetchone()
                if ev is not None:
                    chunks = self.store.db.execute(
                        "SELECT body FROM collaboration_chunks WHERE evidence_id=? ORDER BY part",
                        (ev["id"],),
                    ).fetchall()
                    text = "" if ev["cleared"] else "".join(row["body"] for row in chunks)
                    found_entry = {
                        "ref": ref,
                        "source": "collaboration_evidence",
                        "id": ev["id"],
                        "task_id": ev["task_id"],
                        "kind": ev["kind"],
                        "cleared": bool(ev["cleared"]),
                        "text": sanitize(text),
                    }
                elif ref in embedded_by_ref:
                    combined = "\n".join(entry["statement"] for entry in embedded_by_ref[ref])
                    found_entry = {
                        "ref": ref,
                        "source": "structured_handoff",
                        "entries": embedded_by_ref[ref],
                        "text": sanitize(combined),
                    }

            if found_entry is None:
                missing_refs.append(ref)
                continue

            text = found_entry.get("text", "")
            if remaining <= 0:
                truncated = True
                break
            if len(text) > remaining:
                found_entry["text"] = text[:remaining]
                found_entry["truncated"] = True
                items_out.append(found_entry)
                remaining = 0
                truncated = True
                break
            remaining -= len(text)
            items_out.append(found_entry)

        return {
            "project_id": project_id,
            "handoff_id": handoff_id,
            "items": items_out,
            "missing_refs": missing_refs,
            "truncated": truncated,
            "remaining_chars": remaining,
        }
