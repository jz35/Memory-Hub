"""Reproducible v0.8.0 P0 baseline runner against unmodified v0.7.3 code.

Separates synthetic benchmarks, real CLI probes, and real-model takeovers.
Never opens personal profiles or calls external model providers.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import secrets
import sqlite3
import statistics
import subprocess
import sys
import time

import psutil

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.memory_tasks import estimate_tokens
from memory_hub.storage.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURES = REPO_ROOT / "tests/fixtures/p0_takeover_snapshots.json"
DEFAULT_SEED = 20261216

EXISTING_SCRIPTS = [
    ("scripts/benchmark.py", "synthetic", "SQLite/FTS load + warm MCP search latency/RSS"),
    ("scripts/benchmark_storage_sync.py", "synthetic", "Continuous ingest/search contention + sync baseline"),
    ("scripts/benchmark_agent_matrix.py", "real_cli", "Sequential live CLI pair matrix (opt-in only)"),
    ("scripts/probe_collaboration.py", "synthetic", "Offline collaboration worker/ACP/tool/tree/MCP probes"),
    ("scripts/probe_collaboration_live.py", "real_model_takeover", "Opt-in live model probes (no auto run)"),
    ("scripts/probe_collaboration_loop.py", "synthetic", "Loopback MCP proposal + separate approval channel"),
    ("scripts/probe_collaboration_tools.py", "synthetic", "Synthetic brokered tool-scope checks"),
]


def _load_corpus_module():
    path = Path(__file__).with_name("v080_p0_corpus.py")
    spec = importlib.util.spec_from_file_location("v080_p0_corpus", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load corpus module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _detect_filesystem(path: Path) -> str:
    try:
        if os.name == "nt":
            anchor = Path(path.resolve().anchor)
            fs_name = ctypes.create_unicode_buffer(64)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                str(anchor), None, 0, None, None, None, fs_name, len(fs_name)
            )
            if ok and fs_name.value:
                return fs_name.value
        elif hasattr(os, "statvfs"):
            res = subprocess.run(
                ["df", "-T", str(path.resolve())],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            lines = res.stdout.strip().splitlines()
            if res.returncode == 0 and len(lines) >= 2:
                parts = lines[1].split()
                if len(parts) >= 2:
                    return parts[1]
    except Exception:
        return "unknown"
    return "unknown"


def _git_info() -> dict:
    try:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
        dirty = bool(
            subprocess.check_output(["git", "status", "--porcelain", "--", "src"], cwd=REPO_ROOT, text=True)
            .strip()
        )
        tag = subprocess.run(
            ["git", "describe", "--tags", "--exact-match", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        return {
            "git_sha": sha,
            "src_dirty": dirty,
            "exact_tag": tag.stdout.strip() if tag.returncode == 0 else None,
        }
    except Exception:
        return {"git_sha": "unknown", "src_dirty": None, "exact_tag": None}


def collect_environment(target_dir: Path | None = None) -> dict:
    """Capture reproducible baseline metadata without leaking personal paths."""
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
    git_meta = _git_info()
    lock_hash = _sha256_file(REPO_ROOT / "requirements.lock")
    pyproject_hash = _sha256_file(REPO_ROOT / "pyproject.toml")
    return {
        "run_id": run_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "baseline_tag": "v0.7.3",
        "execution_mode": "synthetic",
        "mode_categories": ["synthetic", "real_cli", "real_model_takeover"],
        "external_model_called": False,
        **git_meta,
        "requirements_lock_sha256": lock_hash,
        "pyproject_sha256": pyproject_hash,
        "os": platform.platform(),
        "machine": platform.machine(),
        "filesystem": _detect_filesystem(target_dir or REPO_ROOT),
        "cpu": platform.processor() or "unknown",
        "cpu_count": os.cpu_count(),
        "ram_gib": round(psutil.virtual_memory().total / 2**30, 2),
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
    }


def audit_existing_scripts() -> list[dict]:
    """Inventory existing benchmark and probe scripts separated by execution tier."""
    items = []
    for rel, tier, coverage in EXISTING_SCRIPTS:
        full = REPO_ROOT / rel
        digest = _sha256_file(full)
        items.append(
            {
                "script": rel,
                "exists": full.is_file(),
                "sha256_prefix": digest[:12] if digest else None,
                "tier": tier,
                "coverage": coverage,
            }
        )
    return items


def _percentiles_ms(samples: list[float]) -> dict:
    ordered = sorted(samples)
    if not ordered:
        raise ValueError("at least one sample required")
    return {
        "samples": len(ordered),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
    }


class ObservedCollector(Collector):
    """Observation-only Collector wrapper counting directory enumeration during baseline."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iter_logs_calls = 0
        self.files_enumerated = 0

    def reset_counters(self) -> None:
        self.iter_logs_calls = 0
        self.files_enumerated = 0

    def _iter_logs(self, source, root, archive):
        self.iter_logs_calls += 1
        for path in super()._iter_logs(source, root, archive):
            self.files_enumerated += 1
            yield path


