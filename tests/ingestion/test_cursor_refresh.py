import json
import pytest

from memory_hub.ingestion.collector import Collector, prefix_hash
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def legacy(store, project, path, bodies):
    offset = 0
    ids = []
    chunks = []
    sid = Collector.fallback_session(path)
    for role, body in bodies:
        raw = (
            json.dumps(
                {"role": role, "message": {"content": [{"type": "text", "text": body}]}}, ensure_ascii=False
            )
            + "\n"
        ).encode()
        ids.append(
            store.add_message(
                project,
                sid,
                "cursor",
                f"source:{path.resolve()}:v0:{offset}",
                role,
                body,
                source=str(path.resolve()),
                position=offset,
            )
        )
        store.assign_topic(project, ids[-1])
        chunks.append(raw)
        offset += len(raw)
    path.write_bytes(b"".join(chunks))
    stat = path.stat()
    source = Source("cursor", str(path), project)
    with store.transaction():
        store.save_checkpoint(
            Collector.key(source, path),
            {
                "offset": offset,
                "prefix_hash": prefix_hash(path, offset),
                "identity": f"{stat.st_dev}:{stat.st_ino}",
                "generation": 0,
                "session": sid,
                "cwd": "",
                "size": stat.st_size,
                "mtime": stat.st_mtime_ns,
            },
        )
    return source, ids


@pytest.mark.parametrize("delete_reply", [False, True])
def test_unchanged_legacy_source_is_refreshed_with_ids_and_manual_decisions_retained(tmp_path, delete_reply):
    store = HubStore(tmp_path / "hub.sqlite3")
    try:
        p = store.create_project("A", [])
        path = tmp_path / "cursor.jsonl"
        text = "<timestamp>Sunday, Oct 25, 2026, 10:07 AM (UTC+8)</timestamp>\n<user_query>\n登录验证码改为7分钟。\n</user_query>"
        source, ids = legacy(store, p, path, [("user", text), ("assistant", "等待批准，未运行测试。")])
        manual = store.create_topic(p, "人工保留的主题", [])
        store.link_messages(p, manual, [ids[0]])
        if delete_reply:
            store.delete_messages(p, [ids[1]])
        original = path.read_bytes()
        collector = Collector(store, [source])
        collector.scan_once()
        collector.scan_once()
        messages = store.export(p)["messages"]
        assert messages[0]["text"] == "登录验证码改为7分钟。"
        assert [m["id"] for m in messages] == (ids[:1] if delete_reply else ids)
        assert path.read_bytes() == original
        assert ids[0] in [m["id"] for m in store.get_topic_context(p, manual)["items"]]
        assert not any(t["name"].startswith("<timestamp>") for t in store.list_topics(p))
        assert store.checkpoint(Collector.key(source, path))["parser_version"] >= 2
        if delete_reply:
            assert store.db.execute("SELECT count(*) FROM exclusions").fetchone()[0] == 1
    finally:
        store.close()


