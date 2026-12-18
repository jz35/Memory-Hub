import json
from contextlib import closing

import pytest

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def manager(store):
    import memory_hub.ingestion.discovery as module
    return module.DiscoveryManager(store)


def codex(path, cwd, text='新会话内容', sid=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {'type': 'session_meta', 'payload': {'id': sid or path.stem, 'cwd': str(cwd)}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                           'content': text}},
    ]
    path.write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in records), encoding='utf-8')


def test_claude_discovery_backfills_and_appends_without_duplicate_messages(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    root, workdir = tmp_path / 'projects', tmp_path / 'work'
    project = store.create_project('Work', [str(workdir)])
    store.create_project('Child', [str(workdir / 'child')])
    root.mkdir()
    transcript = root / 'cli.jsonl'

    def entry(role, ident, content, **extra):
        return {'type': role, 'sessionId': 'conversation', 'uuid': ident, 'cwd': str(workdir),
                'message': {'role': role, 'content': content}, **extra}

    def lines(records):
        return ''.join(json.dumps(record) + '\n' for record in records)

    transcript.write_text(lines([
        {'type': 'queue-operation', 'sessionId': 'conversation'},
        {'type': 'file-history-snapshot'},
        entry('user', 'u1', 'amber sparrow'),
        entry('assistant', 'a1', [
            {'type': 'text', 'text': 'Checking the file'},
            {'type': 'thinking', 'thinking': 'private thinking'},
            {'type': 'tool_use', 'id': 'call-1', 'name': 'Read', 'input': {'file_path': 'demo.txt'}},
        ]),
        entry('user', 't1', [{'type': 'tool_result', 'tool_use_id': 'call-1', 'content': 'read result'}]),
        entry('user', 'side', 'sidechain prompt', isSidechain=True),
        entry('user', 'meta', 'injected rule', isMeta=True),
        {**entry('user', 'foreign', 'child content'), 'cwd': str(workdir / 'child')},
        entry('assistant', 'a2', [{'type': 'text', 'text': 'Finished reading'}]),
    ]), encoding='utf-8')
    discovery = manager(store)
    source = discovery.register(project, 'claude', str(root))
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    assert store.status()['messages'] == 0
    discovery.backfill(source['id'])
    collector.scan_once()

    def conversation():
        return store.read_conversation(project, 'claude:conversation')['items']

    first = conversation()
    assert [row['role'] for row in first] == ['user', 'assistant', 'tool', 'tool', 'assistant']
    assert [row['text'] for row in first if row['role'] != 'tool'] == [
        'amber sparrow', 'Checking the file', 'Finished reading',
    ]
    assert first[2]['evidence']['call_id'] == first[3]['evidence']['call_id'] == 'call-1'
    assert store.search_context(project, 'sparrow')['items'][0]['id'] == first[0]['id']

    # A different client path can expose the same native session and records.
    resumed = root / 'desktop.jsonl'
    resumed.write_bytes(transcript.read_bytes())
    collector.scan_once()
    assert [row['id'] for row in conversation()] == [row['id'] for row in first]
    with resumed.open('a', encoding='utf-8') as stream:
        stream.write(lines([entry('user', 'u2', 'Continue'), entry('assistant', 'a3', 'Continued')]))
    (root / 'broken.jsonl').write_text('{bad record}\n', encoding='utf-8')
    collector.scan_once()
    collector.scan_once()
    final = conversation()
    assert [row['id'] for row in final[:5]] == [row['id'] for row in first]
    assert [row['text'] for row in final[5:]] == ['Continue', 'Continued']
    assert store.status()['messages'] == 7 and store.status()['unassigned'] == 0
    assert any(row['code'] == 'invalid_transcript' for row in store.status()['sources'] if 'code' in row)
    store.close()


def test_discovery_module_is_available():
    import importlib.util
    assert importlib.util.find_spec('memory_hub.ingestion.discovery') is not None


def test_claude_complete_invalid_lines_do_not_block_discovery_or_append(tmp_path):
    root, workspace = tmp_path / 'projects', tmp_path / 'workspace'
    root.mkdir()
    path = root / 'session.jsonl'
    bad = b'{bad record}\n'

    def entry(uid, text):
        return (json.dumps({
            'type': 'user', 'uuid': uid, 'sessionId': 'conversation', 'cwd': str(workspace),
            'message': {'role': 'user', 'content': text},
        }) + '\n').encode()

    first = entry('first', 'first successful message')
    second = entry('second', 'resumed successful message')
    path.write_bytes(bad + first + bad + second[:-1])
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project = store.create_project('Workspace', [str(workspace)])
        discovery = manager(store)
        discovery.register(project, 'claude', str(root), include_history=True)
        Collector(store, [], discovery=discovery).scan_once()
        assert store.status()['messages'] == 1
        with path.open('ab') as stream:
            stream.write(second[-1:])
        Collector(store, [], discovery=discovery).scan_once()
        Collector(store, [], discovery=discovery).scan_once()
        rows = store.read_conversation(project, 'claude:conversation')['items']
        assert [row['text'] for row in rows] == ['first successful message', 'resumed successful message']
        warning, = [row for row in store.status()['sources'] if row.get('code') == 'invalid_transcript']
        assert warning['skipped_count'] == 2
        assert warning['skipped_offsets'] == [0, len(bad + first)]


def test_new_sessions_are_discovered_but_baseline_is_not_imported(tmp_path):
    with_store = HubStore(tmp_path / 'hub.sqlite3')
    pid = with_store.create_project('A', [str(tmp_path / 'project')])
    root = tmp_path / 'sessions'
    codex(root / 'old.jsonl', tmp_path / 'project')
    discovery = manager(with_store)
    discovery.register(pid, 'codex', str(root))
    collector = Collector(with_store, [], discovery=discovery)
    collector.scan_once()
    assert with_store.status()['messages'] == 0
    codex(root / 'new.jsonl', tmp_path / 'project' / 'src')
    collector.scan_once()
    assert with_store.status()['messages'] == 1
    collector.scan_once()
    assert with_store.status()['messages'] == 1
    with_store.close()


def test_restart_history_backfill_and_manual_overlap_preserve_identity(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    root = tmp_path / 'sessions'
    root.mkdir()
    discovery = manager(store)
    rid = discovery.register(pid, 'codex', str(root))['id']
    codex(root / 'new.jsonl', tmp_path / 'project')
    discovery = manager(store)  # Restart after creation while service was stopped.
    Collector(store, [Source('codex', str(root / 'new.jsonl'), pid)], discovery=discovery).scan_once()
    assert store.status()['messages'] == 1
    codex(root / 'second.jsonl', tmp_path / 'project')
    Collector(store, [], discovery=discovery).scan_once()
    assert store.status()['messages'] == 2
    discovery.set_enabled(rid, False)
    codex(root / 'third.jsonl', tmp_path / 'project')
    Collector(store, [], discovery=discovery).scan_once()
    assert store.status()['messages'] == 2
    discovery.set_enabled(rid, True)
    Collector(store, [], discovery=discovery).scan_once()
    assert store.status()['messages'] == 3
    store.close()


def test_foreign_project_and_cwd_switch_never_enter_unassigned(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    project = tmp_path / 'project'
    pid = store.create_project('A', [str(project)])
    other = tmp_path / 'project-other'
    store.create_project('B', [str(other)])
    root = tmp_path / 'sessions'
    codex(root / 'foreign.jsonl', other, 'FOREIGN')
    codex(root / 'mine.jsonl', project, 'MINE')
    with (root / 'mine.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'type': 'turn_context', 'payload': {'cwd': str(other)}}) + '\n')
        stream.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                'content': 'SWITCHED_FOREIGN'}}) + '\n')
    discovery = manager(store)
    discovery.register(pid, 'codex', str(root), include_history=True)
    Collector(store, [], discovery=discovery).scan_once()
    assert [x['text'] for x in store.export(pid)['messages']] == ['MINE']
    assert store.status()['unassigned'] == 0
    assert store.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
    store.close()


