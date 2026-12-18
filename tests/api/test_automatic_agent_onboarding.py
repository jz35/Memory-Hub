from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from memory_hub.ingestion import project_onboarding as onboarding
from memory_hub.ingestion.collector import Collector
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.retrieval.labels import cursor_slug
from memory_hub.storage.store import HubStore


def _auto(discovery, config, project_id, tools=None):
    response = onboarding.auto_onboard_project(discovery, config, project_id, tools)
    assert response['project_id'] == project_id
    return {source['tool']: source for source in response['sources']}


def _config(root):
    return SimpleNamespace(
        codex_root=root / 'codex',
        cursor_root=root / 'cursor',
        claude_root=root / 'claude',
    )


def _codex(path, cwd, text):
    records = [
        {'type': 'session_meta', 'payload': {'id': path.stem, 'cwd': str(cwd)}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': text}},
    ]
    path.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')


def test_empty_agent_roots_keep_the_new_project_available(tmp_path):
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(tmp_path)])
        discovery = DiscoveryManager(store)
        result = _auto(discovery, _config(tmp_path), project_id)
        assert {tool: row['status'] for tool, row in result.items()} == {
            'codex': 'not_found', 'cursor': 'not_found', 'claude': 'not_found',
        }
        assert store.projects.require(project_id)
        assert not discovery.status()


def test_auto_registration_keeps_history_opt_in_and_respects_project_boundaries(tmp_path):
    config = _config(tmp_path)
    config.codex_root.mkdir()
    config.claude_root.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    other = workspace / 'separate'
    other.mkdir()
    _codex(config.codex_root / 'old.jsonl', workspace, 'existing history')

    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(workspace)])
        store.create_project('Separate', [str(other)])
        discovery = DiscoveryManager(store)
        first = _auto(discovery, config, project_id)
        assert first['codex']['status'] == first['claude']['status'] == 'enabled'
        assert not first['claude']['has_messages']
        root_id = first['codex']['discovery_id']
        collector = Collector(store, [], discovery=discovery)
        collector.scan_once()
        assert not store.export(project_id)['messages']

        _codex(config.codex_root / 'new.jsonl', workspace, 'project conversation')
        _codex(config.codex_root / 'foreign.jsonl', other, 'foreign conversation')
        collector.scan_once()
        assert [row['text'] for row in store.export(project_id)['messages']] == ['project conversation']
        assert store.status()['unassigned'] == 0

        discovery.set_enabled(root_id, False)
        retried = _auto(discovery, config, project_id, ['codex', 'codex'])
        assert tuple(retried) == ('codex',)
        assert retried['codex']['status'] == 'paused'
        assert retried['codex']['discovery_id'] == root_id
        assert len(discovery.status()) == 2

        discovery.set_enabled(root_id, True)
        discovery.backfill(root_id)
        collector.scan_once()
        assert {row['text'] for row in store.export(project_id)['messages']} == {
            'existing history', 'project conversation',
        }


def test_cursor_requires_an_exact_unambiguous_unclaimed_directory(tmp_path):
    config = _config(tmp_path)
    workspace = tmp_path / 'workspace'
    child = workspace / 'child'
    child.mkdir(parents=True)
    exact_root = config.cursor_root / cursor_slug(str(workspace)) / 'agent-transcripts'
    child_root = config.cursor_root / cursor_slug(str(child)) / 'agent-transcripts'
    child_root.mkdir(parents=True)
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(workspace)])
        discovery = DiscoveryManager(store)
        assert _auto(discovery, config, project_id, ['cursor'])['cursor']['status'] == 'needs_confirmation'
        exact_root.mkdir(parents=True)
        assert _auto(discovery, config, project_id, ['cursor'])['cursor']['status'] == 'needs_confirmation'
        assert not discovery.status()
        child_root.rmdir()
        owner = store.create_project('Another project', [str(tmp_path / 'elsewhere')])
        claimed = discovery.register(owner, 'cursor', str(exact_root))
        assert _auto(discovery, config, project_id, ['cursor'])['cursor']['status'] == 'needs_confirmation'
        assert [row['id'] for row in discovery.status()] == [claimed['id']]
        with store.transaction():
            store.db.execute('DELETE FROM discovery_roots WHERE id=?', (claimed['id'],))
        assert _auto(discovery, config, project_id, ['cursor'])['cursor']['status'] == 'enabled'