def test_parser_refresh_continues_across_batches_without_resetting_to_zero(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    try:
        p = store.create_project("A", [])
        path = tmp_path / "large.jsonl"
        bodies = [
            ("user", f"<timestamp>now</timestamp>\n<user_query>大消息{i}\n" + "x" * 210000 + "</user_query>")
            for i in range(4)
        ]
        source, ids = legacy(store, p, path, bodies)
        c = Collector(store, [source])
        for _ in range(4):
            c.scan_once()
        messages = store.export(p)["messages"]
        assert [m["id"] for m in messages] == ids
        assert all(m["text"].startswith("大消息") for m in messages)
        cp = store.checkpoint(Collector.key(source, path))
        assert cp["offset"] == path.stat().st_size and not cp.get("parser_refresh")
    finally:
        store.close()


def test_rewrite_of_unconsumed_legacy_tail_cannot_resurrect_deleted_message(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    try:
        p = store.create_project("A", [])
        path = tmp_path / "large.jsonl"
        bodies = [
            ("user", f"<timestamp>now</timestamp>\n<user_query>旧消息{i}\n" + "x" * 210000 + "</user_query>")
            for i in range(4)
        ]
        source, ids = legacy(store, p, path, bodies)
        store.delete_messages(p, [ids[-1]])
        c = Collector(store, [source])
        c.scan_once()
        cp = store.checkpoint(Collector.key(source, path))
        assert cp.get("parser_refresh") is True
        original = path.read_bytes()
        extra = (
            json.dumps(
                {"role": "user", "message": {"content": "插入一条会移动后续位置的记录"}}, ensure_ascii=False
            )
            + "\n"
        ).encode()
        path.write_bytes(original[: cp["offset"]] + extra + original[cp["offset"] :])
        c.scan_once()
        assert store.checkpoint(Collector.key(source, path)).get("quarantined") is True
        assert store.db.execute("SELECT count(*) FROM exclusions").fetchone()[0] == 1
        assert not any("旧消息3" in m["text"] for m in store.export(p)["messages"])
    finally:
        store.close()


@pytest.mark.parametrize("delete_first", [False, True])
def test_parser_replay_rebuilds_initial_context_before_later_project_and_session_switch(
    tmp_path, delete_first
):
    store = HubStore(tmp_path / "hub.sqlite3")
    try:
        a = store.create_project("A", [])
        b = store.create_project("B", [str(tmp_path / "B")])
        path = tmp_path / "mixed.jsonl"
        first = "<timestamp>now</timestamp>\n<user_query>FIRSTSECRET</user_query>"
        raw_first = (json.dumps({"role": "user", "message": {"content": first}}) + "\n").encode()
        raw_second = (
            json.dumps(
                {
                    "role": "assistant",
                    "session_id": "later-session",
                    "cwd": str(tmp_path / "B"),
                    "message": {"content": "SECOND"},
                }
            )
            + "\n"
        ).encode()
        path.write_bytes(raw_first + raw_second)
        sid = Collector.fallback_session(path)
        first_id = store.add_message(
            a,
            sid,
            "cursor",
            f"source:{path.resolve()}:v0:0",
            "user",
            first,
            source=str(path.resolve()),
            position=0,
        )
        second_id = store.add_message(
            b,
            "later-session",
            "cursor",
            f"source:{path.resolve()}:v0:{len(raw_first)}",
            "assistant",
            "SECOND",
            source=str(path.resolve()),
            position=len(raw_first),
        )
        if delete_first:
            store.delete_messages(a, [first_id])
        source = Source("cursor", str(path), a)
        stat = path.stat()
        with store.transaction():
            store.save_checkpoint(
                Collector.key(source, path),
                {
                    "offset": stat.st_size,
                    "prefix_hash": prefix_hash(path, stat.st_size),
                    "identity": f"{stat.st_dev}:{stat.st_ino}",
                    "generation": 0,
                    "session": "later-session",
                    "cwd": str(tmp_path / "B"),
                    "size": stat.st_size,
                    "mtime": stat.st_mtime_ns,
                },
            )
        Collector(store, [source]).scan_once()
        assert [m["id"] for m in store.export(b)["messages"]] == [second_id]
        a_rows = store.export(a)["messages"]
        assert [m["id"] for m in a_rows] == ([] if delete_first else [first_id])
        if a_rows:
            assert a_rows[0]["text"] == "FIRSTSECRET"
        if delete_first:
            path.write_bytes(raw_second + raw_first)
            Collector(store, [source]).scan_once()
            assert store.checkpoint(Collector.key(source, path)).get("quarantined") is True
            assert not any("FIRSTSECRET" in m["text"] for m in store.export(b)["messages"])
    finally:
        store.close()


def test_user_query_only_legacy_candidate_is_repaired(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    try:
        p = store.create_project("A", [])
        source, ids = legacy(
            store, p, tmp_path / "cursor.jsonl", [("user", "<user_query>登录要求</user_query>")]
        )
        Collector(store, [source]).scan_once()
        assert store.export(p)["messages"][0]["text"] == "登录要求"
        assert not any(t["name"].startswith("<user_query>") for t in store.list_topics(p))
    finally:
        store.close()