def test_cursor_directory_and_partial_codex_metadata_retry(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    cursor = tmp_path / 'transcripts'
    cursor.mkdir()
    root = tmp_path / 'sessions'
    root.mkdir()
    discovery = manager(store)
    discovery.register(pid, 'cursor', str(cursor))
    discovery.register(pid, 'codex', str(root))
    (root / 'partial.jsonl').write_text('{"type":', encoding='utf-8')
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    assert store.status()['messages'] == 0
    codex(root / 'partial.jsonl', tmp_path / 'project')
    (cursor / 'new.txt').write_text('user:\nCursor新对话\nassistant:\n收到', encoding='utf-8')
    collector.scan_once()
    assert store.status()['messages'] == 3
    store.close()


def test_deleted_messages_stay_deleted_and_backfill_is_explicit(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    root = tmp_path / 'sessions'
    codex(root / 'old.jsonl', tmp_path / 'project')
    discovery = manager(store)
    rid = discovery.register(pid, 'codex', str(root))['id']
    discovery.backfill(rid)
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    mid = store.export(pid)['messages'][0]['id']
    store.delete_messages(pid, [mid])
    discovery.backfill(rid)
    collector.scan_once()
    assert store.status()['messages'] == 0
    store.close()


def test_discovery_batches_eventually_examine_all_files(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    root = tmp_path / 'sessions'
    for i in range(7):
        codex(root / f'{i}.jsonl', tmp_path / 'project', sid=str(i))
    discovery = manager(store)
    discovery.batch_size = 2
    discovery.register(pid, 'codex', str(root), include_history=True)
    collector = Collector(store, [], discovery=discovery)
    for _ in range(8):
        collector.scan_once()
    assert store.status()['messages'] == 7
    store.close()


def test_multiple_projects_share_codex_root_without_mixing_messages(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    a, b = tmp_path / 'a', tmp_path / 'b'
    pa = store.create_project('A', [str(a)])
    pb = store.create_project('B', [str(b)])
    root = tmp_path / 'sessions'
    codex(root / 'a.jsonl', a, 'ONLY_A')
    codex(root / 'b.jsonl', b, 'ONLY_B')
    discovery = manager(store)
    discovery.register(pa, 'codex', str(root), include_history=True)
    discovery.register(pb, 'codex', str(root), include_history=True)
    Collector(store, [], discovery=discovery).scan_once()
    assert [m['text'] for m in store.export(pa)['messages']] == ['ONLY_A']
    assert [m['text'] for m in store.export(pb)['messages']] == ['ONLY_B']
    store.close()


def test_enabled_projects_share_mixed_cwd_file_without_checkpoint_suppression(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    a, b = tmp_path / 'a', tmp_path / 'b'
    pa = store.create_project('A', [str(a)])
    pb = store.create_project('B', [str(b)])
    root = tmp_path / 'sessions'
    codex(root / 'mixed.jsonl', a, 'ONLY_A')
    with (root / 'mixed.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'type':'turn_context','payload':{'cwd':str(b)}})+'\n')
        stream.write(json.dumps({'type':'response_item','payload':{
            'type':'message','role':'user','content':'ONLY_B'}})+'\n')
    discovery = manager(store)
    discovery.register(pa, 'codex', str(root), include_history=True)
    discovery.register(pb, 'codex', str(root), include_history=True)
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    collector.scan_once()
    assert [m['text'] for m in store.export(pa)['messages']] == ['ONLY_A']
    assert [m['text'] for m in store.export(pb)['messages']] == ['ONLY_B']
    store.close()


def test_discovery_captures_sessions_from_both_mapped_directories(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    main, extra = tmp_path / 'main', tmp_path / 'extra'
    project = store.create_project('Two roots', [str(main)])
    store.map_path(project, str(extra))
    root = tmp_path / 'sessions'
    codex(root / 'main.jsonl', main / 'src', 'main dialogue')
    codex(root / 'extra.jsonl', extra / 'src', 'extra dialogue')
    discovery = manager(store)
    discovery.register(project, 'codex', str(root), include_history=True)
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    collector.scan_once()
    assert {row['text'] for row in store.export(project)['messages']} == {'main dialogue', 'extra dialogue'}
    assert store.status()['messages'] == 2
    assert store.status()['unassigned'] == 0
    store.close()


def test_discovery_status_distinguishes_matching_files_from_captured_messages(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    workspace = tmp_path / 'workspace'
    project = store.create_project('Status', [str(workspace)])
    root = tmp_path / 'sessions'
    root.mkdir()
    discovery = manager(store)
    discovery.register(project, 'codex', str(root))
    path = root / 'waiting.jsonl'
    path.write_text(json.dumps({'type': 'session_meta', 'payload': {
        'id': 'waiting', 'cwd': str(workspace),
    }}) + '\n', encoding='utf-8')
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()
    status, = discovery.status()
    assert status['counts']['accepted'] == 1 and status['has_messages'] is False
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': 'captured dialogue',
        }}) + '\n')
    collector.scan_once()
    assert discovery.status()[0]['has_messages'] is True
    store.close()


def test_missing_file_and_directory_recover_without_accepting_replacement(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    workspace = tmp_path / 'workspace'
    project = store.create_project('Missing sources', [str(workspace)])
    root = tmp_path / 'sessions'
    transcript = root / 'existing.jsonl'
    codex(transcript, workspace, 'original message')
    discovery = manager(store)
    discovery.register(project, 'codex', str(root), include_history=True)
    collector = Collector(store, [], discovery=discovery)
    collector.scan_once()

    held = tmp_path / 'existing.jsonl'
    transcript.rename(held)
    codex(root / 'other.jsonl', workspace, 'other live source')
    collector.scan_once()
    missing, = [row for row in store.status()['sources'] if row.get('code') == 'file_missing']
    assert missing['path'] == str(transcript) and missing['project_ids'] == [project]
    assert store.status()['messages'] == 2
    held.rename(transcript)
    collector.scan_once()
    assert all(row.get('code') != 'file_missing' for row in store.status()['sources'])

    original = tmp_path / 'original'
    root.rename(original)
    collector.scan_once()
    issue, = [row for row in store.status()['sources'] if row.get('code') == 'source_missing']
    assert issue['path'] == str(root)
    root.mkdir()
    codex(root / 'replacement.jsonl', workspace, 'replacement must not be read')
    collector.scan_once()
    assert any(row.get('code') == 'directory_replaced' for row in store.status()['sources'])
    assert store.status()['messages'] == 2
    with pytest.raises(ValueError, match='已被替换'):
        discovery.register(project, 'codex', str(root))
    root.rename(tmp_path / 'replacement')
    original.rename(root)
    codex(root / 'fresh.jsonl', workspace, 'fresh after recovery')
    collector.scan_once()
    assert store.status()['messages'] == 3
    assert all(row.get('code') not in ('source_missing', 'directory_replaced') for row in store.status()['sources'])

    root.rename(original)
    (tmp_path / 'replacement').rename(root)
    discovery.register(project, 'codex', str(root), confirm_identity=True)
    collector.scan_once()
    assert store.status()['messages'] == 3
    codex(root / 'confirmed.jsonl', workspace, 'fresh after confirmation')
    collector.scan_once()
    assert store.status()['messages'] == 4
    store.close()


def test_shared_replaced_root_requires_each_project_to_confirm(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    first, second = tmp_path / 'first', tmp_path / 'second'
    alpha = store.create_project('Alpha', [str(first)])
    beta = store.create_project('Beta', [str(second)])
    root = tmp_path / 'sessions'
    root.mkdir()
    discovery = manager(store)
    for project in (alpha, beta):
        discovery.register(project, 'codex', str(root))
    root.rename(tmp_path / 'original')
    root.mkdir()
    discovery.register(alpha, 'codex', str(root), confirm_identity=True)

    transcript = root / 'mixed.jsonl'
    codex(transcript, first, 'alpha message')
    with transcript.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'type': 'turn_context', 'payload': {'cwd': str(second)}}) + '\n')
        stream.write(json.dumps({'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': 'beta cannot use unconfirmed source',
        }}) + '\n')
    Collector(store, [], discovery=discovery).scan_once()
    assert [row['text'] for row in store.export(alpha)['messages']] == ['alpha message']
    assert store.export(beta)['messages'] == []
    store.close()


def test_codex_discovery_keeps_paused_child_sessions_out_of_parent(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    parent_dir = tmp_path / 'repo'
    child_dir = parent_dir / 'child'
    parent = store.create_project('Parent', [str(parent_dir)])
    child = store.create_project('Child', [str(child_dir)])
    root = tmp_path / 'sessions'
    root.mkdir()
    discovery = manager(store)
    discovery.register(parent, 'codex', str(root))
    discovery.register(child, 'codex', str(root))
    collector = Collector(store, [], discovery=discovery)

    store.pause(child)
    assert store.resolve_project(str(child_dir), include_paused=True) == child
    codex(root / 'parent.jsonl', parent_dir, 'parent dialogue')
    codex(root / 'child-paused.jsonl', child_dir / 'src', 'child dialogue during pause')
    collector.scan_once()
    assert [m['text'] for m in store.export(parent)['messages']] == ['parent dialogue']
    assert store.status()['messages'] == 1
    assert store.status()['unassigned'] == 0

    store.pause(child, False)
    codex(root / 'child-resumed.jsonl', child_dir, 'child dialogue after resume')
    collector.scan_once()
    assert [m['text'] for m in store.export(parent)['messages']] == ['parent dialogue']
    assert 'child dialogue after resume' in [m['text'] for m in store.export(child)['messages']]
    store.close()


def test_cursor_transcript_root_cannot_be_claimed_by_two_projects(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    a = store.create_project('A', [])
    b = store.create_project('B', [])
    root = tmp_path / 'transcripts'
    root.mkdir()
    discovery = manager(store)
    discovery.register(a, 'cursor', str(root))
    with pytest.raises(ValueError, match='another project'):
        discovery.register(b, 'cursor', str(root))
    store.close()


def test_outside_symlink_is_not_captured(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    root = tmp_path / 'sessions'
    root.mkdir()
    outside = tmp_path / 'outside'
    codex(outside / 'secret.jsonl', tmp_path / 'project', 'SECRET')
    try:
        (root / 'escape').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('OS does not allow test symlink creation')
    discovery = manager(store)
    discovery.register(pid, 'codex', str(root), include_history=True)
    Collector(store, [], discovery=discovery).scan_once()
    assert store.status()['messages'] == 0
    store.close()


def test_discovery_boundary_is_rechecked_by_collector(tmp_path):
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    allowed = tmp_path / 'allowed'
    allowed.mkdir()
    outside = tmp_path / 'outside.jsonl'
    codex(outside, tmp_path / 'project', 'OUTSIDE')
    identity = f'{allowed.stat().st_dev}:{allowed.stat().st_ino}'
    source = Source('codex', str(outside), pid, authorized_root=str(allowed), root_identity=identity)
    Collector(store, [source]).scan_once()
    assert store.status()['messages'] == 0
    store.close()


def test_windows_junction_retarget_between_discovery_and_collection(tmp_path):
    import os
    import subprocess
    if os.name != 'nt':
        pytest.skip('Windows junction-specific check')
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('A', [str(tmp_path / 'project')])
    root = tmp_path / 'sessions'
    codex(root / 'child/new.jsonl', tmp_path / 'project', 'INSIDE')
    outside = tmp_path / 'outside'
    codex(outside / 'new.jsonl', tmp_path / 'project', 'OUTSIDE')
    discovery = manager(store)
    discovery.register(pid, 'codex', str(root), include_history=True)
    sources = discovery.sources()
    (root / 'child').rename(root / 'saved')
    def quoted(path):
        return "'" + str(path).replace("'", "''") + "'"
    command = f"New-Item -ItemType Junction -Path {quoted(root / 'child')} -Target {quoted(outside)} | Out-Null"
    subprocess.run(['powershell', '-NoProfile', '-Command', command], check=True, capture_output=True)
    Collector(store, sources).scan_once()
    assert store.status()['messages'] == 0
    store.close()


def test_v1_upgrade_creates_consistent_backup_and_preserves_records(tmp_path):
    import sqlite3
    from memory_hub.storage.migrations import SCHEMA_VERSION
    path = tmp_path / 'hub.sqlite3'
    store = HubStore(path)
    pid = store.create_project('legacy', [])
    store.add_message(pid, 'old', 'codex', 'm', 'user', 'legacy text', source='fixture', position=0)
    for table in ('message_chunks', 'device_names', 'sync_parked', 'sync_client_state', 'sync_project_state', 'sync_upload_state',
                  'sync_download_state', 'sync_download_chunks'):
        store.db.execute(f'DROP TABLE {table}')
    for index in ('sync_outbox_entity', 'sync_outbox_project'):
        store.db.execute(f'DROP INDEX {index}')
    store.db.executescript('DROP TABLE discovery_files; DROP TABLE discovery_roots; PRAGMA user_version=1;')
    store.close()
    upgraded = HubStore(path)
    assert upgraded.export(pid)['messages'][0]['text'] == 'legacy text'
    assert upgraded.db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    backups = list(tmp_path.glob('pre-v02-*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute('PRAGMA user_version').fetchone()[0] == 1
        assert backup.execute('SELECT text FROM messages').fetchone()[0] == 'legacy text'
    upgraded.close()


def test_scout_priority_rechecks_owner_and_preserves_baselines(tmp_path):
    root = tmp_path / 'logs'
    target = tmp_path / 'target'
    other = tmp_path / 'other'
    path = root / 'z.jsonl'
    codex(root / 'a.jsonl', other)
    codex(path, target)
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        pid = store.create_project('Target', [str(target)])
        second = store.create_project('Other', [str(other)])
        discovery = manager(store)
        discovery.batch_size = 1
        discovery.register(pid, 'codex', str(root), True)
        registration = discovery.register(second, 'codex', str(root), False)
        store.db.execute("INSERT INTO scout_seen VALUES(?,?)", ('codex:' + str(path), str(target)))
        sources = discovery.sources()
        assert len(sources) == 1 and sources[0].project_id == pid
        assert store.db.execute("SELECT count(*) FROM discovery_files WHERE status='baseline'").fetchone()[0] == 2
        codex(path, other, text='changed owner and size')
        discovery.backfill(registration['id'])
        discovery.batch_size = 10
        assert {source.project_id for source in discovery.sources()} == {second}


@pytest.mark.asyncio
async def test_changing_watch_roots_keeps_collection_running(tmp_path):
    import asyncio

    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project = store.create_project('Workspace', [str(tmp_path)])
        first, second = tmp_path / 'first', tmp_path / 'second'
        first.mkdir()
        second.mkdir()
        discovery = manager(store)
        discovery.register(project, 'codex', str(first))
        collector = Collector(store, [], discovery=discovery)
        task = asyncio.create_task(collector.run())
        try:
            await asyncio.sleep(1.5)
            discovery.register(project, 'codex', str(second))
            await asyncio.sleep(2)
            codex(second / 'after.jsonl', tmp_path, 'after switching roots')
            await collector._scan()
            assert not collector.stop.is_set()
            assert [m['text'] for m in store.export(project)['messages']] == ['after switching roots']
        finally:
            collector.stop.set()
            await asyncio.wait_for(task, timeout=10)
