"""P3 verification: test-only FakeAgent E2E, 5-capability truth table, and config migration."""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from memory_hub.api.app import create_app
from memory_hub.collaboration_models import ExecutionPolicy, LeadRef, ReviewDecision, RunResult, TaskSpec
from memory_hub.config import HubConfig
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.integrations.collaboration_worker import CollaborationWorker
from memory_hub.integrations.collaboration_policy import digest
from memory_hub.integrations.worker_runner import RunnerCapabilities, RunnerRegistry
from memory_hub.models import Source
from memory_hub.modules.agents.public import (
    CAPABILITIES,
    AdapterSource,
    AgentDescriptor,
    AgentRegistry,
    AuthorizationGrant,
    CapturedEvent,
    Checkpoint,
    DeviceInstallation,
    ProjectCapabilityContext,
    ProjectHint,
    ReadBatch,
    SessionRef,
    UnifiedAgentAdapter,
    WatchSpec,
    build_default_agent_registry,
    evaluate_project_capabilities,
    resolve_effective_capabilities,
    stable_event_id,
)
from memory_hub.modules.agents.infrastructure.capability_adapters import (
    CollaborationReviewAdapter,
    StoreRecallAdapter,
    StructuredHandoffTargetAdapter,
)
from memory_hub.modules.handoff.public import (
    build_batch_evidence_use_case,
    build_structured_handoff_use_case,
)
from memory_hub.retrieval.web_queries import conversations
from memory_hub.storage.store import HubStore
from tests.integrations.test_task_workspace import repo as collab_repo  # noqa: F401
from tests.storage.test_collaboration import approved, grant


class _FakeLogCaptureAdapter:
    """Minimal test-only CaptureAdapter watching *.fakelog without editing any core file."""

    cursor_version = 1
    compatible_cursor_versions = (1,)
    descriptor = AgentDescriptor(
        agent_id="fakeagent",
        display_name="FakeAgent",
        experimental=False,
        supported_capabilities=frozenset({"capture", "recall", "handoff", "execute", "review"}),
        description="Test-only pluggable agent",
    )

    def discover(self, roots: tuple[str, ...] = ()) -> tuple[AdapterSource, ...]:
        return tuple(
            AdapterSource(agent_id="fakeagent", path=str(Path(r).resolve()), source_id=f"fakeagent:{r}")
            for r in roots
            if Path(r).exists()
        )

    def enumerate(self, source: AdapterSource) -> tuple[SessionRef, ...]:
        root = Path(source.path).resolve()
        out = []
        for path in sorted(root.rglob("*.fakelog")):
            if path.is_symlink() or not path.is_file():
                continue
            ref = SessionRef(
                agent_id="fakeagent",
                source_key=f"fakeagent:{path.resolve()}",
                path=str(path),
                native_session_id=path.stem,
                physical_path=str(path),
            )
            hint = self.resolve(source, ref)
            out.append(
                SessionRef(
                    agent_id=ref.agent_id,
                    source_key=ref.source_key,
                    path=ref.path,
                    native_session_id=ref.native_session_id,
                    physical_path=ref.physical_path,
                    hint=hint,
                )
            )
        return tuple(out)

    def resolve(self, source: AdapterSource, session: SessionRef) -> ProjectHint:
        path = Path(session.path)
        if not path.is_file():
            return ProjectHint(confidence="missing")
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            cwd = obj.get("cwd", "")
            if cwd:
                return ProjectHint(cwd=cwd, workspace_path=cwd, candidate_paths=(cwd,), confidence="exact")
        return ProjectHint(confidence="missing")

    def read(
        self,
        source: AdapterSource,
        session: SessionRef,
        checkpoint: Checkpoint | None = None,
        *,
        max_bytes: int = 512 * 1024,
    ) -> ReadBatch:
        path = Path(session.path)
        stat = path.stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
        offset = checkpoint.offset if (checkpoint is not None and checkpoint.identity == identity) else 0
        generation = checkpoint.generation if checkpoint is not None else 0
        rewritten = False
        if stat.st_size < offset:
            offset = 0
            generation += 1
            rewritten = True
        consumed = hashlib.sha256()
        events = []
        end = offset
        hit_eof = False
        with path.open("rb") as fh:
            if offset:
                consumed.update(fh.read(offset))
            while end - offset < max_bytes:
                start = fh.tell()
                raw = fh.readline()
                if not raw:
                    hit_eof = True
                    break
                if not raw.endswith(b"\n"):
                    break
                consumed.update(raw)
                end = fh.tell()
                if not raw.strip():
                    continue
                obj = json.loads(raw.decode("utf-8"))
                events.append(
                    CapturedEvent(
                        agent_id="fakeagent",
                        source_key=session.source_key,
                        native_session_id=obj["session"],
                        event_id=stable_event_id(
                            session.source_key, generation, start, 0, native_id=obj.get("id", "")
                        ),
                        source_order=start,
                        role=obj["role"],
                        kind="subagent" if obj.get("parent") else "message",
                        content=obj["text"],
                        timestamp=obj.get("ts"),
                        cwd=obj["cwd"],
                        native_event_id=obj.get("id", ""),
                        parent_session_id=obj.get("parent", ""),
                        agent_label=obj.get("label", ""),
                    )
                )
        finished = hit_eof or end == stat.st_size
        cp = Checkpoint(
            source_key=session.source_key,
            adapter_id="fakeagent",
            cursor_version=1,
            offset=end,
            generation=generation,
            prefix_hash=consumed.hexdigest(),
            identity=identity,
            cursor={"finished": finished, "rewritten": rewritten},
        )
        return ReadBatch(events=tuple(events), candidate_checkpoint=cp, has_more=False)

    def watch_spec(self, source: AdapterSource) -> WatchSpec:
        return WatchSpec(
            agent_id="fakeagent",
            root=str(Path(source.path).resolve()),
            include_globs=("*.fakelog",),
        )


