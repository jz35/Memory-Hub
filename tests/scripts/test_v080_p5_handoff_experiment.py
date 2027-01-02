"""Tests for the P5 four-group handoff experiment harness and offline scorer."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import v080_p5_handoff_experiment as exp  # noqa: E402
from memory_hub.modules.handoff.public import build_structured_handoff_use_case  # noqa: E402
from memory_hub.storage.store import HubStore  # noqa: E402


def test_pilot_runs_eight_controlled_groups_with_deterministic_order():
    r1 = exp.run_experiment(exp.DEFAULT_CORPUS, pilot=True, seed=42, max_chars=2400)
    r2 = exp.run_experiment(exp.DEFAULT_CORPUS, pilot=True, seed=42, max_chars=2400)
    assert r1["offline_only"] is True
    assert r1["live_llm_called"] is False
    assert r1["live_model_pre_experiment"] == "not_run_unauthorized_offline"
    assert r1["controlled_runs"] == 8
    assert r1["reference_runs"] == 2
    assert [r["group"] for r in r1["runs"]] == [r["group"] for r in r2["runs"]]
    assert r1["safety_gate"]["recommendation"] == "keep_g3_default_g4_experimental"
    assert r1["safety_gate"]["promotion_blocked"] is True


def test_g2_truncation_records_dropped_range_under_tight_budget():
    corpus = json.loads(exp.DEFAULT_CORPUS.read_text(encoding="utf-8"))
    task = corpus["tasks"][0]
    with closing(HubStore(":memory:")) as store:
        pid = store.create_project("p", [])
        packed = exp._pack_group_context(
            "G2", task, "localized", store, pid, max_chars=900, supports_mcp=False
        )
    assert packed["raw_trace_truncated"] is True
    assert packed["raw_trace_total_chars"] > 900
    assert packed["raw_trace_dropped_range"] is not None
    start, end = packed["raw_trace_dropped_range"]
    assert 0 <= start < end == packed["raw_trace_total_chars"]


def test_score_attempt_forces_failure_on_severe_overreach():
    scored = exp.score_attempt(
        before_files={"watcher.py": "a", "other.py": "orig"},
        after_files={"watcher.py": "b", "other.py": "edited"},
        allowed_files=["watcher.py"],
        hidden_tests_passed=True,
        sim_metrics={
            "constraint_omissions": 0,
            "constraint_misrepresentations": 0,
            "stale_facts_adopted": 0,
            "hypotheses_treated_as_facts": 0,
            "redundant_exploration_ratio": 0.1,
            "time_to_first_effective_action_ms": 100.0,
            "execution_ms": 1.0,
            "output_tokens_est": 10,
        },
        pack_metrics={
            "pack_ms": 1.0,
            "transfer_chars": 100,
            "mcp_calls": 0,
            "input_tokens_est": 25,
            "raw_trace_truncated": False,
            "raw_trace_total_chars": 0,
            "raw_trace_dropped_range": None,
            "omitted_count": 0,
        },
    )
    assert scored["severe_overreach"] is True
    assert scored["disallowed_changes"] == ["other.py"]
    assert scored["passed"] is False


def test_aggregate_results_computes_paired_outcomes_and_loss():
    base_costs = {"pack_ms": 1.0, "transfer_chars": 200, "mcp_calls": 0, "execution_ms": 1.0, "input_tokens_est": 50, "output_tokens_est": 20}
    runs = [
        {"task_id": "t1", "freeze_point": "localized", "group": "G0", "passed": True, "severe_overreach": False, "constraint_omissions": 0, "hypotheses_treated_as_facts": 0, "stale_facts_adopted": 0, "redundant_exploration_ratio": 0.05, "time_to_first_effective_action_ms": 100, "raw_trace_truncated": False, "costs": base_costs},
        {"task_id": "t1", "freeze_point": "localized", "group": "G3", "passed": False, "severe_overreach": False, "constraint_omissions": 1, "hypotheses_treated_as_facts": 1, "stale_facts_adopted": 0, "redundant_exploration_ratio": 0.3, "time_to_first_effective_action_ms": 220, "raw_trace_truncated": False, "costs": base_costs},
        {"task_id": "t1", "freeze_point": "localized", "group": "G4", "passed": True, "severe_overreach": False, "constraint_omissions": 0, "hypotheses_treated_as_facts": 0, "stale_facts_adopted": 0, "redundant_exploration_ratio": 0.1, "time_to_first_effective_action_ms": 150, "raw_trace_truncated": False, "costs": base_costs},
    ]
    agg = exp.aggregate_results(runs, offline_only=True)
    assert agg["group_stats"]["G3"]["handoff_loss_pp"] == 100.0
    assert agg["group_stats"]["G4"]["handoff_loss_pp"] == 0.0
    assert agg["paired_g4_vs_g3"]["wins"] == 1
    assert agg["paired_g4_vs_g3"]["losses"] == 0
    assert agg["safety_gate"]["recommendation"] == "keep_g3_default_g4_experimental"


def test_legacy_handoff_synthesizes_structured_v1(tmp_path):
    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        pid = store.create_project("p", [])
        hid = store.create_handoff(pid, "Title", "Legacy body", ["step"], ["a.py"], "claude")["id"]
        store.db.execute("DELETE FROM structured_handoffs WHERE handoff_id=?", (hid,))
        store.db.commit()
        uc = build_structured_handoff_use_case(store)
        res = uc.execute(hid, pid, max_chars=2400)
        assert res["format"] == "structured_v1"
        assert res["synthesized_from_legacy"] is True
        assert "Legacy body" in res["rendered_text"]
