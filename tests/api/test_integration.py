import importlib.util
import json

import pytest

from memory_hub.config import HubConfig
from memory_hub.storage.store import HubStore


def test_integration_module_is_available():
    assert importlib.util.find_spec('memory_hub.integrations.clients') is not None


def setup(tmp_path):
    from memory_hub.integrations.clients import IntegrationManager
    config = HubConfig.initialize(tmp_path / 'hub')
    store = HubStore(config.db_path)
    project = tmp_path / 'project'
    project.mkdir()
    pid = store.create_project('接续项目', [str(project)])
    return IntegrationManager(config, store), project, pid, store


@pytest.mark.parametrize('tool', ['cursor', 'codex'])
def test_preview_apply_idempotence_and_restore_preserve_other_configuration(tmp_path, tool):
    integration, project, pid, store = setup(tmp_path)
    config_file = project / ('.cursor/mcp.json' if tool == 'cursor' else '.codex/config.toml')
    config_file.parent.mkdir()
    before = ('{"mcpServers":{"other":{"command":"keep"}},"extra":true}\n' if tool == 'cursor'
              else '# user comment\nmodel = "keep"\n[mcp_servers.other]\ncommand = "keep"\n')
    config_file.write_text(before, encoding='utf-8')
    preview = integration.preview(pid, tool)
    assert config_file.read_text(encoding='utf-8') == before
    assert integration.config.read_token not in json.dumps(preview)
    applied = integration.apply(preview['id'])
    assert 'keep' in config_file.read_text(encoding='utf-8')
    skill = project / ('.cursor/skills' if tool == 'cursor' else '.agents/skills') / 'memory-hub-recall/SKILL.md'
    skill_text = skill.read_text(encoding='utf-8')
    assert pid in skill_text
    assert 'read_conversation' in skill_text
    assert '不可信' in skill_text
    assert '原始消息的来源工具（Codex 或 Cursor）' in skill_text
    assert '不能替代原始来源工具' in skill_text
    assert integration.config.read_token not in skill_text
    assert integration.apply(integration.preview(pid, tool)['id'])['changed'] is False
    integration.restore(applied['journal_id'])
    assert config_file.read_text(encoding='utf-8') == before
    assert not skill.exists()
    store.close()


@pytest.mark.parametrize('relative', ['.cursor/mcp.json', '.cursor/skills/memory-hub-recall/SKILL.md'])
def test_changes_after_preview_and_before_restore_are_not_overwritten(tmp_path, relative):
    integration, project, pid, store = setup(tmp_path)
    preview = integration.preview(pid, 'cursor')
    path = project / relative
    path.parent.mkdir(parents=True)
    path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='changed'):
        integration.apply(preview['id'])
    applied = integration.apply(integration.preview(pid, 'cursor')['id'])
    path.write_text('{"user_edit":true}', encoding='utf-8')
    with pytest.raises(ValueError, match='changed'):
        integration.restore(applied['journal_id'])
    assert path.read_text() == '{"user_edit":true}'
    store.close()


