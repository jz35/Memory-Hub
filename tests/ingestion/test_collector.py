import json
import asyncio
import sys

import pytest

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def line(text, ident="", role="user"):
    return (
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "id": ident,
                    "type": "message",
                    "role": role,
                    "content": [{"type": "input_text", "text": text}],
                },
            },
            ensure_ascii=False,
        ).encode()
        + b"\n"
    )


@pytest.fixture
def setup(tmp_path):
    store = HubStore(tmp_path / "data" / "hub.sqlite3")
    project = store.create_project("demo", [str(tmp_path / "repo")])
    path = tmp_path / "source.jsonl"
    path.write_bytes(b"")
    yield store, project, path
    store.close()


def test_partial_utf8_and_restart_do_not_lose_or_repeat(setup):
    store, project, path = setup
    data = line("验证码有效期5分钟", "m1")
    path.write_bytes(data[:-3])
    c = Collector(store, [Source("codex", str(path), project)])
    c.scan_once()
    assert store.status()["messages"] == 0
    with path.open("ab") as f:
        f.write(data[-3:])
    c.scan_once()
    Collector(store, c.sources).scan_once()
    assert store.status()["messages"] == 1
    assert store.search_context(project, "验证码")["items"][0]["text"] == "验证码有效期5分钟"


def test_append_updates_requirements_and_keeps_assistant_claim_as_claim(setup):
    store, project, path = setup
    path.write_bytes(line("登录功能10分钟", "m1") + line("完成了", "m2", "assistant"))
    c = Collector(store, [Source("codex", str(path), project)])
    c.scan_once()
    with path.open("ab") as f:
        f.write(line("登录功能改成5分钟", "m3"))
    c.scan_once()
    assert len(store.search_context(project, "登录")["items"]) == 2
    reply = store.search_context(project, "完成")["items"][0]
    assert reply["role"] == "assistant" and not reply["evidence"]


def test_claude_oversized_tool_record_keeps_the_following_dialogue(setup, tmp_path):
    store, project, path = setup
    records = [
        ('user', 'one', 'Initial question'),
        ('user', 'tool-result', [{'type': 'tool_result', 'tool_use_id': 'call', 'content': 'x' * 20000}]),
        ('assistant', 'two', 'Answer after the oversized result'),
    ]
    with path.open('w', encoding='utf-8') as stream:
        for role, uid, content in records:
            stream.write(json.dumps({
                'type': role, 'uuid': uid, 'sessionId': 'chat', 'cwd': str(tmp_path / 'repo'),
                'message': {'role': role, 'content': content},
            }) + '\n')
    collector = Collector(store, [Source('claude', str(path), project)], record_limit=4096)
    collector.scan_once()
    collector.scan_once()
    assert [item['text'] for item in store.read_conversation(project, 'claude:chat')['items']] == [
        'Initial question', 'Answer after the oversized result',
    ]
    issue, = [row for row in store.status()['sources'] if row.get('code') == 'oversized_record']
    assert issue['project_ids'] == [project] and issue['skipped_count'] == 1


def test_rollback_retains_checkpoint_and_replays(setup):
    store, project, path = setup
    path.write_bytes(line("登录", "m1"))
    source = Source("codex", str(path), project)
    c = Collector(store, [source])
    real = store.save_checkpoint

    def broken(*args):
        raise OSError("disk full")

    store.save_checkpoint = broken
    c.scan_once()
    assert store.status()["messages"] == 0
    store.save_checkpoint = real
    c.scan_once()
    assert store.status()["messages"] == 1


def test_rewrite_after_delete_quarantines_unknown_ids(setup):
    store, project, path = setup
    path.write_bytes(line("不要复活这条记录"))
    c = Collector(store, [Source("codex", str(path), project)])
    c.scan_once()
    mid = store.search_context(project, "记录")["items"][0]["id"]
    store.delete_messages(project, [mid])
    path.write_bytes(line("不要复活这条记录") + line("新记录"))
    c.scan_once()
    assert store.status()["messages"] == 1  # ordinary append still excludes old message
    path.write_bytes(line("新记录") + line("不要复活这条记录"))
    c.scan_once()
    assert "quarantined" in [r["status"] for r in store.status()["sources"]]
    assert store.search_context(project, "复活")["items"] == []


