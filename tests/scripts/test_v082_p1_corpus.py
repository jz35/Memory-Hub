"""Unit and fault-injection tests for scripts/v082_p1_corpus.py."""

from __future__ import annotations

from contextlib import closing
import importlib.util
from pathlib import Path

from memory_hub.ingestion.collector import Collector
from memory_hub.storage.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_SCRIPT = REPO_ROOT / "scripts" / "v082_p1_corpus.py"


def _load_corpus():
    spec = importlib.util.spec_from_file_location("v082_p1_corpus", CORPUS_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ingest_manifest(tmp_path: Path, mod, **gen_kwargs):
    manifest = mod.generate_corpus(tmp_path / "corpus", **gen_kwargs)
    db_path = tmp_path / "hub.sqlite3"
    with closing(HubStore(db_path)) as store:
        project_ids = {
            key: store.create_project(key, [path]) for key, path in manifest["projects"].items()
        }
        sources = mod.build_sources(manifest, project_ids, store=store)
        collector = Collector(store, sources, targeted_scheduling=True, use_adapter_registry=True)
        while collector.scan_once():
            pass
    return db_path, manifest, project_ids


def test_xs_codex_only_integrity_passes(tmp_path):
    mod = _load_corpus()
    db_path, manifest, project_ids = _ingest_manifest(tmp_path, mod, scale="XS", profile="codex_only")
    report = mod.verify_corpus_integrity(db_path, manifest, project_ids)
    assert report["passed"] is True, report
    assert report["expected_total"] == 1_000
    assert report["actual_total"] == 1_000
    assert report["missing_count"] == 0
    assert report["unexpected_or_duplicate_count"] == 0
    assert report["content_mismatch_count"] == 0
    assert report["source_mismatch_count"] == 0
    assert report["project_mismatch_count"] == 0
    assert report["order_violation_count"] == 0


def test_mixed_agents_all_five_adapters_integrity_passes(tmp_path):
    mod = _load_corpus()
    db_path, manifest, project_ids = _ingest_manifest(
        tmp_path,
        mod,
        scale="XS",
        profile="mixed_agents",
        sources_override=5,
        files_override=10,
        messages_override=100,
    )
    tools = {s["tool"] for s in manifest["sources"]}
    assert "codex" in tools
    assert "claude" in tools
    assert "cursor" in tools
    assert "antigravity" in tools
    assert mod.CUSTOM_AGENT_ID in tools
    report = mod.verify_corpus_integrity(db_path, manifest, project_ids)
    assert report["passed"] is True, report
    assert report["expected_total"] == 100
    assert report["actual_total"] == 100


def test_verifier_catches_equal_count_loss_and_duplicate(tmp_path):
    mod = _load_corpus()
    db_path, manifest, project_ids = _ingest_manifest(
        tmp_path, mod, scale="XS", profile="codex_only", sources_override=2, files_override=2, messages_override=10
    )
    with closing(HubStore(db_path)) as store:
        conn = store.db
        victim = conn.execute(
            "SELECT id, project_id, session_id, native_key, role, text, timestamp, collected_at, source, position, evidence "
            "FROM messages ORDER BY seq ASC LIMIT 1"
        ).fetchone()
        conn.execute("DELETE FROM messages WHERE id=?", (victim[0],))
        conn.execute(
            "INSERT INTO messages(id,project_id,session_id,native_key,role,text,timestamp,collected_at,source,position,evidence,revision) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            ("dup-injected", victim[1], victim[2], "injected-dup-key", victim[4], victim[5], victim[6], victim[7], victim[8], victim[9], victim[10]),
        )
    report = mod.verify_corpus_integrity(db_path, manifest, project_ids)
    assert report["passed"] is False
    assert report["actual_total"] == report["expected_total"]
    assert report["missing_count"] >= 1
    assert report["unexpected_or_duplicate_count"] >= 1


def test_verifier_catches_cross_project_swap(tmp_path):
    mod = _load_corpus()
    db_path, manifest, project_ids = _ingest_manifest(
        tmp_path, mod, scale="XS", profile="codex_only", sources_override=2, files_override=2, messages_override=10
    )
    alpha_pid, beta_pid = project_ids["alpha"], project_ids["beta"]
    with closing(HubStore(db_path)) as store:
        conn = store.db
        a_id = conn.execute(
            "SELECT id FROM messages WHERE project_id=? ORDER BY seq ASC LIMIT 1", (alpha_pid,)
        ).fetchone()[0]
        b_id = conn.execute(
            "SELECT id FROM messages WHERE project_id=? ORDER BY seq ASC LIMIT 1", (beta_pid,)
        ).fetchone()[0]
        conn.execute("UPDATE messages SET project_id=? WHERE id=?", (beta_pid, a_id))
        conn.execute("UPDATE messages SET project_id=? WHERE id=?", (alpha_pid, b_id))
    report = mod.verify_corpus_integrity(db_path, manifest, project_ids)
    assert report["passed"] is False
    assert report["actual_total"] == report["expected_total"]
    assert report["project_mismatch_count"] == 2


def test_verifier_catches_within_source_order_violation(tmp_path):
    mod = _load_corpus()
    db_path, manifest, project_ids = _ingest_manifest(
        tmp_path, mod, scale="XS", profile="codex_only", sources_override=1, files_override=1, messages_override=10
    )
    with closing(HubStore(db_path)) as store:
        conn = store.db
        rows = conn.execute(
            "SELECT id, seq FROM messages ORDER BY seq ASC LIMIT 2"
        ).fetchall()
        id1, seq1 = rows[0]
        id2, seq2 = rows[1]
        conn.execute("UPDATE messages SET seq=-999 WHERE id=?", (id1,))
        conn.execute("UPDATE messages SET seq=? WHERE id=?", (seq1, id2))
        conn.execute("UPDATE messages SET seq=? WHERE id=?", (seq2, id1))
    report = mod.verify_corpus_integrity(db_path, manifest, project_ids)
    assert report["passed"] is False
    assert report["order_violation_count"] >= 1
