import pytest

from memory_hub.storage.store import HubStore


@pytest.fixture
def store(tmp_path):
    hub = HubStore(tmp_path / "hub.sqlite3")
    yield hub
    hub.close()


def add(store, project, text, key, *, session="s1", **kwargs):
    return store.add_message(
        project,
        session,
        kwargs.pop("tool", "codex"),
        key,
        "user",
        text,
        source="fixture.jsonl",
        position=int(key) if key.isdigit() else 0,
        **kwargs,
    )


def test_cross_tool_projects_use_paths_not_names(store):
    a = store.create_project("demo", ["D:/work/a"])
    b = store.create_project("demo", ["D:/work/b"])
    store.map_path(a, "D:/other/alias")
    assert a != b
    assert store.resolve_project("d:\\work\\a\\src") == a
    assert store.resolve_project("D:/other/alias") == a
    assert store.resolve_project("D:/work/ab") is None
    with pytest.raises(ValueError):
        store.map_path(b, "D:/work/a")


def test_search_chinese_code_updates_and_project_isolation(store):
    a = store.create_project("A", [])
    b = store.create_project("B", [])
    add(store, a, "登录功能 验证码有效期10分钟 auth_timeout", "1")
    add(store, a, "登录功能 验证码改成5分钟 auth_timeout", "2")
    add(store, b, "登录功能 验证码99分钟", "3")
    hits = store.search_context(a, "验证码")
    assert len(hits["items"]) == 2
    assert {h["project_id"] for h in hits["items"]} == {a}
    assert len(store.search_context(a, "auth_timeout")["items"]) == 2
    assert store.search_context(a, '" OR * --')["items"] == []


def test_id_read_cannot_cross_project_and_pagination_keeps_large_message(store):
    a, b = store.create_project("A", []), store.create_project("B", [])
    text = "中" * 750
    m = add(store, a, text, "1")
    with pytest.raises(ValueError):
        store.read_conversation(b, "codex:s1")
    first = store.read_conversation(a, "codex:s1", max_chars=256)
    second = store.read_conversation(a, "codex:s1", cursor=first["next_cursor"], max_chars=256)
    third = store.read_conversation(a, "codex:s1", cursor=second["next_cursor"], max_chars=256)
    assert "".join(p["items"][0]["text"] for p in [first, second, third]) == text
    assert first["items"][0]["id"] == m
    assert third["next_cursor"] is None


def test_repeated_user_text_kept_but_native_revision_updates(store):
    a = store.create_project("A", [])
    m1 = add(store, a, "继续", "1")
    m2 = add(store, a, "继续", "2")
    assert m1 != m2
    assert add(store, a, "继续", "1") == m1
    assert add(store, a, "继续修订", "1") == m1
    rows = store.read_conversation(a, "codex:s1")["items"]
    assert len(rows) == 2 and rows[0]["revision"] == 2


def test_topics_merge_unlink_and_delete_do_not_resurrect(store):
    a = store.create_project("A", [])
    m = add(store, a, "登录 部署", "1")
    t1 = store.create_topic(a, "登录", ["验证"])
    t2 = store.create_topic(a, "部署", [])
    store.link_messages(a, t1, [m])
    store.link_messages(a, t2, [m])
    store.archive_topic(a, t1)
    assert store.get_topic_context(a, t2)["items"][0]["id"] == m
    store.delete_messages(a, [m])
    assert add(store, a, "登录 部署", "1") is None
    assert store.search_context(a, "登录")["items"] == []
    assert store.get_topic_context(a, t2)["items"] == []


def test_topic_rename_merge_and_cross_project_link_rejected(store):
    a, b = store.create_project("A", []), store.create_project("B", [])
    m = add(store, a, "登录", "1")
    x, y = store.create_topic(a, "登录", []), store.create_topic(a, "认证", [])
    other = store.create_topic(b, "登录", [])
    store.link_messages(a, x, [m])
    with pytest.raises(ValueError):
        store.link_messages(a, other, [m])
    store.merge_topics(a, x, y)
    store.rename_topic(a, y, "账号认证", ["登录"])
    assert store.get_topic_context(a, y)["items"][0]["id"] == m


def test_transaction_rollback_and_backup(store, tmp_path):
    a = store.create_project("A", [])
    with pytest.raises(RuntimeError), store.transaction():
        add(store, a, "不应保存", "1")
        raise RuntimeError("disk failed")
    assert store.search_context(a, "保存")["items"] == []
    add(store, a, "可恢复记录", "2")
    target = tmp_path / "backup.sqlite3"
    store.backup(target)
    recovered = HubStore(target)
    assert len(recovered.search_context(a, "恢复")["items"]) == 1
    recovered.close()


