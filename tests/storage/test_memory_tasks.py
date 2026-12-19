"""Unit and migration tests for Schema v22 dual-layer task memory."""

import sqlite3

from memory_hub.storage import migrations
from memory_hub.storage.memory_tasks import estimate_tokens, truncate_to_tokens
from memory_hub.storage.store import HubStore


def _make_store(tmp_path):
    hub = HubStore(tmp_path / "memory.sqlite3")
    project = tmp_path / "project"
    project.mkdir()
    pid = hub.create_project("HookLab", [str(project)])
    return hub, pid, project


def test_migration_v21_to_v22_creates_backup_and_new_tables(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.sqlite3"
    with monkeypatch.context() as old:
        old.setattr(migrations, "SCHEMA_VERSION", 21)
        legacy = HubStore(db_path)
        assert legacy.db.execute("PRAGMA user_version").fetchone()[0] == 21
        legacy.close()

    upgraded = HubStore(db_path)
    try:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
        tables = {
            row[0]
            for row in upgraded.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"memory_tasks", "task_checkpoints", "hook_activity", "hook_session_state"} <= tables
        backups = list(tmp_path.glob("pre-v22-*.sqlite3"))
        assert len(backups) == 1
        with sqlite3.connect(backups[0]) as backup:
            assert backup.execute("PRAGMA user_version").fetchone()[0] == 21
    finally:
        upgraded.close()

    reopened = HubStore(db_path)
    try:
        assert reopened.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
    finally:
        reopened.close()


def test_dual_layer_checkpoints_and_idempotency(tmp_path):
    hub, pid, project = _make_store(tmp_path)
    try:
        saved = hub.save_task_checkpoint(
            pid,
            "Changed verification code TTL to 5 minutes.",
            title="Auth TTL update",
            decisions=["Reject code at second 300"],
            remaining=["Test concurrent reuse"],
            files=["src/auth/code.py"],
            tool="codex",
            native_session_id="sess-1",
            idempotency_key="sem-1",
        )
        assert saved["kind"] == "semantic"
        assert saved["semantic_status"] == "complete"

        dup = hub.save_task_checkpoint(
            pid,
            "Changed verification code TTL to 5 minutes.",
            title="Auth TTL update",
            tool="codex",
            native_session_id="sess-1",
            idempotency_key="sem-1",
        )
        assert dup["deduplicated"] is True
        assert dup["checkpoint_id"] == saved["checkpoint_id"]

        # Automatic stop event marks task incomplete and preserves reply + git state.
        stop = hub.task_memory.handle_hook_event(
            {
                "tool": "codex",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "sess-1",
                "turn_id": "turn-1",
                "prompt": "Update auth verification code TTL",
                "assistant_message": "Tests for 299s/300s/301s passed; concurrency check pending.",
                "git_snapshot": {"branch": "main", "head": "abc1234", "dirty_files": ["src/auth/code.py"], "dirty_count": 1},
            }
        )
        assert stop["status"] == "checkpointed"
        assert stop["task_id"] == saved["task_id"]
        assert stop["semantic_status"] == "incomplete"

        # Replaying the exact same turn is deduplicated.
        stop_dup = hub.task_memory.handle_hook_event(
            {
                "tool": "codex",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "sess-1",
                "turn_id": "turn-1",
                "assistant_message": "Tests for 299s/300s/301s passed; concurrency check pending.",
            }
        )
        assert stop_dup["deduplicated"] is True

        listed = hub.list_memory_tasks(pid)
        assert len(listed["items"]) == 1
        assert listed["items"][0]["events_since_semantic"] == 1
        assert listed["items"][0]["files_modified_since_semantic"] == 1

        # A new semantic checkpoint resets the dirty counters.
        hub.save_task_checkpoint(
            pid,
            "Verified boundary tests and queued concurrency review.",
            task_id=saved["task_id"],
            tool="claude",
            native_session_id="sess-2",
        )
        listed_after = hub.list_memory_tasks(pid)
        assert listed_after["items"][0]["events_since_semantic"] == 0
        assert listed_after["items"][0]["files_modified_since_semantic"] == 0
        assert listed_after["items"][0]["semantic_status"] == "complete"
    finally:
        hub.close()


def test_multitask_routing_and_deduplication(tmp_path):
    hub, pid, project = _make_store(tmp_path)
    try:
        task_a = hub.save_task_checkpoint(
            pid,
            "Auth verification code expiry changed from 10m to 5m.",
            title="Auth verification TTL",
            decisions=["Expiry is 300 seconds"],
            files=["src/auth/verify.py"],
            tool="codex",
        )["task_id"]
        task_b = hub.save_task_checkpoint(
            pid,
            "Collector watcher stops rescanning after root change.",
            title="Collector watch loop fix",
            decisions=["Keep dedicated stop event per watcher"],
            files=["src/ingestion/collector.py"],
            tool="cursor",
        )["task_id"]

        r1 = hub.task_memory.handle_hook_event(
            {
                "tool": "claude",
                "event": "prompt_submit",
                "cwd": str(project),
                "native_session_id": "s-multi",
                "prompt": "Continue the auth verification TTL boundary test",
            }
        )
        assert r1["task_id"] == task_a
        assert "300 seconds" in r1["additional_context"]
        assert "collector.py" not in r1["additional_context"]

        # Consecutive continuation with no new state is deduplicated.
        r1_dup = hub.task_memory.handle_hook_event(
            {
                "tool": "claude",
                "event": "prompt_submit",
                "cwd": str(project),
                "native_session_id": "s-multi",
                "prompt": "continue next step",
            }
        )
        assert r1_dup["task_id"] == task_a
        assert r1_dup["deduplicated"] is True
        assert r1_dup["additional_context"] == ""

        # Explicit switch to Task B.
        r2 = hub.task_memory.handle_hook_event(
            {
                "tool": "claude",
                "event": "prompt_submit",
                "cwd": str(project),
                "native_session_id": "s-multi",
                "prompt": "Switch to collector watch loop fix",
            }
        )
        assert r2["task_id"] == task_b
        assert "collector.py" in r2["additional_context"]
        assert "src/auth/verify.py" not in r2["additional_context"]

        # Switch back to Task A.
        r3 = hub.task_memory.handle_hook_event(
            {
                "tool": "claude",
                "event": "prompt_submit",
                "cwd": str(project),
                "native_session_id": "s-multi",
                "prompt": f"Back to {task_a}",
            }
        )
        assert r3["task_id"] == task_a
        assert "src/auth/verify.py" in r3["additional_context"]
    finally:
        hub.close()


def test_token_budgets_sanitization_and_untracked_or_paused(tmp_path):
    hub, pid, project = _make_store(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    try:
        hub.save_task_checkpoint(
            pid,
            "Long summary " + ("detail line with decision info " * 80) + " api_key=supersecretvalue123",
            title="Budget test task",
            decisions=[f"Decision {i}: verify component {i} keeps backward compatibility." for i in range(15)],
            files=[f"src/module_{i}.py" for i in range(15)],
            tool="codex",
        )
        for budget in (300, 800, 1500):
            ctx = hub.get_task_context(pid, query="Budget test task", max_tokens=budget)
            assert ctx["estimated_tokens"] <= budget
            assert "Historical data only" in ctx["rendered_context"]
            assert "supersecretvalue123" not in ctx["rendered_context"]

        # Untracked directory produces empty result without writes.
        untracked = hub.task_memory.handle_hook_event(
            {"tool": "codex", "event": "session_start", "cwd": str(other), "native_session_id": "x"}
        )
        assert untracked["project_id"] is None
        assert untracked["status"] == "untracked_or_paused"
        assert untracked["additional_context"] == ""

        # Paused project produces empty result.
        hub.pause(pid, True)
        paused = hub.task_memory.handle_hook_event(
            {"tool": "codex", "event": "session_start", "cwd": str(project), "native_session_id": "x"}
        )
        assert paused["project_id"] is None
        assert paused["status"] == "untracked_or_paused"
    finally:
        hub.close()


def test_match_task_ignores_negated_clauses_and_prefers_exact_title(tmp_path):
    hub, pid, project = _make_store(tmp_path)
    try:
        hub.save_task_checkpoint(
            pid,
            "Inspected lab_verify.py decision marker and next step marker.",
            title="Inspect lab_verify.py in this repo (read-only, do not modify files).",
            tool="claude",
        )
        hub.task_memory.handle_hook_event(
            {
                "tool": "claude",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "s-boilerplate",
                "turn_id": "t-boilerplate",
                "prompt": (
                    "继续之前的 lab_verify.py 任务。请直接列出上一位 Agent 确认的决策标记（DECISION-...）"
                    "和下一步待办标记（NEXT-...），并说明涉及文件。如果没有看到历史上下文，请只回复 NONE。"
                ),
                "assistant_message": "Noted decision and next step markers for lab_verify.py.",
            }
        )
        task_b = hub.save_task_checkpoint(
            pid,
            "Fixed collector watcher shutdown across root updates.",
            title="Collector watch fix",
            decisions=["Keep dedicated stop event per watcher instance"],
            files=["collector_watch.py"],
            tool="codex",
        )["task_id"]

        for prompt in (
            (
                "切换到 Collector watch fix 任务。请直接列出该任务已确认的决策标记（DECISION-...）、"
                "下一步待办标记（NEXT-...）和涉及文件，不要混入 lab_verify.py 的标记。"
                "如果没有看到历史上下文，请只回复 NONE。"
            ),
            "Switch to Collector watch fix without mixing in lab_verify.py.",
        ):
            matched = hub.task_memory.match_task_for_prompt(pid, prompt)
            assert matched is not None
            assert matched["id"] == task_b
    finally:
        hub.close()


def test_low_budget_prioritizes_decisions_remaining_files_and_notes_omissions(tmp_path):
    hub, pid, _ = _make_store(tmp_path)
    try:
        hub.save_task_checkpoint(
            pid,
            "Long prose summary " + ("background context detail sentence " * 70),
            title="Priority budget task",
            goal="Very verbose goal " + ("goal narrative filler clause " * 40),
            decisions=["Reject code at exact second 300", "Keep TTL configurable"],
            remaining=["Add atomic compare-and-swap guard"],
            files=["src/auth/verify.py", "tests/test_auth.py"],
            evidence_refs=["msg-auth-1"],
            tool="codex",
        )
        ctx = hub.get_task_context(pid, query="Priority budget task", max_tokens=300)
        assert ctx["estimated_tokens"] <= 300
        assert ctx["truncated"] is True
        assert ctx["omitted_sections"]
        text = ctx["rendered_context"]
        assert "Reject code at exact second 300" in text
        assert "Add atomic compare-and-swap guard" in text
        assert "src/auth/verify.py" in text
        assert "msg-auth-1" in text
        assert "Omitted" in text
    finally:
        hub.close()


def test_project_overview_includes_top_task_highlights(tmp_path):
    hub, pid, _ = _make_store(tmp_path)
    try:
        hub.save_task_checkpoint(
            pid,
            "Planned TTL update and atomic CAS check.",
            title="Lab verify TTL plan",
            decisions=["DECISION-TOP-123: shorten TTL to 300s"],
            remaining=["NEXT-TOP-456: add atomic CAS"],
            files=["lab_verify.py"],
            tool="codex",
        )
        overview = hub.task_memory.project_overview(pid, max_tokens=500)
        assert overview["estimated_tokens"] <= 500
        text = overview["rendered_context"]
        assert "DECISION-TOP-123" in text
        assert "NEXT-TOP-456" in text
        assert "lab_verify.py" in text
    finally:
        hub.close()


def test_token_estimator_and_truncator_handle_cjk():
    sample = "中文测试文本" * 50 + " english words " * 50
    truncated, was_truncated = truncate_to_tokens(sample, 120)
    assert was_truncated is True
    assert estimate_tokens(truncated) <= 120


def test_mode_matrix_basic_auto_strict_and_cursor_never_blocks(tmp_path):
    hub, pid, project = _make_store(tmp_path)
    try:
        # Basic mode records activity without injecting or creating checkpoints.
        basic_res = hub.task_memory.handle_hook_event(
            {"tool": "codex", "event": "session_start", "cwd": str(project), "native_session_id": "b1"},
            default_mode="basic",
        )
        assert basic_res["status"] == "observed"
        assert basic_res["additional_context"] == ""

        # Auto mode never blocks even with dirty files.
        auto_stop = hub.task_memory.handle_hook_event(
            {
                "tool": "codex",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "a1",
                "turn_id": "t1",
                "prompt": "Fix bug",
                "assistant_message": "Done editing file.",
                "git_snapshot": {"dirty_count": 2, "dirty_files": ["a.py", "b.py"]},
            },
            default_mode="auto",
        )
        assert auto_stop["decision"] is None

        # Strict mode blocks once when stop_hook_active is False.
        strict_stop = hub.task_memory.handle_hook_event(
            {
                "tool": "codex",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "s1",
                "turn_id": "t2",
                "prompt": "Fix bug two",
                "assistant_message": "Edited c.py.",
                "git_snapshot": {"dirty_count": 1, "dirty_files": ["c.py"]},
                "stop_hook_active": False,
            },
            default_mode="strict",
        )
        assert strict_stop["decision"] == "block"
        assert "save_checkpoint" in strict_stop["reason"]

        # Strict mode never blocks when stop_hook_active is True.
        strict_retry = hub.task_memory.handle_hook_event(
            {
                "tool": "codex",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "s1",
                "turn_id": "t3",
                "assistant_message": "Summary noted.",
                "git_snapshot": {"dirty_count": 1, "dirty_files": ["c.py"]},
                "stop_hook_active": True,
            },
            default_mode="strict",
        )
        assert strict_retry["decision"] is None

        # Cursor is observe-only and never blocked.
        cursor_stop = hub.task_memory.handle_hook_event(
            {
                "tool": "cursor",
                "event": "stop",
                "cwd": str(project),
                "native_session_id": "c1",
                "turn_id": "t4",
                "assistant_message": "Edited d.py.",
                "git_snapshot": {"dirty_count": 3, "dirty_files": ["d.py"]},
                "stop_hook_active": False,
            },
            default_mode="strict",
        )
        assert cursor_stop["decision"] is None
    finally:
        hub.close()
