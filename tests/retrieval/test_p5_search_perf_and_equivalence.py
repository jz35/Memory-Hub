"""P5 tests: exact equivalence vs legacy FTS5 query, adversarial isolation, v24 migration, cache, and plans."""

from __future__ import annotations

from array import array
from contextlib import closing
import sqlite3

import pytest

from memory_hub.retrieval.search import MAX_CACHED_HITS
from memory_hub.retrieval.text import and_expression, blend_scores, event_time, expression
import memory_hub.storage.migrations as migrations
from memory_hub.storage.archives import CONVERSATION_GROUP, parent_conversation_join
from memory_hub.storage.store import HubStore


def _legacy_ranked_ids(
    store: HubStore,
    expr: str,
    project_id: str,
    snapshot: int,
    *,
    topic_id=None,
    tools=None,
    since=None,
    until=None,
    roles=None,
    include_archived=True,
) -> list[str]:
    if not expr:
        return []
    clauses = ["m.project_id=?", "m.seq<=?"]
    args: list = [project_id, snapshot]
    parent_join = ""
    if not include_archived:
        parent_join = parent_conversation_join(snapshot=True)
        args.insert(0, snapshot)
        clauses.append(
            "NOT EXISTS(SELECT 1 FROM archive_states a WHERE a.project_id=m.project_id "
            f"AND a.session_id={CONVERSATION_GROUP} AND a.archived=1)"
        )
    if topic_id:
        clauses.append("EXISTS(SELECT 1 FROM links l WHERE l.message_id=m.id AND l.topic_id=?)")
        args.append(topic_id)
    for field, values in [("s.tool", tools), ("m.role", roles)]:
        if values:
            clauses.append(field + " IN (" + ",".join("?" for _ in values) + ")")
            args.extend(values)
    for operator, value in [(">=", since), ("<=", until)]:
        if value:
            clauses.append("m.timestamp " + operator + " ?")
            args.append(value)
    rows = store.db.execute(
        "WITH hit AS MATERIALIZED ("
        "SELECT message_id, bm25(message_fts) AS relevance FROM message_fts WHERE message_fts MATCH ?) "
        "SELECT m.id AS id, m.seq AS seq, m.timestamp, m.collected_at, min(hit.relevance) AS relevance "
        "FROM hit CROSS JOIN messages m ON m.id=hit.message_id "
        "JOIN sessions s ON s.id=m.session_id" + parent_join + " WHERE "
        + " AND ".join(clauses) + " GROUP BY m.id",
        [expr, *args],
    ).fetchall()
    ranked = blend_scores(
        {
            "id": row["id"],
            "seq": row["seq"],
            "event_time": event_time(row["timestamp"], row["collected_at"]),
            "rank": row["relevance"],
        }
        for row in rows
    )
    return [item["id"] for item in ranked]


def _walk_all_ids(store: HubStore, project_id: str, query: str, **kwargs) -> list[str]:
    seen: list[str] = []
    cursor = None
    for _ in range(50):
        page = store.search_context(project_id, query, cursor=cursor, limit=3, max_chars=12000, **kwargs)
        seen.extend(item["id"] for item in page["items"])
        cursor = page.get("next_cursor")
        if not cursor:
            break
    return seen


