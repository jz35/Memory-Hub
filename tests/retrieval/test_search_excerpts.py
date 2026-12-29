import base64
import json

import pytest

from memory_hub.retrieval.text import blend_scores, content_terms, tokens
from memory_hub.storage.store import HubStore, pack


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path / "hub.sqlite3")
    yield store, store.create_project("A", [])
    store.close()


def add(store, project, text, key):
    return store.add_message(project, "s", "codex", key, "user", text, source="fixture", position=0)


@pytest.mark.parametrize("budget", [256, 12000])
@pytest.mark.parametrize(
    "marker,query",
    [
        ("TAILMARKQZ9284", "TAILMARKQZ9284"),
        ("验证码修改七分钟", "验证码修改七分钟"),
        ("GatewayTimeout", "gatewaytimeout"),
    ],
)
def test_tail_match_is_visible_with_stored_text_offsets(hub, budget, marker, query):
    store, project = hub
    text = "😀İ历史材料。\n" * 2500 + marker + "：最终要求。"
    mid = add(store, project, text, "tail")
    result = store.search_context(project, query, max_chars=budget)
    item = result["items"][0]
    assert marker in item["text"]
    assert item["id"] == mid and item["text_offset"] > 0
    assert text[item["text_offset"] : item["text_offset"] + len(item["text"])] == item["text"]
    assert item["match_offset"] == text.index(marker)
    assert item["omitted_before"] is True
    assert result["text_chars"] <= budget


def test_match_near_end_of_first_index_chunk_is_centered_in_small_budget(hub):
    store, project = hub
    text = "x " * 450 + "NEEDLEQZ9284" + "后面的正文" * 500
    add(store, project, text, "first-chunk")
    assert "NEEDLEQZ9284" in store.search_context(project, "NEEDLEQZ9284", max_chars=256)["items"][0]["text"]


def test_search_pages_hits_once_and_freezes_insert_boundary(hub):
    store, project = hub
    ids = [add(store, project, "旧背景。" * 500 + "HITVALUEQ928", str(i)) for i in range(3)]
    page = store.search_context(project, "HITVALUEQ928", max_chars=256)
    add(store, project, "HITVALUEQ928 new", "later")
    seen = []
    for _ in range(5):
        for item in page["items"]:
            assert "HITVALUEQ928" in item["text"]
            seen.append(item["id"])
        if not page["next_cursor"]:
            break
        page = store.search_context(project, "HITVALUEQ928", cursor=page["next_cursor"], max_chars=256)
    assert seen == list(reversed(ids))


def test_search_excerpts_do_not_change_full_original_paging(hub):
    store, project = hub
    text = "背景。" * 800 + "FULLTEXTMARK928"
    add(store, project, text, "original")
    snippet = store.search_context(project, "FULLTEXTMARK928")["items"][0]
    assert snippet["text_offset"] > 0
    page = store.read_conversation(project, "codex:s", max_chars=512)
    chunks = []
    while True:
        chunks.extend(m["text"] for m in page["items"])
        if not page["next_cursor"]:
            break
        page = store.read_conversation(project, "codex:s", max_chars=512, cursor=page["next_cursor"])
    assert "".join(chunks) == text


@pytest.mark.parametrize("prefix", ["concatenate ", "catfish "])
def test_excerpt_centers_actual_index_word_not_substring_inside_another_word(hub, prefix):
    store, project = hub
    text = prefix + "x " * 400 + "cat"
    add(store, project, text, "word-boundary")
    item = store.search_context(project, "cat", max_chars=256)["items"][0]
    assert item["match_offset"] == text.rfind("cat")
    assert item["text"].endswith("cat") and item["text_offset"] > 0


def test_indexed_underscore_part_is_still_a_valid_match(hub):
    store, project = hub
    text = "x " * 450 + "AUTH_TIMEOUT" + " next" * 200
    add(store, project, text, "identifier-part")
    item = store.search_context(project, "timeout", max_chars=256)["items"][0]
    assert item["match_offset"] == text.index("TIMEOUT") and "TIMEOUT" in item["text"]


def test_required_terms_omit_bigrams_that_cross_words():
    required = content_terms("验证码有效期")
    assert "码有" in tokens("验证码有效期")
    assert "码有" not in required
    assert "验证码" in required and "有效期" in required