class _FakeExecRunner:
    def __init__(self, *, cancel_mode: bool = False, session_id: str = "fake-sess"):
        from threading import Event

        self.calls: list[tuple[str, str]] = []
        self.cancel_mode = cancel_mode
        self.session_id = session_id
        self.started = Event()

    def capabilities(self):
        return RunnerCapabilities("fakeagent", True)

    def probe(self, policy):
        self.calls.append(("probe", policy.registered_root))
        return self.capabilities()

    def start(self, run):
        self.calls.append(("start", run.attempt_id))
        run.bind(self.session_id, "model")
        if self.cancel_mode:
            self.started.set()
            run.cancel.wait(2.0)
            return RunResult(None, True, "cancelled", "", 0, False)
        run.tools.call("write", {"path": "a", "text": "fake-first"})
        return RunResult(0, False, "success", "untrusted", 0, True)

    def resume(self, run, session):
        self.calls.append(("resume", session))
        run.bind(session, "model")
        run.tools.call("write", {"path": "a", "text": "fake-resumed"})
        return RunResult(0, False, "success", "untrusted", 0, True)

    def interrupt(self, run):
        self.calls.append(("interrupt", run.attempt_id))


def _fake_line(session: str, cwd: str, role: str, text: str, msg_id: str, **extra) -> str:
    return json.dumps({"session": session, "cwd": cwd, "role": role, "text": text, "id": msg_id, **extra}) + "\n"


def _register_fake(registry: AgentRegistry, store=None, *, with_execute: bool = False, with_review: bool = False):
    cap = _FakeLogCaptureAdapter()
    registry.register_agent(
        UnifiedAgentAdapter(
            descriptor=cap.descriptor,
            capture=cap,
            recall=StoreRecallAdapter(store) if store is not None else None,
            handoff=StructuredHandoffTargetAdapter("fakeagent"),
            execute=None,
            review=CollaborationReviewAdapter(store, "fakeagent") if (store is not None and with_review) else None,
        ),
        replace=True,
    )
    if with_execute:
        runner = _FakeExecRunner()
        registry.register_runner(runner, replace=True)
        return runner
    return None


