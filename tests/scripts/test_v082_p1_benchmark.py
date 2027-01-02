"""Unit and negative tests for scripts/v082_p1_benchmark.py."""

from __future__ import annotations

import asyncio
from contextlib import closing
import importlib.util
from pathlib import Path
import time

from memory_hub.storage.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_SCRIPT = REPO_ROOT / "scripts" / "v082_p1_benchmark.py"
CORPUS_SCRIPT = REPO_ROOT / "scripts" / "v082_p1_corpus.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_calibrated_benchmark_xs_codex_only(tmp_path):
    bench = _load_mod("v082_p1_benchmark", BENCH_SCRIPT)
    report = bench.run_benchmark(
        tmp_path / "run_xs",
        scale="XS",
        profile="codex_only",
        idle_seconds=1.5,
        idle_interval=0.5,
        append_probes=2,
        append_timeout=10.0,
        burst_timeout=10.0,
    )
    assert report["pure_idle"]["startup_scan_done_before_sampling"] is True
    assert report["cold_import"]["exact_count_match"] is True
    assert report["warm_rescan"]["idempotent"] is True
    assert report["pure_search"]["filtered_and_paged"]["duplicate_ids_across_pages"] == 0
    assert report["pure_search"]["decomposition_high"]["explain_query_plan"]
    assert report["live_append"]["probes_found"] == 2
    assert report["multi_source_burst"]["all_sources_visible"] is True
    assert report["fault_recovery"]["half_line_held_cleanly"] is True
    assert report["fault_recovery"]["completed_line_ingested_once"] is True
    assert report["fault_recovery"]["searchable_after_completion"] is True
    assert report["integrity"]["passed"] is True, report["integrity"]


def test_calibrated_benchmark_mixed_agents_alpha_and_beta_burst(tmp_path):
    bench = _load_mod("v082_p1_benchmark", BENCH_SCRIPT)
    report = bench.run_benchmark(
        tmp_path / "run_mixed",
        scale="XS",
        profile="mixed_agents",
        sources_override=5,
        files_override=5,
        messages_override=50,
        idle_seconds=1.0,
        idle_interval=0.5,
        append_probes=2,
        append_timeout=10.0,
        burst_timeout=15.0,
    )
    burst = report["multi_source_burst"]
    assert burst["sources_total"] == 5
    assert burst["all_sources_visible"] is True, burst
    projects_covered = {item["project_key"] for item in burst["per_source"]}
    assert projects_covered == {"alpha", "beta"}
    assert report["integrity"]["passed"] is True, report["integrity"]


def test_burst_timeout_is_retained_never_dropped(tmp_path):
    bench = _load_mod("v082_p1_benchmark", BENCH_SCRIPT)
    corpus = _load_mod("v082_p1_corpus", CORPUS_SCRIPT)
    manifest = corpus.generate_corpus(
        tmp_path / "corpus",
        scale="XS",
        profile="codex_only",
        sources_override=2,
        files_override=2,
        messages_override=10,
    )
    db_path = tmp_path / "hub.sqlite3"
    with closing(HubStore(db_path)) as store:
        project_ids = {
            key: store.create_project(key, [path]) for key, path in manifest["projects"].items()
        }
    reader = bench.SearchReaderWorker(db_path)
    extra: list[dict] = []
    try:
        # No collector is running, so both Alpha and Beta burst targets must time out and stay recorded.
        res = asyncio.run(
            bench._run_burst_scenario(
                reader,
                manifest,
                project_ids,
                corpus.append_live_message,
                burst_timeout=0.4,
                tag="timeout_test",
                extra_expected=extra,
            )
        )
    finally:
        reader.close()
    assert res["all_sources_visible"] is False
    assert res["per_source_latency_ms"]["timeouts"] == 2
    assert len(res["per_source"]) == 2
    assert all(item["timed_out"] is True and item["visible"] is False for item in res["per_source"])


def test_search_reader_worker_does_not_block_event_loop(tmp_path):
    bench = _load_mod("v082_p1_benchmark", BENCH_SCRIPT)
    db_path = tmp_path / "hub.sqlite3"
    with closing(HubStore(db_path)) as store:
        store.create_project("Alpha", [])
    reader = bench.SearchReaderWorker(db_path)

    async def _probe():
        max_jitter = 0.0
        done = asyncio.Event()

        async def _ticker():
            nonlocal max_jitter
            while not done.is_set():
                t0 = time.perf_counter()
                await asyncio.sleep(0.02)
                max_jitter = max(max_jitter, (time.perf_counter() - t0) - 0.02)

        def _slow_read():
            time.sleep(0.25)
            return True

        ticker = asyncio.create_task(_ticker())
        try:
            assert await reader.submit_fn(_slow_read) is True
        finally:
            done.set()
            await ticker
        return max_jitter

    try:
        jitter = asyncio.run(_probe())
    finally:
        reader.close()
    assert jitter < 0.15, f"Event loop blocked by reader worker: jitter={jitter:.3f}s"


def test_calibrated_collector_skips_resolve_when_idle_and_tracks_queue_depth(tmp_path, monkeypatch):
    bench = _load_mod("v082_p1_benchmark", BENCH_SCRIPT)
    corpus = _load_mod("v082_p1_corpus", CORPUS_SCRIPT)
    manifest = corpus.generate_corpus(
        tmp_path / "corpus",
        scale="XS",
        profile="codex_only",
        sources_override=1,
        files_override=2,
        messages_override=4,
    )
    db_path = tmp_path / "hub.sqlite3"
    with closing(HubStore(db_path)) as store:
        project_ids = {
            key: store.create_project(key, [path]) for key, path in manifest["projects"].items()
        }
        sources = corpus.build_sources(manifest, project_ids, store=store)
        col = bench._CalibratedCollector(store, sources)
        col.reset_counters()
        assert col.path_timings == {}

        def _fail_norm(_path):
            raise AssertionError("_norm must not be called during idle scan_once when path_timings is empty")

        monkeypatch.setattr(col, "_norm", _fail_norm)
        while col.scan_once():
            pass

        monkeypatch.undo()
        target_path = manifest["probe_targets"][0]["path"]
        enqueued = col.enqueue_changed_paths([target_path])
        assert enqueued >= 1
        assert col.queue_depth_max >= 1
        col.reset_counters()
        assert col.path_timings == {}