def test_automatic_sources_report_an_individual_probe_failure(tmp_path, monkeypatch):
    config = _config(tmp_path)
    config.codex_root.mkdir()
    config.claude_root.mkdir()
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(tmp_path)])
        discovery = DiscoveryManager(store)
        files = discovery.files

        def failed_codex(root, tool):
            if tool == 'codex':
                raise PermissionError('config-defined root unavailable')
            return files(root, tool)

        monkeypatch.setattr(discovery, 'files', failed_codex)
        result = _auto(discovery, config, project_id)
        assert result['codex']['status'] == 'failed'
        assert result['claude']['status'] == 'enabled'
        with pytest.raises(ValueError):
            onboarding.auto_onboard_project(discovery, config, project_id, ['custom'])


def test_large_auto_source_requires_manual_confirmation_without_partial_registration(tmp_path, monkeypatch):
    config = _config(tmp_path)
    config.codex_root.mkdir()
    for index in range(3):
        _codex(config.codex_root / f'{index}.jsonl', tmp_path, 'existing content')
    monkeypatch.setattr(onboarding, '_AUTO_BASELINE_FILE_LIMIT', 2)

    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(tmp_path)])
        discovery = DiscoveryManager(store)
        result = _auto(discovery, config, project_id, ['codex'])['codex']
        assert result['status'] == 'needs_confirmation'
        assert not discovery.status()


def test_replaced_directory_is_not_registered_after_automatic_inventory(tmp_path, monkeypatch):
    config = _config(tmp_path)
    config.codex_root.mkdir()
    _codex(config.codex_root / 'old.jsonl', tmp_path, 'old content')
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(tmp_path)])
        discovery = DiscoveryManager(store)
        files = discovery.files

        def replace_root(root, tool):
            paths = list(files(root, tool))
            root.rename(tmp_path / 'previous-codex')
            root.mkdir()
            yield from paths

        monkeypatch.setattr(discovery, 'files', replace_root)
        result = _auto(discovery, config, project_id, ['codex'])['codex']
        assert result['status'] == 'failed'
        assert not discovery.status()


def test_relative_cwd_does_not_match_the_service_working_directory(tmp_path, monkeypatch):
    config = _config(tmp_path)
    config.codex_root.mkdir()
    config.claude_root.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project_id = store.create_project('Workspace', [str(workspace)])
        discovery = DiscoveryManager(store)
        _auto(discovery, config, project_id, ['codex', 'claude'])

        _codex(config.codex_root / 'relative.jsonl', '.', 'should not match')
        claude = {'cwd': '.', 'type': 'user', 'sessionId': 'relative', 'uuid': 'one',
                  'message': {'role': 'user', 'content': 'should not match'}}
        (config.claude_root / 'relative.jsonl').write_text(json.dumps(claude) + '\n', encoding='utf-8')
        Collector(store, [], discovery=discovery).scan_once()
        assert not store.export(project_id)['messages']
        assert store.status()['unassigned'] == 0


@pytest.mark.parametrize('include_history', [True, False])
def test_auto_project_uses_history_setting_for_new_claude_root(tmp_path, include_history):
    config = _config(tmp_path)
    config.auto_roots = [str(tmp_path)]
    config.auto_history = include_history
    config.claude_root.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (config.claude_root / 'old.jsonl').write_text(json.dumps({
        'type': 'user', 'sessionId': 'history', 'uuid': 'first', 'cwd': str(workspace),
        'message': {'role': 'user', 'content': 'old conversation'},
    }) + '\n', encoding='utf-8')
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project = store.create_project('Workspace', [str(workspace)])
        store.db.execute('INSERT INTO auto_projects VALUES(?,?,0)', (project, str(workspace)))
        discovery = DiscoveryManager(store)
        _auto(discovery, config, project, ['claude'])
        collector = Collector(store, [], discovery=discovery)
        collector.scan_once()
        collector.scan_once()
        assert len(store.export(project)['messages']) == int(include_history)