def test_fake_agent_capture_recall_handoff_discovery_and_isolation(tmp_path):
    proj_a = (tmp_path / "proj_a").resolve()
    proj_b = (tmp_path / "proj_b").resolve()
    logs = (tmp_path / "fake_logs").resolve()
    for d in (proj_a, proj_b, logs):
        d.mkdir()

    file_a = logs / "alpha.fakelog"
    file_b = logs / "beta.fakelog"
    file_a.write_text(
        _fake_line("fs-a", str(proj_a), "user", "fakealpha_init", "fa-1", parent="fs-parent", label="worker"),
        encoding="utf-8",
    )
    file_b.write_text(
        _fake_line("fs-b", str(proj_b), "user", "fakebeta_secret", "fb-1"),
        encoding="utf-8",
    )

    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pa = store.create_project("Alpha", [str(proj_a)])
        pb = store.create_project("Beta", [str(proj_b)])
        registry = build_default_agent_registry(store=store)
        _register_fake(registry, store=store)

        # DiscoveryManager accepts FakeAgent via shared registry.
        discovery = DiscoveryManager(store, registry=registry)
        reg = discovery.register(pa, "fakeagent", str(logs), include_history=True)
        assert reg["tool"] == "fakeagent"
        discovered_sources = discovery.sources()
        assert any(s.tool == "fakeagent" for s in discovered_sources)

        col = Collector(store, [Source("fakeagent", str(logs))], discovery=discovery, registry=registry)
        col.scan_once()
        # Alpha sees only Alpha message; Beta sees only Beta message.
        a_items = store.search_context(pa, "fakealpha_init")["items"]
        assert len(a_items) == 1 and a_items[0]["session_id"].startswith("fakeagent:")
        assert store.search_context(pa, "fakebeta_secret")["items"] == []
        assert len(store.search_context(pb, "fakebeta_secret")["items"]) == 1

        # Recall adapter & web_queries.conversations work with registered agent IDs.
        recalled = registry.get_recall("fakeagent").recall(pa, "fakealpha_init")
        assert len(recalled) == 1
        conv_page = conversations(
            store,
            {"project_id": pa, "tool": "fakeagent", "include_subagents": "1"},
            allowed_tools=registry.list_capture_ids(),
        )
        assert len(conv_page["items"]) == 1 and conv_page["items"][0]["tool"] == "fakeagent"

        # Targeted append on *.fakelog works without hardcoded extensions.
        with file_a.open("ab") as fh:
            fh.write(_fake_line("fs-a", str(proj_a), "assistant", "fakealpha_live", "fa-2").encode("utf-8"))
        assert col.enqueue_changed_paths([str(file_a)]) >= 1
        col.sync_targeted()
        assert len(store.search_context(pa, "fakealpha_live")["items"]) == 1

        # Truncation / rewrite recovery produces new messages cleanly.
        file_a.write_text(_fake_line("fs-a", str(proj_a), "user", "fakealpha_rotated", "fa-3"), encoding="utf-8")
        col.scan_once()
        assert len(store.search_context(pa, "fakealpha_rotated")["items"]) == 1

        # Handoff creation, structured read, and batch evidence read all accept FakeAgent.
        hid = store.create_handoff(
            pa,
            "Fake Handoff",
            "Pass to fakeagent",
            ["continue"],
            ["a.py"],
            "fakeagent",
            from_tool="codex",
            allowed_tools=registry.list_handoff_ids(),
        )["id"]
        structured = build_structured_handoff_use_case(store).execute(hid, pa)
        assert structured["format"] == "structured_v1"
        assert structured["structured"]["to_tool"] == "fakeagent"
        ev = build_batch_evidence_use_case(store).execute(pa, hid, [a_items[0]["id"]])
        assert len(ev["items"]) == 1

        # Lineage recorded via generic note_session path.
        sess = store.db.execute(
            "SELECT parent_session_id, agent_label FROM sessions WHERE id=?", ("fakeagent:fs-a",)
        ).fetchone()
        assert sess is not None and sess["parent_session_id"] == "fakeagent:fs-parent"
        assert sess["agent_label"] == "worker"