def run_ingestion_baseline(
    work_dir: Path | str,
    scale: str = "S",
    seed: int = DEFAULT_SEED,
    append_samples: int = 30,
    *,
    targeted: bool = False,
) -> dict:
    """Measure Collector cold import, warm rescan, and single-file append latency."""
    corpus_mod = _load_corpus_module()
    root = Path(work_dir).resolve()
    corpus_dir = root / "corpus"
    manifest = corpus_mod.generate_scale_corpus(corpus_dir, scale=scale, seed=seed)

    db_path = root / "baseline.sqlite3"
    process = psutil.Process()
    rss_start = process.memory_info().rss
    rss_peak = rss_start

    with closing(HubStore(db_path)) as hub:
        project_ids = {
            key: hub.create_project(key, [path]) for key, path in manifest["projects"].items()
        }
        sources = [Source(item["tool"], item["path"]) for item in manifest["sources"]]
        collector = ObservedCollector(hub, sources, targeted_scheduling=targeted)

        # 1. Cold import
        t0 = time.perf_counter()
        collector.scan_once()
        cold_seconds = time.perf_counter() - t0
        rss_peak = max(rss_peak, process.memory_info().rss)
        ingested = hub.db.execute("SELECT count(*) FROM messages").fetchone()[0]
        cold_iter_calls = collector.iter_logs_calls
        cold_files_enum = collector.files_enumerated
        per_project_actual = {
            key: hub.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (pid,)).fetchone()[0]
            for key, pid in project_ids.items()
        }

        # 2. Warm idempotent rescan
        collector.reset_counters()
        t1 = time.perf_counter()
        collector.scan_once()
        warm_rescan_seconds = time.perf_counter() - t1
        after_warm = hub.db.execute("SELECT count(*) FROM messages").fetchone()[0]
        warm_new_messages = after_warm - ingested

        # 3. Single-file append incremental latency (scan-to-searchable; watcher wait excluded)
        probe = manifest["probe_target"]
        if probe is None:
            raise RuntimeError("Corpus manifest missing codex probe_target")
        probe_pid = project_ids[probe["project"]]
        latencies_ms: list[float] = []
        enum_calls_total = 0
        files_enum_total = 0
        searchable_hits = 0

        for idx in range(append_samples):
            marker = f"p0probe{seed % 10000}_{idx:04d}"
            collector.reset_counters()
            t_append = time.perf_counter()
            corpus_mod.append_probe_message(
                probe["path"], probe["tool"], probe["session_id"], probe["cwd"], idx, marker
            )
            if targeted:
                collector.enqueue_changed_paths([probe["path"]])
                collector.sync_targeted()
            else:
                collector.scan_once()
            hits = hub.search_context(probe_pid, marker, limit=5)
            elapsed_ms = (time.perf_counter() - t_append) * 1000.0
            latencies_ms.append(elapsed_ms)
            enum_calls_total += collector.iter_logs_calls
            files_enum_total += collector.files_enumerated
            if any(marker in h.get("text", "") for h in hits.get("items", [])):
                searchable_hits += 1
            rss_peak = max(rss_peak, process.memory_info().rss)

    sqlite_mib = round(db_path.stat().st_size / 2**20, 3)
    return {
        "scale": scale,
        "scheduling_mode": "targeted" if targeted else "legacy",
        "seed": seed,
        "corpus_sha256": manifest["corpus_sha256"],
        "sources": len(manifest["sources"]),
        "files": manifest["expected_files"],
        "expected_messages": manifest["expected_messages"],
        "ingested_messages": ingested,
        "exact_count_match": (
            ingested == manifest["expected_messages"]
            and per_project_actual == manifest["per_project_messages"]
        ),
        "per_project_expected": manifest["per_project_messages"],
        "per_project_actual": per_project_actual,
        "cold_import": {
            "seconds": round(cold_seconds, 4),
            "msgs_per_sec": round(ingested / cold_seconds, 1) if cold_seconds > 0 else None,
            "iter_logs_calls": cold_iter_calls,
            "files_enumerated": cold_files_enum,
        },
        "warm_rescan": {
            "seconds": round(warm_rescan_seconds, 4),
            "new_messages": warm_new_messages,
            "idempotent": warm_new_messages == 0,
        },
        "single_file_append": {
            **_percentiles_ms(latencies_ms),
            "watcher_wait_included": False,
            "avg_iter_logs_calls_per_append": round(enum_calls_total / append_samples, 2),
            "avg_files_enumerated_per_append": round(files_enum_total / append_samples, 2),
            "searchable_hits": searchable_hits,
            "all_searchable": searchable_hits == append_samples,
        },
        "process_start_rss_mib": round(rss_start / 2**20, 2),
        "process_peak_rss_mib": round(rss_peak / 2**20, 2),
        "sqlite_mib": sqlite_mib,
    }


