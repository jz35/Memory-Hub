"""Project-authorized file discovery before transcript collection."""

import json
import os
from pathlib import Path
import secrets
import stat
import time
from uuid import uuid4

from ..models import CAPTURE_TOOLS, Source, is_custom_agent
from .adapters import claude_context, read_claude_cwd  # noqa: F401
from .task_sessions import resolve_task_session
from .codex_archive import archived_codex, discovery_candidate, open_transcript, readable_log
from .custom_sources import check_custom_overlap, iter_custom_logs


class DiscoveryManager:
    batch_size = 200

    def __init__(self, store, *, registry=None):
        self.store = store
        self.registry = registry
        self.stopping = False
        self._codex_headers = {}
        self.source_preview_key = secrets.token_bytes(32)

    def _files_for(self, root, tool=None):
        if (
            tool is not None
            and tool not in CAPTURE_TOOLS
            and not is_custom_agent(tool)
            and self.registry is not None
            and self.registry.has_capture(tool)
        ):
            from ..modules.agents.public import AdapterSource

            adapter = self.registry.get_capture(tool)
            for ref in adapter.enumerate(AdapterSource(agent_id=tool, path=str(root))):
                path = Path(ref.path)
                try:
                    if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root):
                        yield path
                except OSError:
                    continue
            return
        yield from self.files(root, tool)

    @staticmethod
    def files(root, tool=None):
        if is_custom_agent(tool):
            yield from iter_custom_logs(root)
            return
        if tool == 'antigravity':
            selected = {}
            for directory, dirs, files in os.walk(root, followlinks=False):
                dir_path = Path(directory)
                dirs[:] = [d for d in dirs if not (dir_path / d).is_symlink()
                           and (dir_path / d).resolve().is_relative_to(root)]
                for name in files:
                    if name not in ('transcript.jsonl', 'transcript_full.jsonl'):
                        continue
                    path = dir_path / name
                    try:
                        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
                            continue
                    except OSError:
                        continue
                    prev = selected.get(dir_path)
                    if prev is None or (name == 'transcript.jsonl' and prev.name != 'transcript.jsonl'):
                        selected[dir_path] = path
            for dir_path in sorted(selected):
                yield selected[dir_path]
            return
        for directory, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()
                       and not (tool == 'claude' and d == 'subagents')
                       and (Path(directory) / d).resolve().is_relative_to(root)]
            for name in files:
                path = Path(directory) / name
                chosen = discovery_candidate(path, tool)
                if chosen is None:
                    continue
                try:
                    physical = chosen if chosen.is_file() else archived_codex(chosen)
                    if (physical is None or physical.is_symlink() or chosen.is_symlink()
                            or not chosen.resolve().is_relative_to(root)
                            or (physical != chosen and not physical.resolve().is_relative_to(root))):
                        continue
                    yield chosen
                except OSError:
                    continue

    def cursor_conflict(self, project_id, root):
        for candidate in self.store.db.execute(
            "SELECT d.root,p.id,p.name FROM discovery_roots d "
            "JOIN projects p ON p.id=d.project_id WHERE d.tool='cursor' ORDER BY d.created,d.id"
        ):
            other = Path(candidate['root'])
            if candidate['id'] != project_id and (root.is_relative_to(other) or other.is_relative_to(root)):
                return {'id': candidate['id'], 'name': candidate['name']}
        return None

    def register(self, project_id, tool, root, include_history=False, *, expected_root=None, confirm_identity=False,
                 file_snapshot=None, expected_identity=None):
        self.store._project(project_id)
        custom = is_custom_agent(tool)
        registered_capture = bool(self.registry is not None and self.registry.has_capture(tool))
        if tool not in CAPTURE_TOOLS and not custom and not registered_capture:
            raise ValueError('unsupported tool')
        if type(confirm_identity) is not bool:
            raise ValueError('confirm_identity must be a boolean')
        original = Path(root)
        if not original.is_absolute() or not original.is_dir():
            raise ValueError('会话来源必须是已存在的绝对目录。Cursor 请先单独打开该项目并产生一次会话，再选择 agent-transcripts 目录。')
        root = original.resolve()
        if expected_root is not None and root != expected_root:
            raise ValueError('会话来源的位置已变化，请重新检查。')
        with self.store.transaction():
            root_stat = root.stat()
            identity = f'{root_stat.st_dev}:{root_stat.st_ino}'
            if not stat.S_ISDIR(root_stat.st_mode) or (
                expected_identity is not None and expected_identity != identity
            ) or (expected_root is not None and original.resolve() != expected_root):
                raise ValueError('会话来源的位置已变化，请重新检查。')
            routing = None
            if custom:
                row = self.store.db.execute('SELECT spec FROM custom_agents WHERE id=? AND project_id=? AND root=?',
                                            (tool, project_id, str(root))).fetchone()
                if not row or expected_root is None or expected_identity is None or confirm_identity:
                    raise ValueError('请通过预览确认自定义日志来源。')
                routing = json.loads(row['spec'])['source']['routing']
            check_custom_overlap(self.store, project_id, tool, root, routing)
            if tool == 'cursor' and self.cursor_conflict(project_id, root):
                raise ValueError('Cursor transcript root overlaps another project')
            existing = self.store.db.execute(
                'SELECT * FROM discovery_roots WHERE project_id=? AND tool=? AND root=?',
                (project_id, tool, str(root))
            ).fetchone()
            if existing:
                if existing['identity'] != identity:
                    if not confirm_identity or expected_root is not None:
                        raise ValueError('已登记的来源目录已被替换，请在工具接入中确认后重新登记。')
                    rid = existing['id']
                    self.store.db.execute('UPDATE discovery_roots SET identity=?,enabled=1 WHERE id=?', (identity, rid))
                    self.store.db.execute('DELETE FROM discovery_files WHERE root_id=?', (rid,))
                    self.store.db.execute(
                        'DELETE FROM diagnostics WHERE instr(source_id,?)=1 OR instr(source_id,?)=1',
                        (f'missing-file:{rid}:', f'transcript:{rid}:'),
                    )
                    self._register_files(rid, root, tool, include_history, file_snapshot=file_snapshot)
                    return {**dict(existing), 'identity': identity, 'enabled': True}
                self.set_enabled(existing['id'], True)
                if include_history:
                    self.backfill(existing['id'])
                return {**dict(existing), 'enabled': True}
            rid = str(uuid4())
            self.store.db.execute('INSERT INTO discovery_roots VALUES(?,?,?,?,?,?,?)',
                                  (rid, project_id, tool, str(root), identity, 1, time.time()))
            self._register_files(rid, root, tool, include_history, file_snapshot=file_snapshot)
        return {'id': rid, 'project_id': project_id, 'tool': tool, 'root': str(root), 'enabled': True}

    def _register_files(self, root_id, root, tool, include_history, *, file_snapshot=None):
        files = self._files_for(root, tool) if file_snapshot is None else file_snapshot
        self.store.db.executemany(
            'INSERT INTO discovery_files(root_id,path,status) VALUES(?,?,?)',
            ((root_id, str(path), 'pending' if include_history else 'baseline') for path in files),
        )

    def set_enabled(self, rid, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be boolean')
        with self.store.transaction():
            if not self.store.db.execute('UPDATE discovery_roots SET enabled=? WHERE id=?',
                                         (enabled, rid)).rowcount:
                raise ValueError('discovery root not found')

    def backfill(self, rid):
        with self.store.transaction():
            if not self.store.db.execute('SELECT 1 FROM discovery_roots WHERE id=?', (rid,)).fetchone():
                raise ValueError('discovery root not found')
            self.store.db.execute("UPDATE discovery_files SET status='pending',checked=0 WHERE root_id=? "
                                  "AND status='baseline'", (rid,))

    def has_messages(self, project_id, root_id, tool):
        return self.store.db.execute(
            'SELECT 1 FROM messages m JOIN sessions s ON s.id=m.session_id '
            'JOIN discovery_files f ON f.root_id=? AND f.path=m.source '
            'LEFT JOIN sync_messages sm ON sm.local_id=m.id '
            'WHERE m.project_id=? AND s.tool=? AND (sm.device_id IS NULL OR sm.device_id=?) LIMIT 1',
            (root_id, project_id, tool, self.store.local_device_id),
        ).fetchone() is not None

    def status(self):
        result = []
        for row in self.store.db.execute('SELECT d.*,c.name FROM discovery_roots d LEFT JOIN custom_agents c '
                                         'ON c.id=d.tool ORDER BY d.created'):
            counts = dict(self.store.db.execute(
                'SELECT status,count(*) FROM discovery_files WHERE root_id=? GROUP BY status', (row['id'],)))
            data = dict(row)
            if data['name'] is None:
                del data['name']
            result.append({**data, 'counts': counts,
                           'has_messages': self.has_messages(row['project_id'], row['id'], row['tool'])})
        return result

    def watch_roots(self):
        return [r['root'] for r in self.store.db.execute('SELECT root FROM discovery_roots WHERE enabled=1')]

    def sources(self, snapshot=None):
        with self.store.lock:
            roots = self.store.db.execute(
                'SELECT DISTINCT root,tool,identity FROM discovery_roots WHERE enabled=1'
            ).fetchall()
        discovered = dict(snapshot or {})
        for path, tool, expected_identity in roots:
            if self.stopping:
                return []
            if (path, tool, expected_identity) in discovered:
                continue
            root = Path(path)
            try:
                identity = root.stat()
                if stat.S_ISDIR(identity.st_mode) and f'{identity.st_dev}:{identity.st_ino}' == expected_identity:
                    discovered[path, tool, expected_identity] = tuple(self._files_for(root, tool))
            except (OSError, ValueError) as exc:
                discovered[path, tool, expected_identity] = exc
        with self.store.lock:
            return self._sources(discovered)

    def _codex_projects(self):
        projects = {}
        owners = {}
        for key, cwd in self.store.db.execute(
                "SELECT key,path FROM scout_seen WHERE key LIKE 'codex:%' AND path!=''"):
            if cwd not in owners:
                owners[cwd] = self.store.resolve_project(cwd)
            if owners[cwd]:
                projects.setdefault(owners[cwd], []).append(key[6:])
        return projects

    def _candidates(self, root_id, hints):
        rows = self.store.db.execute(
            "SELECT * FROM discovery_files WHERE root_id=? AND status!='baseline' "
            'ORDER BY checked,path LIMIT ?', (root_id, self.batch_size)).fetchall()
        if not hints:
            return rows
        priority = []
        for start in range(0, len(hints), 500):
            paths = hints[start:start + 500]
            marks = ','.join('?' for _ in paths)
            priority.extend(self.store.db.execute(
                "SELECT * FROM discovery_files WHERE root_id=? AND status='pending' AND checked=0 "
                f"AND path IN ({marks}) ORDER BY path", (root_id, *paths)))
            if len(priority) >= self.batch_size:
                break
        selected = {item['path'] for item in priority}
        return (priority + [item for item in rows if item['path'] not in selected])[:self.batch_size]

    def _codex_state(self, path, located, project_id):
        info = located.stat()
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        cached = self._codex_headers.get(located)
        if not cached or cached[0] != identity:
            with open_transcript(path) as stream:
                header = stream.readline(65537)
            if len(header) > 65536:
                return 'unsupported'
            if not header.endswith(b'\n'):
                return 'pending'
            meta = json.loads(header)
            cwd = meta.get('payload', {}).get('cwd')
            if meta.get('type') != 'session_meta' or not isinstance(cwd, str) or not Path(cwd).is_absolute():
                return 'unmatched'
            if len(self._codex_headers) >= 50000:
                self._codex_headers.clear()
            self._codex_headers[located] = (identity, cwd)
        else:
            cwd = cached[1]
        return 'accepted' if self.store.resolve_project(cwd) == project_id else 'unmatched'

    def _sources(self, discovered):
        paths_by_project = self._codex_projects()
        sources = []
        for row in self.store.db.execute('SELECT * FROM discovery_roots WHERE enabled=1').fetchall():
            root = Path(row['root'])
            custom_spec = None
            if is_custom_agent(row['tool']):
                custom = self.store.db.execute('SELECT spec FROM custom_agents WHERE id=? AND project_id=? AND root=?',
                                               (row['tool'], row['project_id'], row['root'])).fetchone()
                if not custom:
                    continue
                custom_spec = json.loads(custom['spec'])
            root_key = 'discovery:' + row['id']
            projects = [owner[0] for owner in self.store.db.execute(
                'SELECT project_id FROM discovery_roots WHERE enabled=1 AND tool=? AND root=?',
                (row['tool'], row['root']),
            )]
            metadata = {'tool': row['tool'], 'path': str(root),
                        'project_ids': projects if len(projects) == 1 else []}
            try:
                identity = root.stat()
                if not stat.S_ISDIR(identity.st_mode) or f'{identity.st_dev}:{identity.st_ino}' != row['identity']:
                    self.store.diagnostic(root_key, 'unavailable', '来源目录已被替换，请恢复原目录或重新登记可信来源。',
                                          code='directory_replaced', **metadata)
                    continue
                paths = discovered.get((row['root'], row['tool'], row['identity']), ())
                if isinstance(paths, Exception):
                    raise paths
                known = {item[0] for item in self.store.db.execute(
                    "SELECT path FROM discovery_files WHERE root_id=?", (row['id'],))}
                if self.stopping:
                    return []
                with self.store.transaction():
                    self.store.db.executemany(
                        "INSERT OR IGNORE INTO discovery_files(root_id,path,status) VALUES(?,?,'pending')",
                        ((row['id'], path) for path in map(str, paths) if path not in known))
                hints = paths_by_project.get(row['project_id']) if row['tool'] == 'codex' else None
                candidates = self._candidates(row['id'], hints)
                updates = []
                for item in candidates:
                    if self.stopping:
                        return []
                    path = Path(item['path'])
                    state = item['status']
                    try:
                        is_registered_ext = (
                            row['tool'] not in CAPTURE_TOOLS
                            and custom_spec is None
                            and self.registry is not None
                            and self.registry.has_capture(row['tool'])
                        )
                        located = (path if path.is_file() else None) if is_registered_ext else readable_log(path, row['tool'])
                        if path.is_symlink() or not path.resolve().is_relative_to(root):
                            state = 'outside_root'
                        elif located is None:
                            state = 'missing' if state in ('accepted', 'missing') else 'pending'
                        elif located.is_symlink() or not located.resolve().is_relative_to(root):
                            state = 'outside_root'
                        elif row['tool'] == 'cursor' or (custom_spec and path.suffix == '.jsonl'):
                            state = 'accepted'
                        elif is_registered_ext:
                            state = self._registered_file_state(root, row['tool'], path, row['project_id'])
                        elif path.suffix != '.jsonl':
                            state = 'unsupported'
                        elif row['tool'] == 'claude':
                            state = self._claude_file_state(path, row['project_id'])
                        elif row['tool'] == 'antigravity':
                            state = self._antigravity_file_state(root, path, row['project_id'])
                        else:
                            state = self._codex_state(path, located, row['project_id'])
                    except (OSError, ValueError, TypeError, AttributeError):
                        state = 'pending'
                    updates.append((path, item['status'], state))
                with self.store.transaction():
                    for path, previous, state in updates:
                        self._file_state(row, path, previous, state)
                for item in self.store.db.execute(
                    "SELECT path FROM discovery_files WHERE root_id=? AND status='accepted'", (row['id'],)
                ).fetchall():
                    path = Path(item['path'])
                    is_registered_ext = (
                        row['tool'] not in CAPTURE_TOOLS
                        and custom_spec is None
                        and self.registry is not None
                        and self.registry.has_capture(row['tool'])
                    )
                    located = (path if path.is_file() else None) if is_registered_ext else readable_log(path, row['tool'])
                    if (located is not None and not located.is_symlink() and not path.is_symlink()
                            and path.resolve().is_relative_to(root) and located.resolve().is_relative_to(root)):
                        allowed = tuple(r[0] for r in self.store.db.execute(
                            'SELECT d.project_id FROM discovery_roots d JOIN projects p ON p.id=d.project_id '
                            'WHERE d.enabled=1 AND p.enabled=1 AND d.tool=? AND d.root=? AND d.identity=?',
                            (row['tool'], row['root'], row['identity']))) if row['tool'] != 'cursor' else (row['project_id'],)
                        sources.append(Source(row['tool'], str(path), row['project_id'],
                                              project_filter=allowed,
                                              authorized_root=str(root), root_identity=row['identity'],
                                              custom_spec=custom_spec))
                    elif located is None and not path.exists():
                        self._file_state(row, path, 'accepted', 'missing')
                self.store.diagnostic(root_key, 'watching',
                                      f'{len(candidates)} metadata checks; bounded batches', **metadata)
            except FileNotFoundError:
                self.store.diagnostic(root_key, 'unavailable', '来源目录暂不可用。',
                                      code='source_missing', **metadata)
            except (OSError, ValueError) as exc:
                self.store.diagnostic(root_key, 'error', str(exc), **metadata)
        return sources

    def _registered_file_state(self, root, tool, path, project_id):
        from ..modules.agents.public import AdapterSource, SessionRef

        adapter = self.registry.get_capture(tool)
        hint = adapter.resolve(
            AdapterSource(agent_id=tool, path=str(root)),
            SessionRef(tool, '', str(path), '', str(path)),
        )
        if hint.confidence == 'exact' and hint.cwd:
            return 'accepted' if self.store.resolve_project(hint.cwd) == project_id else 'unmatched'
        if hint.confidence == 'ambiguous':
            return 'unmatched'
        return 'pending'

    def _antigravity_file_state(self, root, path, project_id):
        from ..modules.agents.public import AdapterSource, AntigravityCaptureAdapter, SessionRef

        adapter = AntigravityCaptureAdapter()
        hint = adapter.resolve(
            AdapterSource(agent_id='antigravity', path=str(root)),
            SessionRef('antigravity', '', str(path), '', str(path)),
        )
        if hint.confidence == 'exact' and hint.cwd:
            return 'accepted' if self.store.resolve_project(hint.cwd) == project_id else 'unmatched'
        if hint.confidence == 'ambiguous':
            return 'unmatched'
        return 'pending'

    def _claude_file_state(self, path, project_id):
        cwd, state = read_claude_cwd(path)
        if not cwd:
            return state
        binding = resolve_task_session(self.store, "claude", path.stem, cwd, path)
        if binding:
            owner = self.store.resolve_project(cwd)
            return ('accepted' if binding["enabled"] and binding["project_id"] == project_id
                    and owner in (None, project_id) else 'unmatched')
        return 'accepted' if Path(cwd).is_absolute() and self.store.resolve_project(cwd) == project_id else 'unmatched'

    def _file_state(self, root, path, previous, state):
        key = f"missing-file:{root['id']}:{path}"
        if state == 'missing' and previous != 'missing':
            self.store.diagnostic(key, 'unavailable', '日志文件暂不可用。', code='file_missing',
                                  tool=root['tool'], path=str(path), project_ids=[root['project_id']])
        elif previous == 'missing' and state != 'missing':
            self.store.ingest.clear_diagnostic(key)
        if root['tool'] == 'claude' and previous != state:
            issue = f"transcript:{root['id']}:{path}"
            if state in ('invalid', 'metadata_limit'):
                detail = ('Claude Code 日志包含无法读取的记录。' if state == 'invalid'
                          else '未能在日志开头确认 Claude Code 会话的工作目录。')
                self.store.diagnostic(issue, 'warning', detail, code='invalid_transcript', tool=root['tool'],
                                      path=str(path), project_ids=[])
            elif previous in ('invalid', 'metadata_limit'):
                self.store.ingest.clear_diagnostic(issue)
        self.store.db.execute('UPDATE discovery_files SET status=?,checked=? WHERE root_id=? AND path=?',
                              (state, time.time_ns(), root['id'], str(path)))