@pytest.mark.asyncio
async def test_fake_agent_executes_resumes_and_cancels_through_execute_adapter(collab_repo):  # noqa: F811
    reg = build_default_agent_registry(store=collab_repo.hub)
    runner = _register_fake(reg, store=collab_repo.hub, with_execute=True, with_review=True)
    row = collab_repo.c.policy(collab_repo.p)
    pol_dict = dict(row["policy"])
    pol_dict["allowed_runners"] = ("fakeagent",)
    pol_dict["allowed_paths"] = tuple(pol_dict["allowed_paths"])
    pol_dict["allowed_commands"] = tuple(pol_dict["allowed_commands"])
    pol_dict["command_argv"] = tuple((k, tuple(v)) for k, v in pol_dict["command_argv"])
    new_pol = ExecutionPolicy(**pol_dict)
    rev = row["revision"]
    collab_repo.c.configure_project(
        collab_repo.p, new_pol, grant(collab_repo.p, "configure", rev, digest(new_pol)), rev
    )
    next_rev = collab_repo.c.policy(collab_repo.p)["revision"]
    worker = CollaborationWorker(collab_repo.hub, collab_repo.m, RunnerRegistry(), agent_registry=reg)
    spec = TaskSpec("fake change", "inspect", "fakeagent", ("a",), (), LeadRef("lead"), next_rev)
    task = approved(collab_repo.c, collab_repo.p, spec, key="a")

    await worker.tick()
    await worker.drain()
    assert ("probe", str(collab_repo.root)) in runner.calls
    assert any(kind == "start" for kind, _ in runner.calls)
    detail = collab_repo.c.get_task(collab_repo.p, task["id"])
    assert detail["review_state"] == "pending", (
        detail["state"], detail["execution_state"], detail["review_state"], detail["wait_reason"]
    )

    # Review via unified CollaborationReviewAdapter requests changes -> next tick calls ExecuteAdapter.resume.
    rev_res = reg.get_review("fakeagent").review({
        "project_id": collab_repo.p,
        "task_id": task["id"],
        "expected_version": detail["state_version"],
        "decision": ReviewDecision(
            detail["attempt_id"],
            detail["revision"],
            detail["code_digest"],
            "changes_requested",
            "apply resume",
            ("test",),
        ),
    })
    assert rev_res["review_state"] == "changes_requested"
    await worker.tick()
    await worker.drain()
    assert ("resume", "fake-sess") in runner.calls

    # Complete/cancel task1 to release the single-writer slot before testing cancel on task2.
    await worker.cancel(collab_repo.p, task["id"])
    await worker.drain()

    # Cancellation routes through ExecuteAdapter.cancel -> runner.interrupt.
    cancel_runner = _FakeExecRunner(cancel_mode=True, session_id="fake-sess-cancel")
    reg.register_runner(cancel_runner, replace=True)
    spec2 = TaskSpec("fake cancel", "inspect", "fakeagent", ("a",), (), LeadRef("lead"), next_rev)
    task2 = approved(collab_repo.c, collab_repo.p, spec2, key="b")
    await worker.tick()
    assert await asyncio.to_thread(cancel_runner.started.wait, 5.0)
    await worker.cancel(collab_repo.p, task2["id"])
    await worker.drain()
    assert any(kind == "interrupt" for kind, _ in cancel_runner.calls), cancel_runner.calls