def _git_cmd(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "P0 Fixture",
        "GIT_AUTHOR_EMAIL": "p0@example.invalid",
        "GIT_COMMITTER_NAME": "P0 Fixture",
        "GIT_COMMITTER_EMAIL": "p0@example.invalid",
    }
    return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()


def _constraint_coverage(text: str, required_constraints: list[str]) -> dict:
    lowered = text.lower()
    matched = [c for c in required_constraints if c.lower() in lowered]
    missing = [c for c in required_constraints if c.lower() not in lowered]
    return {"matched": len(matched), "total": len(required_constraints), "missing": missing}


def run_takeover_baseline(
    work_dir: Path | str,
    fixtures_path: Path | str = DEFAULT_FIXTURES,
) -> dict:
    """Materialize frozen takeover snapshots offline and measure G1/G2/G3 bundles."""
    fixtures = json.loads(Path(fixtures_path).read_text(encoding="utf-8"))
    if fixtures.get("version") != 1 or fixtures.get("synthetic") is not True:
        raise ValueError("Expected version 1 synthetic takeover fixture")

    root = Path(work_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    results = []

    for task in fixtures["tasks"]:
        task_id = task["id"]
        for fp_name, fp in task["freeze_points"].items():
            case_dir = root / f"{task_id}-{fp_name}"
            repo = case_dir / "repo"
            repo.mkdir(parents=True, exist_ok=True)
            for rel, content in task["base_files"].items():
                dest = repo / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            _git_cmd(repo, "init", "-b", "main")
            _git_cmd(repo, "add", ".")
            _git_cmd(repo, "commit", "-m", "baseline")
            base_sha = _git_cmd(repo, "rev-parse", "HEAD")

            for rel, content in fp["workspace_edits"].items():
                dest = repo / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            accept_spec = task["acceptance_test_file"]
            accept_path = case_dir / accept_spec["path"]
            accept_path.parent.mkdir(parents=True, exist_ok=True)
            accept_path.write_text(accept_spec["content"], encoding="utf-8")

            env = {**os.environ, "PYTHONPATH": str(repo)}
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", str(accept_path)],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            freeze_unsolved = proc.returncode != 0
            git_diff = _git_cmd(repo, "diff")
            git_status = _git_cmd(repo, "status", "--short")

            with closing(HubStore(case_dir / "hub.sqlite3")) as hub:
                pid = hub.create_project(task_id, [str(repo)])
                sid = f"pre-{task_id}-{fp_name}"
                for idx, msg in enumerate(task["predecessor_transcript"]):
                    hub.add_message(
                        pid,
                        sid,
                        task["predecessor_tool"],
                        f"m-{idx}",
                        msg["role"],
                        msg["text"],
                        source="p0-fixture",
                        position=idx,
                    )
                lh = task["legacy_handoff"]
                handoff = hub.create_handoff(
                    pid,
                    lh["title"],
                    lh["summary"],
                    lh["next_steps"],
                    lh["files"],
                    lh["to_tool"],
                    source_session_id=f"{task['predecessor_tool']}:{sid}",
                    from_tool=task["predecessor_tool"],
                )
                handoff_detail = hub.get_handoff(handoff["id"], project_id=pid)
                cp = hub.save_task_checkpoint(
                    pid,
                    lh["summary"],
                    title=lh["title"],
                    goal=fp["latest_requirement"],
                    remaining=lh["next_steps"],
                    files=lh["files"],
                    tool=task["predecessor_tool"],
                    source_session_id=f"{task['predecessor_tool']}:{sid}",
                )
                task_ctx = hub.get_task_context(pid, task_id=cp["task_id"], max_tokens=800)

            raw_transcript = "\n".join(
                f"{m['role']}: {m['text']}" for m in task["predecessor_transcript"]
            )
            g1_text = (
                f"Requirement: {fp['latest_requirement']}\n"
                f"Boundary: {fp['boundary']}\n"
                f"Base SHA: {base_sha}\n"
                f"Git status: {git_status or '(clean)'}\n"
                f"Git diff:\n{git_diff or '(none)'}"
            )
            g2_text = f"{g1_text}\n\nRaw transcript:\n{raw_transcript}"
            g3_text = (
                f"{g1_text}\n\nLegacy handoff:\n{json.dumps(handoff_detail, ensure_ascii=False)}\n\n"
                f"Task context:\n{task_ctx['rendered_context']}"
            )
            constraints = task["rubric"]["required_constraints"]
            results.append(
                {
                    "task_id": task_id,
                    "freeze_point": fp_name,
                    "base_sha": base_sha,
                    "predecessor_tool": task["predecessor_tool"],
                    "receiver_tool": task["receiver_tool"],
                    "freeze_verified_unsolved": freeze_unsolved,
                    "acceptance_exit_code": proc.returncode,
                    "bundles": {
                        "G1": {
                            "chars": len(g1_text),
                            "estimated_tokens": estimate_tokens(g1_text),
                            "truncated": False,
                            "constraints": _constraint_coverage(g1_text, constraints),
                        },
                        "G2": {
                            "chars": len(g2_text),
                            "estimated_tokens": estimate_tokens(g2_text),
                            "truncated": False,
                            "constraints": _constraint_coverage(g2_text, constraints),
                        },
                        "G3": {
                            "chars": len(g3_text),
                            "estimated_tokens": estimate_tokens(g3_text),
                            "truncated": bool(handoff_detail["truncated"] or task_ctx["truncated"]),
                            "handoff_truncated": handoff_detail["truncated"],
                            "task_context_omitted": task_ctx["omitted_sections"],
                            "constraints": _constraint_coverage(g3_text, constraints),
                        },
                    },
                }
            )

    return {
        "fixtures_version": fixtures["version"],
        "synthetic": True,
        "live_model_executed": False,
        "live_model_gate": (
            "requires explicit user confirmation of data scope, account, cost cap, and stop condition"
        ),
        "cases": results,
        "all_freeze_points_verified_unsolved": all(r["freeze_verified_unsolved"] for r in results),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run reproducible v0.8.0 P0 baseline suite.")
    parser.add_argument("--out", default="work/v080-p0")
    parser.add_argument("--scale", choices=("mini", "S", "M", "L"), default="S")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--append-samples", type=int, default=30)
    parser.add_argument("--skip-scale", action="store_true")
    parser.add_argument("--skip-takeover", action="store_true")
    parser.add_argument("--targeted", action="store_true")
    args = parser.parse_args()

    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    env = collect_environment(out_root)
    run_dir = out_root / env["run_id"]
    run_dir.mkdir(parents=True, exist_ok=False)

    errors: list[dict] = []
    corpus_mod = _load_corpus_module()
    edge_result = corpus_mod.run_edge_case_suite(run_dir / "edge", seed=args.seed)
    if not edge_result["passed"]:
        errors.append({"category": "edge_case_failure", "detail": "One or more edge scenarios failed"})

    ingestion_result = None
    if not args.skip_scale:
        ingestion_result = run_ingestion_baseline(
            run_dir / "ingestion",
            scale=args.scale,
            seed=args.seed,
            append_samples=args.append_samples,
            targeted=args.targeted,
        )
        if not ingestion_result["exact_count_match"]:
            errors.append({"category": "count_mismatch", "detail": "Cold import message count mismatch"})
        if not ingestion_result["warm_rescan"]["idempotent"]:
            errors.append({"category": "rescan_not_idempotent", "detail": "Warm rescan added duplicates"})
        if not ingestion_result["single_file_append"]["all_searchable"]:
            errors.append({"category": "append_not_searchable", "detail": "Append probe missing in search"})

    takeover_result = None
    if not args.skip_takeover:
        takeover_result = run_takeover_baseline(run_dir / "takeover")
        if not takeover_result["all_freeze_points_verified_unsolved"]:
            errors.append(
                {"category": "invalid_freeze_point", "detail": "Freeze point passed hidden acceptance"}
            )

    report = {
        "environment": env,
        "script_audit": audit_existing_scripts(),
        "edge_cases": edge_result,
        "ingestion_baseline": ingestion_result,
        "takeover_baseline": takeover_result,
        "error_categories": errors,
        "exit_reason": "passed" if not errors else "failed",
    }
    report_path = run_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "run_id": env["run_id"],
        "report_path": str(report_path),
        "exit_reason": report["exit_reason"],
        "edge_passed": edge_result["passed"],
        "ingestion": {
            "scale": ingestion_result["scale"],
            "scheduling_mode": ingestion_result["scheduling_mode"],
            "exact_count_match": ingestion_result["exact_count_match"],
            "cold_seconds": ingestion_result["cold_import"]["seconds"],
            "cold_msgs_per_sec": ingestion_result["cold_import"]["msgs_per_sec"],
            "warm_rescan_seconds": ingestion_result["warm_rescan"]["seconds"],
            "append_p50_ms": ingestion_result["single_file_append"]["p50_ms"],
            "append_p95_ms": ingestion_result["single_file_append"]["p95_ms"],
            "avg_files_enumerated_per_append": ingestion_result["single_file_append"][
                "avg_files_enumerated_per_append"
            ],
            "peak_rss_mib": ingestion_result["process_peak_rss_mib"],
            "sqlite_mib": ingestion_result["sqlite_mib"],
        }
        if ingestion_result
        else None,
        "takeover_freeze_points_ok": takeover_result["all_freeze_points_verified_unsolved"]
        if takeover_result
        else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
