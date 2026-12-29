"""Unit tests for the unified agent registry and five-capability intersection model."""

import pytest

from memory_hub.modules.agents.public import (
    CAPABILITIES,
    AgentDescriptor,
    AgentRegistry,
    AuthorizationGrant,
    DeviceInstallation,
    build_default_agent_registry,
    resolve_effective_capabilities,
)


def test_effective_capabilities_require_supported_available_and_authorized():
    desc = AgentDescriptor(
        agent_id="codex",
        display_name="Codex",
        supported_capabilities=frozenset({"capture", "recall", "handoff", "execute"}),
    )
    inst = DeviceInstallation(
        agent_id="codex",
        available_capabilities=frozenset({"capture", "recall", "execute"}),
        unavailable_reasons={"handoff": "hook_not_installed"},
    )
    grant = AuthorizationGrant(
        agent_id="codex",
        authorized_capabilities=frozenset({"capture", "handoff", "execute", "review"}),
    )
    states = resolve_effective_capabilities(desc, inst, grant)
    assert set(states) == set(CAPABILITIES)
    assert states["capture"].effective is True and states["capture"].reason == ""
    assert states["execute"].effective is True
    assert states["recall"].effective is False and states["recall"].reason == "unauthorized"
    assert states["handoff"].effective is False and states["handoff"].reason == "hook_not_installed"
    assert states["review"].effective is False and states["review"].reason == "unsupported"


def test_revoked_and_missing_grant_fail_closed():
    desc = AgentDescriptor("cursor", "Cursor", supported_capabilities=frozenset({"capture", "recall"}))
    inst = DeviceInstallation("cursor", available_capabilities=frozenset({"capture", "recall"}))

    no_grant = resolve_effective_capabilities(desc, inst, None)
    assert all(not s.effective for s in no_grant.values())
    assert no_grant["capture"].reason == "unauthorized"

    revoked = resolve_effective_capabilities(
        desc,
        inst,
        AuthorizationGrant("cursor", authorized_capabilities=frozenset({"capture"}), revoked=True),
    )
    assert revoked["capture"].effective is False
    assert revoked["capture"].reason == "revoked"


def test_default_registry_and_experimental_filtering():
    full = build_default_agent_registry(include_experimental=True)
    stable = build_default_agent_registry(include_experimental=False)
    assert {d.agent_id for d in full.list_descriptors()} == {"antigravity", "claude", "codex", "cursor"}
    assert {d.agent_id for d in stable.list_descriptors()} == {"antigravity", "claude", "codex", "cursor"}
    assert full.get_descriptor("antigravity").experimental is False
    assert full.get_descriptor("antigravity").supported_capabilities == frozenset({"capture", "recall", "handoff"})
    assert all(full.has_capture(a) for a in ("antigravity", "codex", "claude", "cursor"))

    exp_reg = AgentRegistry()
    exp_reg.register_capture(_ExperimentalCapture())
    assert {d.agent_id for d in exp_reg.list_descriptors(include_experimental=True)} == {"proto-exp"}
    assert exp_reg.list_descriptors(include_experimental=False) == []

    with pytest.raises(ValueError, match="capture"):
        AgentRegistry().register_capture(_NoCapture())


def test_unified_agent_adapter_bundles_all_capabilities(tmp_path):
    from contextlib import closing
    from memory_hub.storage.store import HubStore

    class _FakeRunner:
        def probe(self, policy):
            return {"runner_id": "codex", "supports_resume": False}

        def start(self, task):
            return {"status": "ok", "attempt_id": task["attempt_id"]}

        def interrupt(self, run):
            run["cancelled"] = True

    class _FakeRunners:
        def __init__(self):
            self._runners = {"codex": _FakeRunner()}

        def resolve(self, name):
            return self._runners[name]

    with closing(HubStore(tmp_path / "unified.sqlite3")) as store:
        pid = store.create_project("Unified", [])
        store.add_message(pid, "s1", "codex", "m1", "user", "unifiedadapterneedle", source="test", position=0)
        registry = build_default_agent_registry(store=store, runners=_FakeRunners())
        codex = registry.get_adapter("codex")
        assert codex.available_adapters() == frozenset({"capture", "recall", "handoff", "execute", "review"})
        assert codex.recall.recall(pid, "unifiedadapterneedle")
        assert codex.handoff.describe_handoff_target()["default_format"] == "structured_v1"
        assert codex.execute.probe({})["runner_id"] == "codex"
        assert codex.execute.start({"attempt_id": "a1"}, {})["status"] == "ok"

        antigravity = registry.get_adapter("antigravity")
        assert antigravity.available_adapters() == frozenset({"capture", "recall", "handoff"})


class _ExperimentalCapture:
    descriptor = AgentDescriptor("proto-exp", "Proto Exp", experimental=True, supported_capabilities=frozenset({"capture"}))


class _NoCapture:
    descriptor = AgentDescriptor("meta-only", "Meta", supported_capabilities=frozenset({"recall"}))