def test_exact_equivalence_across_filters_multichunk_revisions_and_archives(tmp_path):
    with closing(HubStore(tmp_path / "eq.sqlite3")) as store:
        alpha = store.create_project("Alpha", [])
        beta = store.create_project("Beta", [])
        topic = store.create_topic(alpha, "T1", [])

        m_ids = []
        # English, CJK, underscore identifiers, paths, multi-chunk (chunk 0, middle, tail), tools & roles.
        m_ids.append(
            store.add_message(
                alpha, "main_a", "codex", "e1", "user",
                "TargetedScheduler AUTH_TIMEOUT src/memory_hub/retrieval/search.py 定向增量调度验证",
                source="fix", position=0, timestamp="2026-01-01T00:00:00Z",
            )
        )
        m_ids.append(
            store.add_message(
                alpha, "main_a", "codex", "e2", "assistant",
                ("填充背景。" * 400) + " TargetedScheduler 定向增量调度验证 TAILMARKER_P5",
                source="fix", position=1, timestamp="2026-02-01T00:00:00Z",
            )
        )
        m_ids.append(
            store.add_message(
                alpha, "main_b", "claude", "e3", "tool",
                "AUTH_TIMEOUT 仅部分匹配 " + ("padding " * 180) + "TargetedScheduler",
                source="fix", position=0, timestamp="2026-03-01T00:00:00Z",
            )
        )
        # Subagent whose parent is main_a (will be archived) and a subagent whose parent is NOT in snapshot.
        store.note_session("codex", "sub_of_a", kind="subagent", parent_session="main_a")
        store.add_message(
            alpha, "sub_of_a", "codex", "e4", "assistant",
            "TargetedScheduler subagent message from archived parent",
            source="fix", position=0, timestamp="2026-04-01T00:00:00Z",
        )
        store.note_session("codex", "orphan_sub", kind="subagent", parent_session="future_parent")
        store.add_message(
            alpha, "orphan_sub", "codex", "e5", "user",
            "TargetedScheduler orphan subagent message",
            source="fix", position=0, timestamp="2026-05-01T00:00:00Z",
        )
        # Revise first message so its new fts_rowid is higher than later messages (non-monotonic fts_rowid).
        store.add_message(
            alpha, "main_a", "codex", "e1", "user",
            "TargetedScheduler AUTH_TIMEOUT src/memory_hub/retrieval/search.py 定向增量调度验证 REVISED_P5",
            source="fix", position=0, timestamp="2026-01-01T00:00:00Z",
        )
        # Beta distractors.
        for i in range(10):
            store.add_message(
                beta, "beta_s", "codex", f"b{i}", "user",
                "TargetedScheduler TargetedScheduler AUTH_TIMEOUT 定向增量调度验证",
                source="fix", position=i, timestamp="2026-06-01T00:00:00Z",
            )

        store.link_messages(alpha, topic, [m_ids[0], m_ids[2]])
        snap_before_parent = int(store.db.execute("SELECT max(seq) FROM messages").fetchone()[0])

        # Add future_parent after snap_before_parent to verify snapshot-aware parent resolution.
        store.add_message(
            alpha, "future_parent", "codex", "fp1", "user",
            "future parent anchor", source="fix", position=0, timestamp="2026-07-01T00:00:00Z",
        )

        # Case 1: no archives yet, full filter matrix.
        cases = [
            ("TargetedScheduler", {}),
            ("定向增量调度验证", {}),
            ("AUTH_TIMEOUT", {}),
            ("src/memory_hub/retrieval/search.py", {}),
            ("TargetedScheduler 定向增量调度验证", {}),
            ("TargetedScheduler nonexistenttoken", {}),  # OR fallback
            ("TAILMARKER_P5", {}),
            ("TargetedScheduler", {"roles": ["user", "assistant"]}),
            ("TargetedScheduler", {"tools": ["claude"]}),
            ("TargetedScheduler", {"topic_id": topic}),
            ("TargetedScheduler", {"since": "2026-02-01T00:00:00Z", "until": "2026-05-01T00:00:00Z"}),
            ("TargetedScheduler", {"include_archived": False}),
        ]
        snapshot = int(store.db.execute("SELECT max(seq) FROM messages").fetchone()[0])
        for query, kwargs in cases:
            and_expr, or_expr = and_expression(query), expression(query)
            expected = _legacy_ranked_ids(store, and_expr, alpha, snapshot, **kwargs)
            if not expected:
                expected = _legacy_ranked_ids(store, or_expr, alpha, snapshot, **kwargs)
            actual = _walk_all_ids(store, alpha, query, **kwargs)
            assert actual == expected, f"Mismatch for query={query!r} kwargs={kwargs}: {actual} != {expected}"
            assert len(actual) == len(set(actual))

        # Case 2: Archive main_a and future_parent; verify sub_of_a is hidden and orphan_sub depends on snapshot.
        store.archives.set(alpha, True, session_id="codex:main_a")
        store.archives.set(alpha, True, session_id="codex:future_parent")

        expr = and_expression("TargetedScheduler")
        exp_now = _legacy_ranked_ids(store, expr, alpha, snapshot + 10, include_archived=False)
        act_now = _walk_all_ids(store, alpha, "TargetedScheduler", include_archived=False)
        assert act_now == exp_now
        assert all(
            store.db.execute("SELECT session_id FROM messages WHERE id=?", (mid,)).fetchone()[0]
            not in ("codex:main_a", "codex:sub_of_a", "codex:orphan_sub")
            for mid in act_now
        )

        # At snap_before_parent, future_parent wasn't present so orphan_sub is NOT grouped under it.
        exp_snap = _legacy_ranked_ids(store, expr, alpha, snap_before_parent, include_archived=False)
        act_snap_seqs = store.search.uncached_ranked_hits(
            expr, alpha, snap_before_parent, None, None, None, None, None, include_archived=False
        )
        act_snap = [
            store.db.execute("SELECT id FROM messages WHERE seq=?", (int(seq),)).fetchone()[0]
            for seq in act_snap_seqs
        ]
        assert act_snap == exp_snap