def test_blend_lets_a_close_new_hit_pass_an_older_best_match():
    older_best = {"id": "old", "seq": 1, "rank": -1.0}
    close_new = {"id": "new", "seq": 9, "rank": -0.8}
    weak = {"id": "weak", "seq": 5, "rank": -0.1}
    assert [hit["id"] for hit in blend_scores([older_best, close_new, weak])] == ["new", "old", "weak"]
    tied = blend_scores([{"id": "old", "seq": 1, "rank": -0.5}, {"id": "new", "seq": 2, "rank": -0.5}])
    assert [hit["id"] for hit in tied] == ["new", "old"]
    same_time = blend_scores([
        {"id": "old", "seq": 1, "event_time": 10, "rank": -0.5},
        {"id": "new", "seq": 2, "event_time": 10, "rank": -0.5},
    ])
    assert [hit["id"] for hit in same_time] == ["new", "old"]


def test_search_keeps_every_term_and_ranks_repeated_terms_ahead_of_a_newer_mention(hub):
    store, project = hub
    repeated = add(store, project, "alpha beta " * 30, "repeated")
    newer = add(store, project, "padding " * 80 + "alpha beta", "newer")
    partial = add(store, project, "beta only", "partial")
    result = store.search_context(project, "alpha beta")
    ids = [item["id"] for item in result["items"]]
    assert result["match_mode"] == "all_terms"
    assert ids[0] == repeated
    assert newer in ids and partial not in ids


def test_split_chinese_terms_match_without_the_cross_word_bigram(hub):
    store, project = hub
    split = add(store, project, "验证码。有效期。", "split")
    add(store, project, "只提到有效期", "partial")
    result = store.search_context(project, "验证码有效期")
    assert result["match_mode"] == "all_terms"
    assert [item["id"] for item in result["items"]] == [split]


def test_search_falls_back_to_any_term_and_pages_without_changing_mode(hub):
    store, project = hub
    older = add(store, project, "alpha only", "1")
    newer = add(store, project, "beta only", "2")
    result = store.search_context(project, "alpha beta", limit=1)
    assert result["match_mode"] == "any_term"
    assert result["truncated"] is True
    seen = [item["id"] for item in result["items"]]
    page = store.search_context(project, "alpha beta", limit=1, cursor=result["next_cursor"])
    assert page["match_mode"] == "any_term" and page["next_cursor"] is None
    seen.extend(item["id"] for item in page["items"])
    assert seen == [newer, older]
    raw = json.loads(base64.urlsafe_b64decode(result["next_cursor"]))
    raw.pop("mode")
    with pytest.raises(ValueError):
        store.search_context(project, "alpha beta", cursor=pack(raw))


def test_all_term_pages_skip_partial_matches_and_freeze_new_messages(hub):
    store, project = hub
    ids = [add(store, project, "alpha beta shared", str(i)) for i in range(3)]
    partial = add(store, project, "beta shared", "partial")
    page = store.search_context(project, "alpha beta", limit=1)
    add(store, project, "alpha beta shared", "later")
    seen = []
    for _ in range(5):
        assert page["match_mode"] == "all_terms"
        seen.extend(item["id"] for item in page["items"])
        if not page["next_cursor"]:
            break
        page = store.search_context(project, "alpha beta", limit=1, cursor=page["next_cursor"])
    assert seen == list(reversed(ids))
    assert partial not in seen


def test_search_pages_reuse_ranking_until_database_changes(hub):
    store, project = hub
    for i in range(20):
        add(store, project, 'cachebenchmark', str(i))
    first = store.search_context(project, 'cachebenchmark', limit=2)
    queries = []
    store.db.set_trace_callback(queries.append)
    try:
        second = store.search_context(project, 'cachebenchmark', limit=2, cursor=first['next_cursor'])
    finally:
        store.db.set_trace_callback(None)
    assert len(second['items']) == 2
    assert not any('bm25(' in q for q in queries)


@pytest.mark.parametrize('external', [False, True])
def test_search_cached_pages_follow_revisions_and_deletions(hub, external):
    store, project = hub
    ids = [add(store, project, 'cachebenchmark', str(i)) for i in range(20)]
    first = store.search_context(project, 'cachebenchmark', limit=2)
    writer = HubStore(store.path) if external else store
    try:
        add(writer, project, 'differentword', '8')
        writer.delete_messages(project, [ids[9]])
        actual = store.search_context(project, 'cachebenchmark', limit=20, cursor=first['next_cursor'])
        fresh = HubStore(store.path)
        try:
            expected = fresh.search_context(project, 'cachebenchmark', limit=20, cursor=first['next_cursor'])
        finally:
            fresh.close()
        assert actual == expected
        assert ids[8] not in {item['id'] for item in actual['items']}
        assert ids[9] not in {item['id'] for item in actual['items']}
    finally:
        if external:
            writer.close()


