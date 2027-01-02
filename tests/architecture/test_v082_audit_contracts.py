"""Contract tests for the frozen v0.8.2 P0 production LOC baseline manifest and audit harness."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "tests" / "fixtures" / "v082_p0_baseline_manifest.json"
SCRIPT_PATH = REPO_ROOT / "scripts" / "v082_p0_audit.py"
_PERSONAL_PATH_RE = re.compile(r"(?:C:\\Users\\|/Users/)")


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("v082_p0_audit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_frozen_baseline_manifest_totals_and_hygiene():
    raw_manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    raw_script = SCRIPT_PATH.read_text(encoding="utf-8")
    assert not _PERSONAL_PATH_RE.search(raw_manifest), "Manifest must not contain personal paths"
    assert not _PERSONAL_PATH_RE.search(raw_script), "Audit script must not contain personal paths"

    manifest = json.loads(raw_manifest)
    assert manifest["schema"] == "v0.8.2-production-loc-manifest/v1"
    assert manifest["baseline_reference"]["backend_loc"] == 26_176
    assert manifest["baseline_reference"]["frontend_loc"] == 6_450
    assert manifest["baseline_reference"]["total_loc"] == 32_626
    assert manifest["baseline_reference"]["target_max_loc"] == 16_313

    assert manifest["totals"]["backend_files"] == 151
    assert manifest["totals"]["backend_loc"] == 26_176
    assert manifest["totals"]["frontend_files"] == 42
    assert manifest["totals"]["frontend_loc"] == 6_450
    assert manifest["totals"]["total_loc"] == 32_626
    assert manifest["backend_by_module"] == {
        "storage": 5563,
        "integrations": 5505,
        "modules": 4491,
        "ingestion": 3388,
        "api": 2192,
        "sync": 1528,
        "desktop": 1292,
        "retrieval": 925,
        "sync_server": 643,
        "root": 649,
    }


def test_audit_collect_loc_and_duplication_contracts():
    mod = _load_audit_module()
    loc = mod.collect_production_loc(REPO_ROOT)
    for item in loc["backend"]:
        assert item["module"] in mod.KNOWN_BACKEND_BUCKETS, f"Unknown bucket: {item}"

    py_files = [item["path"] for item in loc["backend"]]
    fe_files = [item["path"] for item in loc["frontend"]]
    dup = mod.measure_duplication(REPO_ROOT, py_files, fe_files, window_lines=6)
    assert dup["parameters"]["window_lines"] == 6
    assert dup["parameters"]["overlap_double_counting"] is False
    for key in ("python", "frontend", "combined"):
        pct = dup[key]["duplication_pct"]
        assert 0.0 <= pct <= 100.0, f"Out-of-range duplication for {key}: {pct}"


def test_p3_zero_legacy_capture_paths_and_broken_discovery_cycle():
    collector_text = (REPO_ROOT / "src" / "memory_hub" / "ingestion" / "collector.py").read_text(
        encoding="utf-8"
    )
    for forbidden in (
        "use_adapter_registry",
        "targeted_scheduling",
        "def _snapshot(",
        "def _sync_via_adapter(",
        'source.tool == "codex"',
        'source.tool == "claude"',
        'source.tool == "cursor"',
        'source.tool == "antigravity"',
        "source.tool == 'codex'",
        "source.tool == 'claude'",
        "source.tool == 'cursor'",
        "source.tool == 'antigravity'",
    ):
        assert forbidden not in collector_text, f"Legacy capture path/branch remains in collector.py: {forbidden}"

    mod = _load_audit_module()
    loc = mod.collect_production_loc(REPO_ROOT)
    py_files = [item["path"] for item in loc["backend"]]
    fe_files = [item["path"] for item in loc["frontend"]]
    graph = mod.analyze_static_graph(REPO_ROOT, py_files, fe_files)
    cycles = graph["python"]["file_cycles"]
    assert len(cycles) <= 1, f"Expected at most 1 remaining file cycle after P3, got: {cycles}"
    for cycle in cycles:
        assert not any("ingestion/discovery.py" in path or "/modules/" in path for path in cycle), (
            f"Discovery/modules import cycle returned: {cycle}"
        )