def test_adversarial_beta_dominance_recency_and_raw_sql_update_trigger(tmp_path):
    with closing(HubStore(tmp_path / "adv.sqlite3")) as store:
        alpha = store.create_project("Alpha", [])
        beta = store.create_project("Beta", [])

        # Beta dominates top BM25 matches with 500 high-density docs.
        with store.transaction():
            for i in range(500):
                store.add_message(
                    beta, "bs", "codex", f"b{i}", "user",
                    "domtoken " * 12, source="fix", position=i, timestamp="2026-06-01T00:00:00Z",
                )
            alpha_ids = [
                store.add_message(
                    alpha, "as", "codex", f"a{i}", "user",
                    f"domtoken noise_{i} " + ("pad " * 30),
                    source="fix", position=i, timestamp=f"2026-01-{i + 1:02d}T00:00:00Z",
                )
                for i in range(15)
            ]

        res = _walk_all_ids(store, alpha, "domtoken")
        assert set(res) == set(alpha_ids)
        assert len(res) == 15

        # Recency weight lets a newer close match outrank a slightly better older match.
        # A third weak hit anchors rank_span so both top docs are close in BM25.
        store.add_message(
            alpha, "rc", "codex", "weak", "user",
            "recencymark " + " ".join(f"w{k}" for k in range(80)),
            source="fix", position=0, timestamp="2023-01-01T00:00:00Z",
        )
        older = store.add_message(
            alpha, "rc", "codex", "old", "user", "recencymark a",
            source="fix", position=1, timestamp="2020-01-01T00:00:00Z",
        )
        newer = store.add_message(
            alpha, "rc", "codex", "new", "user", "recencymark a b",
            source="fix", position=2, timestamp="2026-10-01T00:00:00Z",
        )
        # Raw SQL UPDATE must fire fts_meta_msg_update and flip ranking immediately.
        before = [item["id"] for item in store.search_context(alpha, "recencymark")["items"]]
        assert before[0] == newer
        with store.transaction():
            store.db.execute(
                "UPDATE messages SET timestamp='2027-01-01T00:00:00Z' WHERE id=?", (older,)
            )
        after = [item["id"] for item in store.search_context(alpha, "recencymark")["items"]]
        assert after[0] == older


