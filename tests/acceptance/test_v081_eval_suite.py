"""Acceptance test running the 50-case offline recall and handoff takeover suite."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_eval_module():
    path = REPO_ROOT / "scripts" / "v081_eval_50_cases.py"
    spec = importlib.util.spec_from_file_location("v081_eval_50_cases", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_50_case_recall_and_takeover_floors():
    mod = _load_eval_module()
    report = mod.run_all()
    assert report["offline_only"] is True
    assert report["live_llm_called"] is False
    assert report["total_cases"] == 50

    rec = report["recall"]
    assert rec["total_cases"] == 25
    assert rec["cross_project_leakage_rate"] == 0.0
    assert rec["noise_contamination_rate"] == 0.0
    assert rec["recall_at_5"] >= 0.96

    tak = report["takeover"]
    assert tak["total_cases"] == 25
    assert tak["g4_pass_rate"] == 1.0
    assert tak["paired_g4_vs_g3"]["loss"] == 0
    assert tak["constraint_preservation_rate"] == 1.0
    assert tak["fact_hypothesis_separation_rate"] == 1.0
    assert tak["stale_drift_detection_rate"] == 1.0
    assert tak["omission_transparency_rate"] == 1.0
    assert tak["cross_project_block_rate"] == 1.0
