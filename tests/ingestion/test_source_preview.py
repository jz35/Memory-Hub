from contextlib import closing
import json
from pathlib import Path

import pytest

from memory_hub.config import HubConfig
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.retrieval.labels import cursor_slug
from memory_hub.storage.store import HubStore


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    config = HubConfig.initialize(tmp_path / 'hub')
    config.codex_sessions = str(tmp_path / 'codex')
    config.cursor_projects = str(tmp_path / 'cursor')
    with closing(HubStore(config.db_path)) as store:
        yield config, DiscoveryManager(store)


def transcripts(config, workspace, *, name=None):
    root = config.cursor_root / (name or cursor_slug(str(workspace))) / 'agent-transcripts'
    root.mkdir(parents=True)
    return root


def preview(library, workspace):
    from memory_hub.ingestion.source_preview import preview_sources

    config, discovery = library
    return preview_sources(discovery, config, str(workspace))


def test_unique_exact_match_preselects_configured_roots_without_reading_sessions(library, tmp_path, monkeypatch):
    config, discovery = library
    workspace = tmp_path / 'workspace' / '项目'
    workspace.mkdir(parents=True)
    config.codex_root.mkdir()
    source = transcripts(config, workspace)
    (source / 'session.jsonl').write_text('unrelated private log', encoding='utf-8')
    real_open = Path.open

    def guard(path, *args, **kwargs):
        assert path.suffix not in ('.jsonl', '.txt'), 'preview must not read session contents'
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guard)
    result = preview(library, workspace)
    assert Path(result['project_path']) == workspace
    codex, cursor = [row for row in result['sources'] if row['tool'] != 'claude']
    assert codex['tool'] == 'codex' and codex['match'] == 'configured' and codex['preselected']
    assert Path(codex['source_path']) == config.codex_root
    assert cursor['tool'] == 'cursor' and cursor['match'] == 'exact' and cursor['preselected']
    assert Path(cursor['workspace_path']) == workspace
    assert Path(cursor['source_path']) == source
    assert discovery.status() == []
    assert discovery.store.list_projects() == []


def test_parent_child_candidates_show_actual_directories_and_clear_preselection(library, tmp_path):
    config, _ = library
    parent = tmp_path / 'org'
    workspace = parent / 'app'
    child = workspace / 'parts'
    sibling = parent / 'app-other'
    child.mkdir(parents=True)
    sibling.mkdir()
    paths = {relation: (directory, transcripts(config, directory))
             for relation, directory in [('exact', workspace), ('parent', parent), ('child', child)]}
    transcripts(config, sibling)
    matches = {row['match']: row for row in preview(library, workspace)['sources'] if row['tool'] == 'cursor'}
    assert set(matches) == set(paths)
    for relation, (directory, source) in paths.items():
        assert Path(matches[relation]['workspace_path']) == directory
        assert Path(matches[relation]['source_path']) == source
        assert matches[relation]['selectable']
        assert not matches[relation]['preselected']


def test_colliding_cursor_folder_name_is_visible_without_guessed_workspace(library, tmp_path):
    config, _ = library
    flat = tmp_path / 'app-tools'
    nested = tmp_path / 'app' / 'tools'
    flat.mkdir()
    nested.mkdir(parents=True)
    source = transcripts(config, flat)
    for workspace in (flat, nested):
        rows = [row for row in preview(library, workspace)['sources'] if row['tool'] == 'cursor']
        assert len(rows) == 1
        assert rows[0]['match'] == 'unknown' and rows[0]['workspace_path'] is None
        assert not rows[0]['selectable'] and not rows[0]['preselected']
        assert Path(rows[0]['source_path']) == source


def test_occupied_cursor_source_stays_visible_and_cannot_be_preselected(library, tmp_path):
    config, discovery = library
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    source = transcripts(config, workspace)
    owner = discovery.store.create_project('Existing owner', [str(tmp_path / 'other')])
    discovery.register(owner, 'cursor', str(source.parent))
    cursor, = [row for row in preview(library, workspace)['sources'] if row['tool'] == 'cursor']
    assert cursor['claimed_by'] == {'id': owner, 'name': 'Existing owner'}
    assert cursor['match'] == 'exact' and not cursor['selectable'] and not cursor['preselected']

    discovery.store.map_path(owner, str(workspace))
    own_source, = [row for row in preview(library, workspace)['sources'] if row['tool'] == 'cursor']
    assert own_source['claimed_by'] is None
    assert own_source['selectable'] and own_source['preselected']


def test_missing_sources_are_reported_without_default_selection(library, tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    assert {row['tool'] for row in preview(library, workspace)['sources']} == {'codex', 'claude'}
    assert all(not row['exists'] and not row['selectable'] and not row['preselected']
               for row in preview(library, workspace)['sources'])


def test_claude_preview_uses_cwd_evidence_and_keeps_ambiguous_selection_manual(library, tmp_path, monkeypatch):
    config, discovery = library
    workspace = tmp_path / 'org' / 'project'
    child = workspace / 'child'
    child.mkdir(parents=True)
    root = config.claude_root / 'folder-with-no-project-name'
    root.mkdir(parents=True)

    def record(name, cwd):
        rows = [{'type': 'queue-operation'}, {'type': 'user', 'uuid': name, 'sessionId': name, 'cwd': str(cwd),
                 'message': {'role': 'user', 'content': 'private body marker'}}]
        (root / f'{name}.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def claude():
        item, = [row for row in preview(library, workspace)['sources'] if row['tool'] == 'claude']
        assert 'private body marker' not in json.dumps(item)
        assert discovery.status() == []
        assert Path(item['source_path']) == config.claude_root
        return item

    record('outside', tmp_path / 'unrelated')
    assert claude()['selectable'] and not claude()['preselected']
    record('exact', workspace)
    assert claude()['match'] == 'exact' and claude()['preselected']
    from memory_hub.ingestion import source_preview
    with monkeypatch.context() as limited:
        limited.setattr(source_preview, '_CLAUDE_PREVIEW_FILES', 1)
        assert claude()['preview_limited'] and not claude()['preselected']
    record('parent', workspace.parent)
    record('child', child)
    item = claude()
    assert item['match'] == 'ambiguous' and item['selectable'] and not item['preselected']
    assert [(entry['match'], Path(entry['path'])) for entry in item['matched_workspaces']] == [
        ('exact', workspace), ('parent', workspace.parent), ('child', child),
    ]