def test_unmapped_session_is_not_imported_and_cwd_switch_respects_scope(setup):
    store, project, path = setup
    meta = (
        json.dumps(
            {"type": "session_meta", "payload": {"id": "real-session", "cwd": str(path.parent / "repo")}}
        ).encode()
        + b"\n"
    )
    path.write_bytes(
        meta
        + line("本项目记录", "m1")
        + json.dumps({"type": "turn_context", "payload": {"cwd": str(path.parent / "other")}}).encode()
        + b"\n"
        + line("不应导入", "m2")
    )
    Collector(store, [Source("codex", str(path))]).scan_once()
    assert store.status()["messages"] == 1
    assert store.search_context(project, "导入")["items"] == []


@pytest.mark.parametrize("bind_source", [False, True])
def test_incremental_collection_skips_paused_child_cwd(setup, bind_source):
    store, parent, path = setup
    parent_dir = path.parent / "repo"
    child_dir = parent_dir / "child"
    child = store.create_project("Child", [str(child_dir)])
    collector = Collector(store, [Source("codex", str(path), parent if bind_source else None)])

    def cwd_record(directory, kind="turn_context"):
        return (json.dumps({
            "type": kind,
            "payload": {"id": "mixed-cwd", "cwd": str(directory)},
        }) + "\n").encode()

    path.write_bytes(cwd_record(parent_dir, "session_meta") + line("parent before pause", "m1"))
    collector.scan_once()
    store.pause(child)
    with path.open("ab") as stream:
        stream.write(cwd_record(child_dir / "src") + line("child during pause", "m2"))
    collector.scan_once()
    assert [m["text"] for m in store.export(parent)["messages"]] == ["parent before pause"]
    assert store.status()["unassigned"] == 0

    store.pause(child, False)
    with path.open("ab") as stream:
        stream.write(line("child after resume", "m3"))
        stream.write(cwd_record(parent_dir) + line("parent after resume", "m4"))
    collector.scan_once()
    assert {m["text"] for m in store.export(parent)["messages"]} == {
        "parent before pause", "parent after resume",
    }
    assert [m["text"] for m in store.export(child)["messages"]] == ["child after resume"]


def test_cursor_text_snapshot_revisions_and_jsonl_share_project(setup):
    store, project, path = setup
    cursor = path.with_suffix(".txt")
    cursor.write_text("user:\n登录验证码\n\nassistant:\n尚未运行测试\n", encoding="utf-8")
    c = Collector(store, [Source("cursor", str(cursor), project)])
    c.scan_once()
    with cursor.open("a", encoding="utf-8") as f:
        f.write("\nuser:\n改成5分钟\n")
    c.scan_once()
    assert store.status()["messages"] == 3
    sid = store.db.execute("SELECT id FROM sessions").fetchone()[0]
    assert store.read_conversation(project, sid)["items"][1]["text"] == "尚未运行测试"


def test_bad_source_does_not_block_good_and_pause_hides_reads(setup):
    store, project, path = setup
    bad = path.with_name("bad.jsonl")
    bad.write_text("bad format\n", encoding="utf-8")
    path.write_bytes(line("有效记录", "m1"))
    c = Collector(store, [Source("codex", str(bad), project), Source("codex", str(path), project)])
    c.scan_once()
    assert store.status()["messages"] == 1
    assert "error" in [r["status"] for r in store.status()["sources"]]
    store.pause(project)
    with pytest.raises(ValueError):
        store.search_context(project, "记录")


def test_oversized_record_retains_warning_and_continues_across_restart(setup):
    store, project, path = setup
    first = line("before oversized output", "m1")
    oversized = json.dumps({"payload": {"type": "function_call_output", "output": 'x"\\' * 9000},
                            "type": "response_item"}).encode() + b"\n"
    path.write_bytes(first + oversized[:-1])
    source = Source("codex", str(path), project)
    collector = Collector(store, [source], record_limit=4096)
    collector.scan_once()
    assert store.status()["messages"] == 1
    assert store.checkpoint(collector.key(source, path))["offset"] == len(first)
    assert all(row["status"] != "warning" for row in store.status()["sources"])

    with path.open("ab") as stream:
        stream.write(b"\n" + line("after oversized output", "m2"))
    Collector(store, [source], record_limit=4096).scan_once()
    assert sorted(row["text"] for row in store.export(project)["messages"]) == [
        "after oversized output", "before oversized output",
    ]
    warning, = [row for row in store.status()["sources"] if row["status"] == "warning"]
    assert warning["path"] == str(path.resolve())
    assert warning["project_ids"] == [project]
    assert warning["skipped_count"] == 1 and warning["skipped_offsets"] == [len(first)]

    with path.open("ab") as stream:
        stream.write(line("after a restart", "m3"))
    Collector(store, [source], record_limit=4096).scan_once()
    assert store.status()["messages"] == 3
    assert [row for row in store.status()["sources"] if row["status"] == "warning"] == [warning]

    replacement = line("corrected first message", "m1")
    path.write_bytes(replacement + oversized + line("after oversized output", "m2") + line("after a restart", "m3"))
    Collector(store, [source], record_limit=4096).scan_once()
    assert store.status()["messages"] == 3
    updated, = [row for row in store.status()["sources"] if row["status"] == "warning"]
    assert updated["skipped_count"] == 1 and updated["skipped_offsets"] == [len(replacement)]