def test_unlink_is_not_automatically_recreated_and_can_be_explicitly_restored(store):
    p = store.create_project("A", [])
    m = add(store, p, "验证码", "1")
    t = store.create_topic(p, "验证码", [])
    store.assign_topic(p, m)
    store.unlink_messages(p, t, [m])
    store.assign_topic(p, m)
    assert store.get_topic_context(p, t)["items"] == []
    store.link_messages(p, t, [m])
    assert store.get_topic_context(p, t)["items"][0]["id"] == m


def test_candidate_uses_first_meaningful_user_message_and_two_sessions_for_visibility(store):
    project = store.create_project("A", [])
    messages = [
        add(store, project, "# AGENTS.md instructions", "1"),
        add(store, project, "Deploy the application", "2"),
        add(store, project, "Review the release", "3"),
    ]
    for message in messages:
        store.assign_topic(project, message)
    assert [tuple(row) for row in store.db.execute("SELECT name FROM topics")] == [
        ("Deploy the application",)
    ]
    assert store.topics.list(project, include_candidates=False) == []
    assert store.list_topics_page(project)["items"] == []

    other = add(store, project, "Deploy the application", "1", session="s2")
    store.assign_topic(project, other)
    (topic,) = store.topics.list(project, include_candidates=False)
    assert topic["id"] == store.list_topics_page(project)["items"][0]["id"]
    assert {row["id"] for row in store.get_topic_context(project, topic["id"])["items"]} == {
        *messages[1:], other
    }


def test_cleanup_preserves_protected_topics_and_does_not_regenerate_archived_names(store):
    project = store.create_project("A", [])
    first = add(store, project, "# AGENTS.md instructions", "1")
    second = add(store, project, "Deploy the application", "2")
    third = add(store, project, "Review the release", "3")
    names = {
        "injected": ("# AGENTS.md instructions", [], "provisional", first, "rule_candidate"),
        "first": ("Deploy the application", [], "provisional", second, "rule_candidate"),
        "later": ("Review the release", [], "provisional", third, "rule_candidate"),
        "alias": ("<environment_context>", ["saved alias"], "provisional", third, "rule_candidate"),
        "manual": ("<INSTRUCTIONS>", [], "provisional", third, "user"),
        "confirmed": ("<external_source>", [], "confirmed", third, "rule_candidate"),
    }
    ids = {}
    for key, (name, aliases, state, message, method) in names.items():
        ids[key] = store.create_topic(project, name, aliases, state)
        store.link_messages(project, ids[key], [message], method=method)

    archived = store.topics.cleanup(project)
    assert {topic["id"] for topic in archived} == {ids["injected"], ids["later"]}
    new = add(store, project, "Review the release", "1", session="s2")
    store.assign_topic(project, new)
    store.assign_topic(project, third)
    assert {row[0] for row in store.db.execute("SELECT id FROM topics WHERE state!='archived'")} == {
        ids[key] for key in ("first", "alias", "manual", "confirmed")
    }
    assert store.get_topic_context(project, ids["manual"])["items"][0]["id"] == third
    assert store.topics.cleanup(project) == []


def test_paging_freezes_insert_boundary_and_reads_more_than_one_hundred(store):
    p = store.create_project("A", [])
    for i in range(105):
        add(store, p, "验证码", str(i))
    page = store.read_conversation(p, "codex:s1", limit=30)
    seen = [m["id"] for m in page["items"]]
    add(store, p, "后来新增验证码", "new")
    while page["next_cursor"]:
        page = store.read_conversation(p, "codex:s1", limit=30, cursor=page["next_cursor"])
        seen.extend(m["id"] for m in page["items"])
    assert len(seen) == len(set(seen)) == 105


def test_topic_query_and_empty_query_still_validate_scope(store):
    p, q = store.create_project("A", []), store.create_project("B", [])
    t = store.create_topic(p, "登录", [])
    m1 = add(store, p, "验证码", "1")
    m2 = add(store, p, "部署", "2")
    store.link_messages(p, t, [m1, m2])
    assert [r["id"] for r in store.get_topic_context(p, t, "验证码")["items"]] == [m1]
    with pytest.raises(ValueError):
        store.search_context(q, "", topic_id=t)


def test_topic_pages_do_not_hide_the_one_hundred_and_first_topic(store):
    p = store.create_project("A", [])
    for i in range(105):
        store.create_topic(p, f"topic-{i}", [])
    first = store.list_topics_page(p)
    second = store.list_topics_page(p, cursor=first["next_cursor"])
    assert len(first["items"]) == 100 and len(second["items"]) == 5