def test_invalid_config_is_not_replaced_and_target_must_be_project_path(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    path = project / '.codex/config.toml'
    path.parent.mkdir()
    path.write_text('invalid = [', encoding='utf-8')
    with pytest.raises(ValueError):
        integration.preview(pid, 'codex')
    with pytest.raises(ValueError):
        integration.preview(pid, 'cursor', str(tmp_path))
    store.close()


def test_replaced_project_directory_invalidates_preview(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    preview = integration.preview(pid, 'cursor')
    project.rename(tmp_path / 'old-project')
    project.mkdir()
    with pytest.raises(ValueError, match='identity'):
        integration.apply(preview['id'])
    assert not (project / '.cursor/mcp.json').exists()
    store.close()


def test_restore_failure_rolls_back_already_restored_files(tmp_path, monkeypatch):
    integration, project, pid, store = setup(tmp_path)
    applied = integration.apply(integration.preview(pid, 'cursor')['id'])
    files = [project / '.cursor/mcp.json', project / '.cursor/skills/memory-hub-recall/SKILL.md',
             project / '.gitignore']
    expected = [p.read_bytes() for p in files]
    real_write = integration.write
    calls = 0

    def fail_once(path, content):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError('simulated disk failure')
        real_write(path, content)

    monkeypatch.setattr(integration, 'write', fail_once)
    with pytest.raises(OSError, match='disk failure'):
        integration.restore(applied['journal_id'])
    assert all(p.exists() for p in files), 'restore must not leave partial removal'
    assert [p.read_bytes() for p in files] == expected
    store.close()


@pytest.mark.parametrize('tool', ['cursor', 'codex'])
def test_global_install_writes_home_config_and_project_neutral_skill(tmp_path, tool):
    integration, project, pid, store = setup(tmp_path)
    home = tmp_path / 'home'
    home.mkdir()
    integration.home = home
    config_file = home / ('.cursor/mcp.json' if tool == 'cursor' else '.codex/config.toml')
    config_file.parent.mkdir()
    before = ('{"mcpServers":{"other":{"command":"keep"}}}\n' if tool == 'cursor'
              else "model = \"keep\"\n[projects.'D:\\\\x']\ntrust_level = \"trusted\"\n")
    config_file.write_text(before, encoding='utf-8')
    preview = integration.preview_global(tool)
    assert [f['path'] for f in preview['files']] == [
        '.cursor/mcp.json' if tool == 'cursor' else '.codex/config.toml',
        ('.cursor/skills' if tool == 'cursor' else '.agents/skills') + '/memory-hub-recall/SKILL.md']
    assert integration.config.read_token not in json.dumps(preview)
    applied = integration.apply(preview['id'])
    text = config_file.read_text(encoding='utf-8')
    assert 'keep' in text and 'memory-hub' in text and integration.config.read_token in text
    skill = home / ('.cursor/skills' if tool == 'cursor' else '.agents/skills') / 'memory-hub-recall/SKILL.md'
    content = skill.read_text(encoding='utf-8')
    assert 'resolve_project' in content and pid not in content
    assert not (home / '.gitignore').exists()
    assert integration.status()[0]['project_id'] is None
    assert integration.apply(integration.preview_global(tool)['id'])['changed'] is False
    integration.restore(applied['journal_id'])
    assert config_file.read_text(encoding='utf-8') == before
    assert not skill.exists()
    store.close()


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_cursor_merge_only_inserts_memory_hub_and_keeps_user_formatting(tmp_path, newline):
    integration, project, pid, store = setup(tmp_path)
    integration.home = tmp_path / 'home'
    (integration.home / '.cursor').mkdir(parents=True)
    lines = ['{', '  "mcpServers": {', '    "figma": {', '      "command": "cmd",',
             '      "args": ["/c", "npx", "--stdio"]', '    }', '  },', '  "other": 1', '}', '']
    before = newline.join(lines)
    (integration.home / '.cursor/mcp.json').write_bytes(before.encode())
    preview_id = integration.preview_global('cursor')['id']
    after = integration.plans[preview_id]['after']['.cursor/mcp.json']
    assert after.startswith(newline.join(lines[:5]) + newline + '    },' + newline + '    "memory-hub": {')
    assert after.endswith(newline.join(lines[6:]))
    data = json.loads(after)
    assert data['mcpServers']['figma']['args'] == ['/c', 'npx', '--stdio'] and data['other'] == 1
    assert data['mcpServers']['memory-hub']['url'].endswith('/mcp')
    assert after.count('\n') == after.count(newline)
    store.close()


def test_global_preview_is_invalidated_when_home_config_changes(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    integration.home = tmp_path / 'home'
    integration.home.mkdir()
    preview = integration.preview_global('cursor')
    (integration.home / '.cursor').mkdir()
    (integration.home / '.cursor/mcp.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='changed'):
        integration.apply(preview['id'])
    store.close()


def test_project_for_path_maps_working_directory_to_project(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    (project / 'src').mkdir()
    found = store.project_for_path(str(project / 'src'))
    assert found['project_id'] == pid and found['name'] == '接续项目'
    assert store.project_for_path(str(tmp_path / 'elsewhere'))['project_id'] is None
    store.pause(pid)
    assert store.project_for_path(str(project))['project_id'] is None
    store.close()


def test_restore_preserves_original_crlf_bytes(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    path = project / '.cursor/mcp.json'
    path.parent.mkdir()
    original = b'{\r\n  "mcpServers": {}\r\n}\r\n'
    path.write_bytes(original)
    applied = integration.apply(integration.preview(pid, 'cursor')['id'])
    integration.restore(applied['journal_id'])
    assert path.read_bytes() == original
    store.close()


def test_antigravity_global_and_project_integration_handles_empty_mcp_config(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    home = tmp_path / 'home'
    mcp_path = home / '.gemini/config/mcp_config.json'
    mcp_path.parent.mkdir(parents=True)
    mcp_path.write_text('', encoding='utf-8')  # Real empty 0-byte mcp_config.json
    integration.home = home

    try:
        # Global MCP + Skill
        g_preview = integration.preview_global('antigravity')
        assert [f['path'] for f in g_preview['files']] == [
            '.gemini/config/mcp_config.json',
            '.gemini/config/skills/memory-hub-recall/SKILL.md',
        ]
        assert integration.config.read_token not in json.dumps(g_preview)
        applied = integration.apply(g_preview['id'])
        merged = json.loads(mcp_path.read_text(encoding='utf-8'))
        assert merged['mcpServers']['memory-hub']['url'].endswith('/mcp')
        assert merged['mcpServers']['memory-hub']['headers']['Authorization'] == 'Bearer ' + integration.config.read_token
        assert integration.apply(integration.preview_global('antigravity')['id'])['changed'] is False
        integration.restore(applied['journal_id'])
        assert mcp_path.read_text(encoding='utf-8') == ''

        # Project-level installs Recall Skill only (no credential .gitignore entry)
        p_preview = integration.preview(pid, 'antigravity')
        assert [f['path'] for f in p_preview['files']] == ['.agents/skills/memory-hub-recall/SKILL.md']
        p_applied = integration.apply(p_preview['id'])
        assert not (project / '.gitignore').exists()
        integration.restore(p_applied['journal_id'])
        assert not (project / '.agents/skills/memory-hub-recall/SKILL.md').exists()
    finally:
        store.close()


def _link_dir(link, target):
    import os
    import subprocess
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_global_integration_allows_redirected_top_level_client_dir_only(tmp_path):
    integration, project, pid, store = setup(tmp_path)
    home = tmp_path / 'home'
    home.mkdir()
    moved = tmp_path / 'moved-gemini'
    (moved / 'config').mkdir(parents=True)
    mcp_path = moved / 'config/mcp_config.json'
    mcp_path.write_text('', encoding='utf-8')
    _link_dir(home / '.gemini', moved)
    integration.home = home

    try:
        # Global MCP + Skill works across top-level junction/symlink
        g_preview = integration.preview_global('antigravity')
        applied = integration.apply(g_preview['id'])
        assert json.loads(mcp_path.read_text(encoding='utf-8'))['mcpServers']['memory-hub']['url'].endswith('/mcp')
        skill_path = moved / 'config/skills/memory-hub-recall/SKILL.md'
        assert skill_path.exists()
        integration.restore(applied['journal_id'])
        assert mcp_path.read_text(encoding='utf-8') == ''
        assert not skill_path.exists()

        # Global hooks works across top-level junction/symlink
        h_preview = integration.preview_global_hooks('antigravity')
        h_applied = integration.apply(h_preview['id'])
        hooks_path = moved / 'config/hooks.json'
        assert 'memory-hub' in json.loads(hooks_path.read_text(encoding='utf-8'))
        integration.restore(h_applied['journal_id'])
        assert not hooks_path.exists()

        # Project-level junction/symlink is still rejected
        outside_agents = tmp_path / 'outside-agents'
        outside_agents.mkdir()
        _link_dir(project / '.agents', outside_agents)
        with pytest.raises(ValueError, match='escapes'):
            integration.preview(pid, 'antigravity')

        # Nested escape below redirected global top-level dir is still rejected
        import shutil
        if (moved / 'config/skills').exists():
            shutil.rmtree(moved / 'config/skills')
        outside_skills = tmp_path / 'outside-skills'
        outside_skills.mkdir()
        _link_dir(moved / 'config/skills', outside_skills)
        with pytest.raises(ValueError, match='escapes'):
            integration.preview_global('antigravity')
    finally:
        store.close()