def test_compact_array_cache_reuses_and_invalidates(tmp_path, monkeypatch):
    import memory_hub.retrieval.search as search_mod

    assert MAX_CACHED_HITS >= 1_000_000
    with closing(HubStore(tmp_path / "cache.sqlite3")) as store:
        pid = store.create_project("CacheProj", [])
        with store.transaction():
            for i in range(25):
                store.add_message(pid, "cs", "codex", f"c{i}", "user", f"cachetok_{i % 2} common", source="fix", position=i)

        first = store.search_context(pid, "common", limit=5)
        assert store._search_cache is not None
        assert isinstance(store._search_cache[1], array)
        assert store._search_cache[1].typecode == "q"
        assert len(store._search_cache[1]) == 25

        queries: list[str] = []
        store.db.set_trace_callback(queries.append)
        try:
            second = store.search_context(pid, "common", limit=5, cursor=first["next_cursor"])
        finally:
            store.db.set_trace_callback(None)
        assert len(second["items"]) == 5
        assert not any("bm25(" in q for q in queries)

        # Threshold guard skips caching when exceeded.
        monkeypatch.setattr(search_mod, "MAX_CACHED_HITS", 10)
        store._search_cache = None
        store.search_context(pid, "common", limit=5)
        assert store._search_cache is None


def test_v23_to_v24_migration_preserves_rowids_and_rolls_back_on_error(tmp_path, monkeypatch):
    import memory_hub.storage.messages as msg_mod

    db_path = tmp_path / "v23.sqlite3"
    with monkeypatch.context() as m:
        m.setattr(migrations, "SCHEMA_VERSION", 23)
        with closing(HubStore(db_path)) as legacy:
            pid = legacy.create_project("MigProj", [])
            legacy.add_message(pid, "s", "codex", "m1", "user", "migtoken short", source="fix", position=0)
            legacy.add_message(pid, "s", "codex", "m2", "assistant", ("长文。" * 450) + " migtoken", source="fix", position=1)
            legacy.add_message(pid, "s", "codex", "m1", "user", "migtoken revised", source="fix", position=0)
            orig_fts = legacy.db.execute("SELECT rowid, message_id, chunk FROM message_fts ORDER BY rowid").fetchall()
            assert legacy.db.execute("PRAGMA user_version").fetchone()[0] == 23

    # Inject v24 failure -> must roll back cleanly and keep user_version == 23.
    orig_v24 = migrations.MIGRATIONS[24]
    with monkeypatch.context() as m:
        def _fail_v24(db):
            orig_v24(db)
            raise RuntimeError("injected v24 failure")

        m.setitem(migrations.MIGRATIONS, 24, _fail_v24)
        with pytest.raises(RuntimeError, match="injected v24 failure"):
            HubStore(db_path)

    with sqlite3.connect(db_path) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 23
        assert raw.execute("SELECT 1 FROM sqlite_master WHERE name='fts_meta'").fetchone() is None

    # Clean upgrade without retokenization.
    with monkeypatch.context() as m:
        m.setattr(msg_mod, "tokens", lambda _t: (_ for _ in ()).throw(AssertionError("must not retokenize")))
        with closing(HubStore(db_path)) as upgraded:
            assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == migrations.SCHEMA_VERSION
            after_fts = upgraded.db.execute(
                "SELECT rowid, message_id, chunk FROM message_fts ORDER BY rowid"
            ).fetchall()
            assert after_fts == orig_fts
            meta_count = upgraded.db.execute("SELECT count(*) FROM fts_meta").fetchone()[0]
            assert meta_count == len(orig_fts)
            hits = upgraded.search_context(pid, "migtoken")["items"]
            assert len(hits) == 2
    assert list(tmp_path.glob("pre-v24-*.sqlite3"))


def test_long_row_page_excerpt_performs_zero_fts_match_queries(tmp_path):
    with closing(HubStore(tmp_path / "excerpt.sqlite3")) as store:
        pid = store.create_project("ExcerptProj", [])
        text = ("前文。" * 500) + "EXCERPT_NEEDLE_P5" + ("后文。" * 300)
        store.add_message(pid, "s", "codex", "m1", "user", text, source="fix", position=0)
        row = store.db.execute("SELECT * FROM messages").fetchone()

        queries: list[str] = []
        store.db.set_trace_callback(queries.append)
        try:
            page = store.search.page([row], '"excerpt_needle_p5"', ["excerpt_needle_p5"], 10, 256)
        finally:
            store.db.set_trace_callback(None)

        assert "EXCERPT_NEEDLE_P5" in page["items"][0]["text"]
        assert not any("MATCH" in q.upper() for q in queries), f"Unexpected FTS MATCH in page(): {queries}"


