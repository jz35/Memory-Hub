"""Tests for the v0.8.0 P0 deterministic corpus, baseline runner, and takeover fixtures."""

import importlib.util
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_edge_case_suite_zero_loss_and_deterministic(tmp_path):
    corpus = _load("v080_p0_corpus")
    run_a = corpus.run_edge_case_suite(tmp_path / "run_a", seed=20261216)
    run_b = corpus.run_edge_case_suite(tmp_path / "run_b", seed=20261216)
    assert run_a["passed"] is True, run_a["scenarios"]
    assert set(run_a["scenarios"]) == {
        "append",
        "partial_line",
        "truncation",
        "rotation",
        "compressed_archive",
        "duplicate_events",
        "multi_project",
    }
    for key in (
        "loss",
        "duplicates",
        "out_of_order",
        "cross_project_leaks",
    ):
        assert run_a[key] == 0, (key, run_a)
    assert run_a["replay_idempotent"] is True
    assert run_a["token"] == run_b["token"]
    assert run_a["total_expected_messages"] == run_b["total_expected_messages"]
    assert run_a["total_actual_messages"] == run_b["total_actual_messages"]


def test_ingestion_baseline_mini_and_environment_audit(tmp_path):
    baseline = _load("v080_p0_baseline")
    env = baseline.collect_environment(tmp_path)
    for field in (
        "run_id",
        "baseline_tag",
        "execution_mode",
        "git_sha",
        "requirements_lock_sha256",
        "os",
        "filesystem",
        "python_version",
        "sqlite_version",
    ):
        assert env[field], field
    assert env["execution_mode"] == "synthetic"
    assert env["external_model_called"] is False

    audit = baseline.audit_existing_scripts()
    assert len(audit) >= 7
    assert {item["tier"] for item in audit} == {"synthetic", "real_cli", "real_model_takeover"}
    assert all(item["exists"] for item in audit)

    result = baseline.run_ingestion_baseline(tmp_path / "ing", scale="mini", seed=20261216, append_samples=5)
    assert result["exact_count_match"] is True
    assert result["warm_rescan"]["idempotent"] is True
    append = result["single_file_append"]
    assert append["samples"] == 5
    assert append["all_searchable"] is True
    assert append["watcher_wait_included"] is False
    assert append["avg_iter_logs_calls_per_append"] > 0
    assert append["avg_files_enumerated_per_append"] > 0

    targeted = baseline.run_ingestion_baseline(
        tmp_path / "ing_targeted", scale="mini", seed=20261216, append_samples=5, targeted=True
    )
    assert targeted["scheduling_mode"] == "targeted"
    assert targeted["exact_count_match"] is True
    assert targeted["single_file_append"]["all_searchable"] is True
    assert targeted["single_file_append"]["avg_iter_logs_calls_per_append"] == 0.0
    assert targeted["single_file_append"]["avg_files_enumerated_per_append"] == 0.0


def test_takeover_baseline_freezes_fail_acceptance_offline(tmp_path):
    baseline = _load("v080_p0_baseline")
    result = baseline.run_takeover_baseline(tmp_path / "takeover")
    assert result["synthetic"] is True
    assert result["live_model_executed"] is False
    assert result["all_freeze_points_verified_unsolved"] is True
    assert len(result["cases"]) == 4  # 2 tasks x 2 freeze points
    for case in result["cases"]:
        assert case["freeze_verified_unsolved"] is True
        assert set(case["bundles"]) == {"G1", "G2", "G3"}
        assert case["bundles"]["G3"]["constraints"]["matched"] >= case["bundles"]["G1"]["constraints"]["matched"]