def test_search_does_not_retain_results_from_rolled_back_transaction(hub):
    store, project = hub
    for i in range(5):
        add(store, project, 'rollbackbenchmark', str(i))
    before = store.search_context(project, 'rollbackbenchmark')
    with pytest.raises(RuntimeError, match='rollback'):
        with store.transaction():
            add(store, project, 'changedword', '2')
            assert len(store.search_context(project, 'rollbackbenchmark')['items']) == 4
            raise RuntimeError('rollback')
    assert store.search_context(project, 'rollbackbenchmark') == before


@pytest.mark.parametrize('external', [False, True])
def test_cached_topic_pages_follow_unlink_rollback_and_project_pause(hub, external):
    store, project = hub
    ids = [add(store, project, 'topiccacheprobe', str(i)) for i in range(6)]
    topic = store.create_topic(project, 'cache topic', [])
    store.link_messages(project, topic, ids)
    first = store.search_context(project, 'topiccacheprobe', topic_id=topic, limit=1)
    writer = HubStore(store.path) if external else store
    try:
        writer.unlink_messages(project, topic, [ids[2]])
        page = store.search_context(project, 'topiccacheprobe', topic_id=topic, limit=20,
                                    cursor=first['next_cursor'])
        assert ids[2] not in {item['id'] for item in page['items']}
        with pytest.raises(RuntimeError, match='rollback'):
            with writer.transaction():
                writer.unlink_messages(project, topic, [ids[3]])
                inside = writer.search_context(project, 'topiccacheprobe', topic_id=topic)
                assert ids[3] not in {item['id'] for item in inside['items']}
                raise RuntimeError('rollback')
        after = store.search_context(project, 'topiccacheprobe', topic_id=topic)
        assert ids[3] in {item['id'] for item in after['items']}
        writer.pause(project)
        with pytest.raises(ValueError, match='paused'):
            store.search_context(project, 'topiccacheprobe', topic_id=topic, cursor=first['next_cursor'])
        writer.pause(project, False)
        assert ids[2] not in {item['id'] for item in store.search_context(
            project, 'topiccacheprobe', topic_id=topic)['items']}
    finally:
        if external:
            writer.close()


def test_read_conversation_filters_roles_and_skips_tool_only_pages(hub):
    store, project = hub
    other = store.create_project("B", [])
    store.add_message(project, "mixed", "codex", "u1", "user", "first question", source="fixture", position=0)
    for i in range(45):
        store.add_message(project, "mixed", "codex", f"t-mid-{i}", "tool", f"tool-output-{i} " * 80,
                          source="fixture", position=1 + i)
    store.add_message(project, "mixed", "codex", "a1", "assistant", "first answer", source="fixture", position=50)
    for i in range(40):
        store.add_message(project, "mixed", "codex", f"t-end-{i}", "tool", f"trailing-tool-{i} " * 80,
                          source="fixture", position=60 + i)
    store.add_message(project, "tool-only", "codex", "only-t", "tool", "raw tool log", source="fixture", position=0)
    store.add_message(other, "foreign", "codex", "f-u", "user", "private", source="fixture", position=0)

    filtered = store.read_conversation(project, "codex:mixed", roles=("user", "assistant"), max_chars=512)
    assert [(m["role"], m["text"]) for m in filtered["items"]] == [
        ("user", "first question"),
        ("assistant", "first answer"),
    ]
    assert filtered["next_cursor"] is None

    unfiltered = store.read_conversation(project, "codex:mixed", max_chars=512)
    assert unfiltered["next_cursor"] is not None
    with pytest.raises(ValueError, match="cursor"):
        store.read_conversation(project, "codex:mixed", cursor=unfiltered["next_cursor"],
                                roles=("user", "assistant"), max_chars=512)
    with pytest.raises(ValueError, match="roles"):
        store.read_conversation(project, "codex:mixed", roles=("system",))
    with pytest.raises(ValueError, match="roles"):
        store.read_conversation(project, "codex:mixed", roles="user")
    with pytest.raises(ValueError, match="roles"):
        store.read_conversation(project, "codex:mixed", roles=())

    empty = store.read_conversation(project, "codex:tool-only", roles=("user", "assistant"))
    assert empty["items"] == [] and empty["next_cursor"] is None

    with pytest.raises(ValueError, match="conversation not found"):
        store.read_conversation(project, "codex:foreign", roles=("user", "assistant"))

