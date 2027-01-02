"""Tests for declarative JSONL config validation/adapter and experimental Antigravity correlation."""

import json
from pathlib import Path

import pytest

from memory_hub.modules.agents.public import (
    AdapterSource,
    AntigravityCaptureAdapter,
    DeclarativeJsonlCaptureAdapter,
    validate_declarative_jsonl_config,
)
from tests.modules._adapter_helpers import collect_adapter_events

EXAMPLE_CONFIG = Path(__file__).resolve().parents[2] / "examples" / "custom-agent-jsonl.json"


def test_example_declarative_jsonl_config_validates_and_reads(tmp_path):
    raw = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    compiled = validate_declarative_jsonl_config(raw)
    assert compiled.version == 1
    assert compiled.agent_id == "example-jsonl-agent"
    assert compiled.routing == "cwd"

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    proj = tmp_path / "project"
    proj.mkdir()
    log = log_dir / "session.jsonl"
    log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "conversation": {"id": "c1"},
                        "speaker": {"role": "human"},
                        "message": {"id": "m1", "text": "visible question"},
                        "workspace": {"cwd": str(proj)},
                        "created_at": "2026-12-20T00:00:00Z",
                        "visibility": {"public": True},
                    }
                ),
                json.dumps(
                    {
                        "conversation": {"id": "c1"},
                        "speaker": {"role": "model"},
                        "message": {"id": "m2", "text": "hidden internal"},
                        "workspace": {"cwd": str(proj)},
                        "visibility": {"public": False},
                    }
                ),
                "{corrupt",
                json.dumps(
                    {
                        "conversation": {"id": "c1"},
                        "speaker": {"role": "model"},
                        "message": {"id": "m3", "text": "visible answer"},
                        "workspace": {"cwd": str(proj)},
                        "visibility": {"public": True},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    local_cfg = {**raw, "source": {**raw["source"], "root": str(log_dir)}}
    adapter = DeclarativeJsonlCaptureAdapter(local_cfg)
    assert adapter.descriptor.supported_capabilities == frozenset({"capture"})
    events, _, diagnostics = collect_adapter_events(
        adapter, AdapterSource(agent_id=compiled.agent_id, path=str(log_dir))
    )
    assert [(e.role, e.content) for e in events] == [
        ("user", "visible question"),
        ("assistant", "visible answer"),
    ]
    assert any(d["code"] == "invalid_transcript" for d in diagnostics)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda c: {**c, "script": "print(1)"},
        lambda c: {**c, "fields": {**c["fields"], "text": "message.$(whoami)"}},
        lambda c: {**c, "roles": {"reasoning": "assistant"}},
        lambda c: {**c, "version": 2},
        lambda c: {**c, "source": {**c["source"], "max_record_bytes": 16}},
        lambda c: {**c, "fields": {k: v for k, v in c["fields"].items() if k != "cwd"}},
    ],
)
def test_declarative_jsonl_rejects_unsafe_or_invalid_configs(mutator):
    raw = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        validate_declarative_jsonl_config(mutator(raw))


def test_antigravity_experimental_correlation_and_unknown_format(tmp_path):
    root = tmp_path / "ag"
    exact_dir = root / "conv-exact"
    ambig_dir = root / "conv-ambig"
    missing_dir = root / "conv-missing"
    for d in (exact_dir, ambig_dir, missing_dir):
        d.mkdir(parents=True)

    proj_a = str((tmp_path / "repo_a").resolve())
    proj_b = str((tmp_path / "repo_b").resolve())

    (exact_dir / "metadata.json").write_text(json.dumps({"workspace_paths": [proj_a]}), encoding="utf-8")
    (exact_dir / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "e1", "role": "user", "text": "find root cause"}),
                json.dumps({"type": "future_unknown_event", "payload": {"x": 1}}),
                json.dumps({"id": "e2", "role": "assistant", "content": "found it"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (ambig_dir / "workspace.json").write_text(
        json.dumps({"active_workspaces": [proj_a, proj_b]}), encoding="utf-8"
    )
    (ambig_dir / "transcript.jsonl").write_text(
        json.dumps({"id": "a1", "role": "user", "text": "ambiguous chat"}) + "\n", encoding="utf-8"
    )

    (missing_dir / "transcript.jsonl").write_text(
        json.dumps({"id": "m1", "role": "user", "text": "orphan chat"}) + "\n", encoding="utf-8"
    )

    adapter = AntigravityCaptureAdapter()
    assert adapter.descriptor.experimental is False
    assert adapter.descriptor.supported_capabilities == frozenset({"capture", "recall", "handoff"})
    source = AdapterSource(agent_id="antigravity", path=str(root))
    assert len(adapter.discover((str(root),))) == 1

    sessions = {s.native_session_id: s for s in adapter.enumerate(source)}
    assert set(sessions) == {"conv-exact", "conv-ambig", "conv-missing"}

    assert sessions["conv-exact"].hint.confidence == "exact"
    assert sessions["conv-exact"].hint.cwd == proj_a

    assert sessions["conv-ambig"].hint.confidence == "ambiguous"
    assert sessions["conv-ambig"].hint.cwd == ""
    assert set(sessions["conv-ambig"].hint.candidate_paths) == {proj_a, proj_b}

    assert sessions["conv-missing"].hint.confidence == "missing"
    assert sessions["conv-missing"].hint.cwd == ""

    batch_exact = adapter.read(source, sessions["conv-exact"])
    assert [(e.role, e.content) for e in batch_exact.events] == [
        ("user", "find root cause"),
        ("assistant", "found it"),
    ]
    assert any(d["code"] == "unknown_format" for d in batch_exact.diagnostics)

    batch_ambig = adapter.read(source, sessions["conv-ambig"])
    assert batch_ambig.events[0].cwd == ""  # Never silently guess one candidate project
