from contextlib import closing
from memory_hub.storage.store import HubStore
from memory_hub.sync.identity import SyncIdentity
from memory_hub.sync.store import SyncStore


def test_remote_source_order_pagination_evidence_and_path_isolation(tmp_path):
    with closing(HubStore(tmp_path/'a'/'hub.db')) as a, closing(HubStore(tmp_path/'b'/'hub.db')) as b:
        pa = a.create_project('A', ['/synthetic/windows/project'])
        pb = b.create_project('B', [])
        SyncIdentity(a).bind_project(pa, 'global')
        SyncIdentity(b).bind_project(pb, 'global')
        for i in range(3):
            a.add_message(pa, 'chat', 'codex', str(i), 'tool', str(i)*300,
                          source='synthetic', position=i, timestamp='2020-01-01T00:00:00Z',
                          evidence={'call_id': 'same', 'tool_name': 'shell'})
        ops = SyncStore(a).pending(100)
        SyncStore(b).apply_batch([ops[0], *reversed(ops[1:])], '1')
        rows, cursor = [], None
        while True:
            page = b.read_conversation(pb, b.db.execute('SELECT id FROM sessions').fetchone()[0],
                                       cursor=cursor, max_chars=256)
            rows.extend(page['items'])
            cursor = page['next_cursor']
            if not cursor:
                break
        assert ''.join(r['text'] for r in rows) == '0'*300+'1'*300+'2'*300
        assert all(r['device_id'] == SyncIdentity(a).device_id and r['is_remote'] for r in rows)
        assert all(r['evidence']['call_id'] == 'same' for r in rows)
        assert b.project_for_path('/synthetic/windows/project')['project_id'] is None
        hit = b.search_context(pb, '1'*300)['items'][0]
        assert hit['device_id'] == SyncIdentity(a).device_id
        assert hit['session_id'] == rows[0]['session_id']


def test_late_old_history_uses_event_time_and_invalid_time_falls_back(tmp_path):
    with closing(HubStore(tmp_path/'hub.db')) as hub:
        pid = hub.create_project('P', [])
        new = hub.add_message(pid, 'new', 'codex', '1', 'user', 'sharedtoken',
                              source='synthetic', position=0, timestamp='2026-10-01T00:00:00Z')
        old = hub.add_message(pid, 'old', 'codex', '1', 'user', 'sharedtoken',
                              source='synthetic', position=0, timestamp='2020-01-01T00:00:00Z')
        assert [r['id'] for r in hub.search_context(pid, 'sharedtoken')['items']] == [new, old]
        hub.db.execute("UPDATE messages SET timestamp='invalid',collected_at='2019-01-01T00:00:00Z' WHERE id=?", (old,))
        hub.db.commit()
        hits = hub.search_context(pid, 'sharedtoken')['items']
        assert [r['id'] for r in hits] == [new, old]
        assert hits[1]['time_basis'] == 'collected_at'


def test_topic_recent_context_uses_event_time_with_stable_paging(tmp_path):
    with closing(HubStore(tmp_path/'hub.db')) as hub:
        pid = hub.create_project('P', [])
        topic = hub.create_topic(pid, 'T', [])
        new = hub.add_message(pid, 'new', 'codex', '1', 'user', 'N'*300, source='synthetic',
                              position=0, timestamp='2026-10-01T00:00:00Z')
        old = hub.add_message(pid, 'old', 'codex', '1', 'user', 'O'*300, source='synthetic',
                              position=0, timestamp='2020-01-01T00:00:00Z')
        hub.link_messages(pid, topic, [new, old])
        text, cursor = '', None
        while True:
            page = hub.get_topic_context(pid, topic, max_chars=256, cursor=cursor)
            text += ''.join(row['text'] for row in page['items'])
            cursor = page['next_cursor']
            if not cursor:
                break
        assert text == 'N'*300+'O'*300


def test_provenance_is_batched_for_conversation_and_search_pages(tmp_path):
    with closing(HubStore(tmp_path / 'hub.db')) as hub:
        project = hub.create_project('P', [])
        for index in range(30):
            hub.add_message(project, 'chat', 'codex', str(index), 'user', 'batchmarker synthetic',
                            source='synthetic', position=index)
        for label, read in (
            ('conversation', lambda: hub.read_conversation(project, 'codex:chat', limit=30)),
            ('search', lambda: hub.search_context(project, 'batchmarker', limit=30)),
        ):
            queries = []
            hub.db.set_trace_callback(queries.append)
            try:
                page = read()
            finally:
                hub.db.set_trace_callback(None)
            provenance_queries = [q for q in queries if q.startswith('SELECT') and 'FROM sync_messages' in q]
            print(f'{label}: source_mapping_queries={len(provenance_queries)}')
            assert len(page['items']) == 30
            assert len(provenance_queries) == 1
            assert all(not item['is_remote'] for item in page['items'])