def test_ui_state_reflects_fake_agent_and_unavailable_execute(tmp_path):
    cfg = HubConfig.initialize(tmp_path / "data")
    proj = tmp_path / "proj"
    proj.mkdir()
    with TestClient(create_app(cfg), base_url="http://127.0.0.1:8765") as client:
        runtime = client.app.app.state.runtime
        _register_fake(runtime.agent_registry, store=runtime.store, with_execute=False)
        hdr = {"Authorization": f"Bearer {cfg.admin_token}"}
        pid = client.post(
            "/admin/action", json={"action": "project_add", "name": "UIProj", "paths": [str(proj)]}, headers=hdr
        ).json()["id"]
        ticket = client.post("/admin/action", json={"action": "ui_ticket"}, headers=hdr).json()["ticket"]
        sess = client.post(
            "/api/ui/session",
            json={"ticket": ticket},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert sess.status_code == 200
        state = client.get("/api/ui/state").json()
        rows = {row["agent_id"]: row for row in state["agent_capabilities"][pid]}
        assert "fakeagent" in rows
        fake_caps = rows["fakeagent"]["capabilities"]
        assert fake_caps["recall"]["effective"] is True
        assert fake_caps["handoff"]["effective"] is True
        # No execute runner registered on this device -> unavailable (never falsely effective).
        assert fake_caps["execute"]["supported"] is True
        assert fake_caps["execute"]["available"] is False
        assert fake_caps["execute"]["effective"] is False
        assert fake_caps["execute"]["reason"] == "unavailable"


def test_five_capability_truth_table_across_all_agent_types():
    reg = build_default_agent_registry(include_experimental=True)
    _register_fake(reg, store=None, with_execute=False)
    custom_id = "custom-" + "a" * 32
    reg.register_descriptor(
        AgentDescriptor(custom_id, "CustomJSONL", supported_capabilities=frozenset({"capture"}))
    )

    for agent_id in ("codex", "claude", "cursor", "antigravity", custom_id, "fakeagent"):
        desc = reg.get_descriptor(agent_id)
        # 1. Supported & available & authorized -> effective
        all_caps = desc.supported_capabilities
        ok_states = resolve_effective_capabilities(
            desc,
            DeviceInstallation(agent_id, available_capabilities=all_caps),
            AuthorizationGrant(agent_id, authorized_capabilities=all_caps),
        )
        for cap in CAPABILITIES:
            if cap in all_caps:
                assert ok_states[cap].effective is True
            else:
                assert ok_states[cap].effective is False and ok_states[cap].reason == "unsupported"

        # 2. Device missing -> unavailable
        missing_states = resolve_effective_capabilities(
            desc,
            DeviceInstallation(agent_id, available_capabilities=frozenset()),
            AuthorizationGrant(agent_id, authorized_capabilities=all_caps),
        )
        for cap in all_caps:
            assert missing_states[cap].effective is False and missing_states[cap].reason == "unavailable"

        # 3. Revoked -> revoked
        rev_states = resolve_effective_capabilities(
            desc,
            DeviceInstallation(agent_id, available_capabilities=all_caps),
            AuthorizationGrant(agent_id, authorized_capabilities=all_caps, revoked=True),
        )
        for cap in all_caps:
            assert rev_states[cap].effective is False and rev_states[cap].reason == "revoked"

    # Paused project blocks every supported capability in project matrix.
    paused_rows = {
        r["agent_id"]: r
        for r in evaluate_project_capabilities(
            reg,
            ProjectCapabilityContext(
                project_id="p1",
                project_enabled=False,
                capture_sources={a: {"configured": True, "enabled": True} for a in ("codex", "claude", "cursor", "antigravity", "fakeagent")},
                collaboration_enabled=True,
                allowed_runners=frozenset({"codex", "claude", "fakeagent"}),
                reviewer="codex",
            ),
        )
    }
    for agent_id in ("codex", "claude", "cursor", "antigravity", "fakeagent"):
        for cap, state in paused_rows[agent_id]["capabilities"].items():
            if state["supported"]:
                assert state["effective"] is False and state["reason"] == "project_paused", (agent_id, cap, state)


@pytest.mark.parametrize("retired_value", [None, True, False])
def test_retired_config_keys_migration_matrix(tmp_path, retired_value):
    cfg = HubConfig.initialize(tmp_path / "cfg")
    cfg_path = cfg.data_dir / "config.json"
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["sources"] = [{"tool": "codex", "path": str(tmp_path / "codex"), "enabled": True}]
    raw["allow_agent_handoff_writes"] = False
    raw["hook_mode"] = "strict"
    if retired_value is not None:
        raw["targeted_scheduling"] = retired_value
        raw["use_adapter_registry"] = retired_value
        raw["structured_handoff_enabled"] = retired_value
        raw["structured_handoff_experimental"] = retired_value
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = HubConfig.load(cfg.data_dir)
    assert loaded.allow_agent_handoff_writes is False
    assert loaded.hook_mode == "strict"
    assert len(loaded.sources) == 1 and loaded.sources[0].tool == "codex"
    assert loaded.read_token == cfg.read_token
    assert loaded.admin_token == cfg.admin_token
    if retired_value is None:
        assert loaded.deprecated_settings == {}
    else:
        assert set(loaded.deprecated_settings) == {
            "targeted_scheduling",
            "use_adapter_registry",
            "structured_handoff_enabled",
            "structured_handoff_experimental",
        }
    loaded.save()
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    for key in ("targeted_scheduling", "use_adapter_registry", "structured_handoff_enabled", "structured_handoff_experimental"):
        assert key not in saved