def test_oversized_record_cannot_make_ambiguous_metadata_reuse_old_project(setup):
    store, parent, path = setup
    child = store.create_project("child", [str(path.parent / "child")])

    def metadata(sid, cwd):
        return json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(cwd)}}).encode() + b"\n"

    ambiguous = (b'{"type":"response_item","payload":{"type":"function_call_output","output":"'
                 + b'x' * 20000 + b'"},"type":"session_meta"}\n')
    path.write_bytes(metadata("parent", path.parent / "repo") + line("parent dialogue", "m1")
                     + ambiguous + line("untrusted dialogue", "m2")
                     + metadata("child", path.parent / "child") + line("child dialogue", "m3"))
    Collector(store, [Source("codex", str(path), parent)], record_limit=4096).scan_once()
    assert [row["text"] for row in store.export(parent)["messages"]] == ["parent dialogue"]
    assert [row["text"] for row in store.export(child)["messages"]] == ["child dialogue"]
    assert store.status()["unassigned"] == 0


def test_oversized_cursor_record_applies_short_directory_metadata_before_continuing(setup):
    store, parent, path = setup
    child_dir = path.parent / "child"
    child = store.create_project("child", [str(child_dir)])
    rows = [
        {"role": "user", "text": "parent dialogue", "id": "m1"},
        {"role": "tool", "text": "x" * 20000, "cwd": str(child_dir), "session_id": "cursor-child"},
        {"role": "assistant", "text": "child dialogue", "id": "m2"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    Collector(store, [Source("cursor", str(path), parent)], record_limit=4096).scan_once()
    assert [row["text"] for row in store.export(parent)["messages"]] == ["parent dialogue"]
    assert [row["text"] for row in store.export(child)["messages"]] == ["child dialogue"]


def test_unassigned_messages_can_be_assigned_after_source_was_consumed(setup):
    store, project, path = setup
    path.write_bytes(line("待分配的验证码讨论", "m1"))
    collector = Collector(store, [Source("codex", str(path))])
    collector.scan_once()
    assert store.status()["unassigned"] == 1
    store.assign_unassigned(project, Collector.key(collector.sources[0], path))
    assert store.search_context(project, "验证码")["items"]
    assert store.status()["unassigned"] == 0


@pytest.mark.asyncio
async def test_watch_automatically_collects_new_message_and_stops(setup, monkeypatch):
    if sys.platform == "darwin":
        monkeypatch.setattr("memory_hub.ingestion.collector.MACOS_RESCAN_SECONDS", 2)

    class ObservedCollector(Collector):
        scans = 0
        initial_scans_complete = asyncio.Event()

        async def _scan(self):
            await super()._scan()
            self.scans += 1
            if self.scans == 2:
                self.initial_scans_complete.set()

    store, project, path = setup
    collector = ObservedCollector(store, [Source("codex", str(path), project)])
    task = asyncio.create_task(collector.run())
    try:
        await asyncio.wait_for(collector.initial_scans_complete.wait(), 5)
        with path.open("ab") as stream:
            stream.write(line("自动采集验证码", "watch"))
        probe = path.with_name("watch-probe.jsonl")
        for _ in range(50):
            await asyncio.sleep(0.1)
            if store.status()["messages"]:
                break
            probe.touch()
        assert store.status()["messages"] == 1
    finally:
        collector.stop.set()
        await asyncio.wait_for(task, 5)


def test_cursor_snapshot_changed_while_reading_is_retried(setup, monkeypatch):
    from pathlib import Path

    store, project, path = setup
    path = path.with_suffix(".txt")
    path.write_text("user:\n第一条验证码\n", encoding="utf-8")
    read = Path.read_text
    changed = False

    def racing_read(self, *args, **kwargs):
        nonlocal changed
        text = read(self, *args, **kwargs)
        if self == path and not changed:
            changed = True
            with self.open("a", encoding="utf-8") as stream:
                stream.write("\nassistant:\n新增回答\n")
        return text

    monkeypatch.setattr(Path, "read_text", racing_read)
    collector = Collector(store, [Source("cursor", str(path), project)])
    collector.scan_once()
    collector.scan_once()
    assert store.status()["messages"] == 2


def test_same_named_cursor_exports_do_not_overwrite_each_other(setup):
    store, project, path = setup
    other = path.parent / "another" / "source.txt"
    other.parent.mkdir()
    first = path.with_suffix(".txt")
    first.write_text("user:\n第一个讨论\n", encoding="utf-8")
    other.write_text("user:\n第二个讨论\n", encoding="utf-8")
    Collector(
        store, [Source("cursor", str(first), project), Source("cursor", str(other), project)]
    ).scan_once()
    assert store.status()["messages"] == 2


def test_jsonl_rewrite_during_parse_is_retried(setup, monkeypatch):
    import memory_hub.modules.agents.infrastructure.builtin_capture as module

    store, project, path = setup
    path.write_bytes(line("旧内容", "m1"))
    real = module.parse_record
    changed = False

    def racing_parse(*args):
        nonlocal changed
        event = real(*args)
        if not changed:
            changed = True
            path.write_bytes(line("新内容", "m1"))
        return event

    monkeypatch.setattr(module, "parse_record", racing_parse)
    c = Collector(store, [Source("codex", str(path), project)])
    c.scan_once()
    c.scan_once()
    assert store.search_context(project, "新内容")["items"][0]["text"] == "新内容"


@pytest.mark.asyncio
async def test_initial_backfill_drains_more_than_one_batch_without_sixty_second_wait(setup):
    store, project, path = setup
    path.write_bytes(b"".join(line("x" * 200000, f"large-{i}") for i in range(5)))
    c = Collector(store, [Source("codex", str(path), project)])
    await asyncio.wait_for(c._scan(), 10)
    assert store.status()["messages"] == 5


def test_already_consumed_prefix_changes_between_validation_and_open(setup, monkeypatch):
    import memory_hub.ingestion.collector as module

    store, project, path = setup
    path.write_bytes(line("旧记录", "m1"))
    c = Collector(store, [Source("codex", str(path), project)])
    c.scan_once()
    with path.open("ab") as stream:
        stream.write(line("新增记录", "m2"))
    real = module.prefix_hash
    changed = False

    def racing_hash(*args):
        nonlocal changed
        digest = real(*args)
        if not changed:
            changed = True
            path.write_bytes(line("新记录", "m1") + line("新增记录", "m2"))
        return digest

    monkeypatch.setattr(module, "prefix_hash", racing_hash)
    c.scan_once()
    c.scan_once()
    texts = {
        m["text"] for m in store.read_conversation(project, "codex:" + c.fallback_session(path))["items"]
    }
    assert "新记录" in texts and "旧记录" not in texts


def test_configuration_update_does_not_block_following_messages(setup):
    store, project, path = setup
    config = json.dumps({'type':'response_item','payload':{
        'type':'configuration_update','reasoning':{'effort':'high'}}}).encode() + b'\n'
    path.write_bytes(line('第一条验证码', 'before') + config + line('第二条验证码', 'after'))
    collector = Collector(store, [Source('codex', str(path), project)])
    collector.scan_once()
    collector.scan_once()
    assert store.status()['messages'] == 2
    assert len(store.search_context(project, '验证码')['items']) == 2
    assert not any(row['status'] == 'error' for row in store.status()['sources'])


def test_codex_lineage_is_recorded_without_replaying_a_caught_up_file(setup):
    store, project, path = setup
    meta = json.dumps({
        "type": "session_meta",
        "payload": {
            "id": "child-session",
            "cwd": str(path.parent / "repo"),
            "parent_thread_id": "parent-session",
            "thread_source": "subagent",
            "source": {"subagent": {"thread_spawn": {
                "parent_thread_id": "parent-session",
                "agent_nickname": "Mencius",
                "agent_path": "/root/mvp_review",
            }}},
        },
    }, ensure_ascii=False).encode() + b"\n"
    path.write_bytes(meta + line("实现主题清理", "m1"))
    collector = Collector(store, [Source("codex", str(path), project)])
    collector.scan_once()
    collector.scan_once()
    assert store.status()["messages"] == 1
    row = store.db.execute(
        "SELECT kind,parent_session_id,agent_label FROM sessions WHERE source_session_id=?",
        ("child-session",),
    ).fetchone()
    assert row["kind"] == "subagent"
    assert row["parent_session_id"] == "codex:parent-session"
    assert row["agent_label"] == "Mencius"
    store.note_session("codex", "child-session", kind="main")
    assert store.db.execute(
        "SELECT kind FROM sessions WHERE source_session_id=?", ("child-session",)
    ).fetchone()["kind"] == "subagent"
