from contextlib import closing
import json

import pytest

from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.custom_sources import enable_agent_source, preview_agent_source
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.retrieval.web_queries import conversations
from memory_hub.storage.store import HubStore


def config(root, project, routing='cwd'):
    fields = {'session_id': 'session', 'message_id': 'id', 'role': 'message.role', 'text': 'message.content'}
    if routing == 'cwd':
        fields['cwd'] = 'cwd'
    return {'version': 1, 'name': 'Example Agent', 'project_path': str(project),
            'source': {'format': 'jsonl', 'root': str(root), 'routing': routing},
            'fields': fields, 'roles': {'human': 'user', 'assistant': 'assistant'},
            'visible_when': {'field': 'metadata.visible', 'equals': True}}


def row(key, text, *, cwd=None, visible=True, role='human', **values):
    if cwd is not None:
        values['cwd'] = str(cwd)
    return json.dumps({'session': 'A', 'id': key, 'message': {'role': role, 'content': text},
                       'metadata': {'visible': visible}, **values}) + '\n'


def register(discovery, project, spec, **kwargs):
    result = preview_agent_source(discovery, project, spec)
    return enable_agent_source(discovery, project, spec, result['preview_token'], **kwargs)


def bodies(store, project):
    return [item['text'] for item in store.export(project)['messages']]


def test_shared_custom_root_filters_each_record_and_checkpoints_each_project(tmp_path):
    source = tmp_path / 'logs'
    source.mkdir()
    a, b = tmp_path / 'project-a', tmp_path / 'project-b'
    log = source / 'custom.jsonl'
    log.write_text(row('1', 'visible A', cwd=a) + row('2', 'missing cwd') + row('3', 'visible B', cwd=b)
                   + row('4', 'hidden A', cwd=a, visible=False) + row('5', 'reasoning', cwd=a, channel='analysis')
                   + row('6', 'relative', cwd='worktree') + '{malformed}\n', encoding='utf-8')
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        pa, pb = store.create_project('A', [str(a)]), store.create_project('B', [str(b)])
        discovery = DiscoveryManager(store)
        a_spec, b_spec = config(source, a), config(source, b)
        p = preview_agent_source(discovery, pa, a_spec)
        assert p['matched_messages'] == 1
        assert 'visible A' not in json.dumps(p)
        ra = enable_agent_source(discovery, pa, a_spec, p['preview_token'])
        assert enable_agent_source(discovery, pa, a_spec, p['preview_token']) == ra
        collector = Collector(store, [], discovery=discovery)
        collector.scan_once()
        assert bodies(store, pa) == []
        discovery.backfill(ra['id'])
        collector.scan_once()
        assert bodies(store, pa) == ['visible A']
        assert bodies(store, pb) == []
        rb = register(discovery, pb, b_spec)
        discovery.backfill(rb['id'])
        collector.scan_once()
        assert bodies(store, pb) == ['visible B']
        assert bodies(store, pa) == ['visible A']
        assert store.status()['unassigned'] == 0
        assert conversations(store, {'project_id': pa, 'tool': ra['tool']})['items'][0]['tool'] == ra['tool']
        with pytest.raises(ValueError, match='unsupported tool'):
            conversations(store, {'project_id': pb, 'tool': ra['tool']})

        with log.open('a', encoding='utf-8') as stream:
            stream.write(row('7', 'new A', cwd=a))
        collector.scan_once()
        assert bodies(store, pa) == ['visible A', 'new A']
        log.write_text(row('8', 'rewritten A', cwd=a), encoding='utf-8')
        collector.scan_once()
        assert bodies(store, pa) == ['visible A', 'new A']
        assert any(item['status'] == 'quarantined' for item in store.status()['sources'])


def test_dedicated_root_requires_confirmation_and_cannot_overlap(tmp_path):
    source = tmp_path / 'logs'
    source.mkdir()
    a, b = tmp_path / 'project-a', tmp_path / 'project-b'
    (source / 'custom.jsonl').write_text(row('1', 'allowed') + row('2', 'foreign', cwd=b), encoding='utf-8')
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        pa, pb = store.create_project('A', [str(a)]), store.create_project('B', [str(b)])
        discovery = DiscoveryManager(store)
        payload = config(source, a, 'dedicated_root')
        p = preview_agent_source(discovery, pa, payload)
        with pytest.raises(ValueError, match='确认'):
            enable_agent_source(discovery, pa, payload, p['preview_token'])
        result = enable_agent_source(discovery, pa, payload, p['preview_token'], confirm_dedicated=True)
        with pytest.raises(ValueError, match='重叠'):
            preview_agent_source(discovery, pb, config(source, b))
        discovery.backfill(result['id'])
        Collector(store, [], discovery=discovery).scan_once()
        assert bodies(store, pa) == ['allowed']
        assert bodies(store, pb) == []


def test_custom_preview_rejects_changed_directory_and_mapping(tmp_path):
    source = tmp_path / 'logs'
    source.mkdir()
    project = tmp_path / 'project'
    (source / 'custom.jsonl').write_text(row('1', 'allowed', cwd=project), encoding='utf-8')
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        pid = store.create_project('P', [str(project)])
        discovery = DiscoveryManager(store)
        payload = config(source, project)
        preview = preview_agent_source(discovery, pid, payload)
        changed = {**payload, 'roles': {'human': 'assistant'}}
        with pytest.raises(ValueError, match='重新预览'):
            enable_agent_source(discovery, pid, changed, preview['preview_token'])
        source.rename(tmp_path / 'old-logs')
        source.mkdir()
        (source / 'custom.jsonl').write_text(row('1', 'allowed', cwd=project), encoding='utf-8')
        with pytest.raises(ValueError, match='重新预览'):
            enable_agent_source(discovery, pid, payload, preview['preview_token'])


def test_custom_conversations_remain_local_through_sync_deletion_and_restore(tmp_path):
    source = tmp_path / 'logs'
    source.mkdir()
    project = tmp_path / 'project'
    (source / 'custom.jsonl').write_text(row('1', 'unique token', cwd=project), encoding='utf-8')
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        pid = store.create_project('P', [str(project)])
        store.sync_store.identity.bind_project(pid, 'global-project')
        discovery = DiscoveryManager(store)
        registered = register(discovery, pid, config(source, project))
        discovery.backfill(registered['id'])
        Collector(store, [], discovery=discovery).scan_once()
        [entry] = store.export(pid)['messages']
        store.archives.set(pid, True, session_id=entry['session_id'])
        store.delete_messages(pid, [entry['id']])
        store.sync_store.migrate_exclusions(pid)
        store.sync_store.republish()
        assert store.sync_store.pending(100) == []