def test_lazy_topk_matches_legacy_across_shallow_and_deep_pages(tmp_path):
    from memory_hub.retrieval.search import _LazyRankedHits

    def _walk_pages(store: HubStore, pid: str, query: str, max_pages: int = 12) -> list[str]:
        seen: list[str] = []
        cursor = None
        for _ in range(max_pages):
            page = store.search_context(pid, query, cursor=cursor, limit=10, max_chars=12000)
            seen.extend(item["id"] for item in page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return seen

    with closing(HubStore(tmp_path / "lazy.sqlite3")) as store:
        pid = store.create_project("LazyProj", [])
        with store.transaction():
            for i in range(650):
                noise = " ".join(f"w{k}" for k in range(i % 25))
                ts = f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}T00:00:00Z"
                body = f"lazyboth {noise}" + ((" " + "pad " * 300) if i % 50 == 0 else "")
                store.add_message(pid, "s1", "codex", f"b{i}", "user", body, source="fix", position=i, timestamp=ts)
            # Degenerate case 1: rank_span == 0, seq_span > 0
            for i in range(560):
                ts = f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}T00:00:00Z"
                store.add_message(pid, "s2", "codex", f"r{i}", "user", "lazyeqrank", source="fix", position=i, timestamp=ts)
            # Degenerate case 2: rank_span > 0, seq_span == 0
            for i in range(560):
                noise = " ".join(f"q{k}" for k in range(i % 20))
                store.add_message(
                    pid, "s3", "codex", f"t{i}", "user", f"lazyeqts {noise}",
                    source="fix", position=i, timestamp="2026-06-01T00:00:00Z",
                )
            # Degenerate case 3: both rank_span == 0 and seq_span == 0
            for i in range(560):
                store.add_message(
                    pid, "s4", "codex", f"c{i}", "user", "lazyeqboth",
                    source="fix", position=i, timestamp="2026-06-01T00:00:00Z",
                )

        snap = int(store.db.execute("SELECT max(seq) FROM messages").fetchone()[0])

        # Shallow pages keep _LazyRankedHits._full unmaterialized with zero bm25 queries on Page 2.
        p1 = store.search_context(pid, "lazyboth", limit=10, max_chars=12000)
        cached = store._search_cache[1]
        assert isinstance(cached, _LazyRankedHits)
        assert cached._full is None

        queries: list[str] = []
        store.db.set_trace_callback(queries.append)
        try:
            p2 = store.search_context(pid, "lazyboth", limit=10, max_chars=12000, cursor=p1["next_cursor"])
        finally:
            store.db.set_trace_callback(None)
        assert cached._full is None
        assert not any("bm25(" in q for q in queries)

        # Deep pagination lazily materializes _full and frees raw lists, still with zero bm25 queries.
        queries.clear()
        store.db.set_trace_callback(queries.append)
        try:
            seen = [item["id"] for item in p1["items"]] + [item["id"] for item in p2["items"]]
            cursor = p2["next_cursor"]
            for _ in range(10):
                pg = store.search_context(pid, "lazyboth", limit=10, max_chars=12000, cursor=cursor)
                seen.extend(item["id"] for item in pg["items"])
                cursor = pg.get("next_cursor")
                if not cursor:
                    break
        finally:
            store.db.set_trace_callback(None)
        assert isinstance(cached._full, array)
        assert cached._seqs is None
        assert not any("bm25(" in q for q in queries)
        assert len(seen) == 120 and len(set(seen)) == 120

        expected_both = _legacy_ranked_ids(store, and_expression("lazyboth"), pid, snap)[:120]
        assert seen == expected_both

        # Verify all 3 degenerate span cases match legacy reference bit-for-bit across 120 items.
        for q in ("lazyeqrank", "lazyeqts", "lazyeqboth"):
            actual = _walk_pages(store, pid, q, max_pages=12)
            expected = _legacy_ranked_ids(store, and_expression(q), pid, snap)[:120]
            assert actual == expected, f"Mismatch for degenerate query {q}"