def test_mixed_provenance_preserves_devices_time_fallback_and_evidence(tmp_path):
    with closing(HubStore(tmp_path / 'local' / 'hub.db')) as hub, \
            closing(HubStore(tmp_path / 'remote' / 'hub.db')) as remote:
        project = hub.create_project('P', [])
        first = hub.add_message(project, 'local', 'codex', 'first', 'user', 'mixedmarker local',
                                source='synthetic', position=0)
        hub.db.execute("UPDATE messages SET timestamp='invalid',collected_at='2019-01-01T00:00:00Z' WHERE id=?",
                       (first,))
        sync = SyncStore(hub)
        sync.identity.bind_project(project, 'global')
        second = hub.add_message(project, 'local', 'codex', 'second', 'tool', 'mixedmarker unknown time',
                                 source='synthetic', position=1, evidence={'call_id': 'local-call'})
        hub.db.execute("UPDATE messages SET timestamp='invalid',collected_at='invalid' WHERE id=?", (second,))
        remote_project = remote.create_project('P', [])
        outgoing = SyncStore(remote)
        outgoing.identity.bind_project(remote_project, 'global')
        remote.add_message(remote_project, 'remote', 'cursor', 'third', 'tool', 'mixedmarker remote',
                           source='synthetic', position=0, timestamp='2020-01-01T00:00:00Z',
                           evidence={'call_id': 'remote-call'})
        sync.apply_batch(outgoing.pending(100), '1')
        third = hub.db.execute('SELECT local_id FROM sync_messages WHERE device_id=?',
                               (outgoing.identity.device_id,)).fetchone()[0]
        topic = hub.create_topic(project, 'Mixed', [])
        hub.link_messages(project, topic, [first, second, third])
        expected = {
            first: (sync.identity.device_id, False, 'collected_at', '2019-01-01T00:00:00Z'),
            second: (sync.identity.device_id, False, 'unknown', ''),
            third: (outgoing.identity.device_id, True, 'timestamp', '2020-01-01T00:00:00Z'),
        }
        pages = [hub.search_context(project, 'mixedmarker'), hub.get_topic_context(project, topic)]
        for page in pages:
            assert {item['id'] for item in page['items']} == set(expected)
            for item in page['items']:
                assert (item['device_id'], item['is_remote'], item['time_basis'], item['event_at']) == expected[item['id']]
                if item['id'] == third:
                    assert item['evidence'] == {'call_id': 'remote-call'}
                if item['id'] == second:
                    assert item['evidence'] == {'call_id': 'local-call'}
        cursor, ids = None, []
        while True:
            page = hub.read_conversation(project, 'codex:local', cursor=cursor, limit=1)
            ids.extend(item['id'] for item in page['items'])
            cursor = page['next_cursor']
            if not cursor:
                break
        assert ids == [first, second]


def test_empty_provenance_batch_does_not_read_or_register_identity(tmp_path):
    with closing(HubStore(tmp_path / 'hub.db')) as hub:
        queries = []
        hub.db.set_trace_callback(queries.append)
        try:
            assert hub._provenance_batch([]) == []
        finally:
            hub.db.set_trace_callback(None)
        assert queries == []
        assert not (tmp_path / 'device.json').exists()


def test_existing_v6_store_bounds_conversation_read_by_project_and_session(tmp_path):
    from memory_hub.storage.migrations import SCHEMA_VERSION
    path = tmp_path / 'hub.db'
    with closing(HubStore(path)) as hub:
        project = hub.create_project('synthetic', [])
        message = hub.add_message(project, 'selected', 'codex', 'one', 'user', 'selected',
                                  source='synthetic', position=0)
        hub.add_message(project, 'other', 'codex', 'one', 'user', 'other session',
                        source='synthetic', position=0)
        hub.db.execute('DROP INDEX IF EXISTS messages_project_session_seq')
        hub.db.execute('DROP TABLE message_chunks')
        hub.db.execute('DROP TABLE device_names')
        hub.db.execute('PRAGMA user_version=6')
    for _ in range(2):
        with closing(HubStore(path)) as hub:
            assert hub.db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
            statements = []
            hub.db.set_trace_callback(statements.append)
            try:
                page = hub.read_conversation(project, 'codex:selected')
            finally:
                hub.db.set_trace_callback(None)
            assert [item['id'] for item in page['items']] == [message]
            query = next(sql for sql in statements if sql.startswith('SELECT m.*'))
            plan = [row[3] for row in hub.db.execute('EXPLAIN QUERY PLAN ' + query)]
            assert any('project_id=? AND session_id=?' in step for step in plan), plan
