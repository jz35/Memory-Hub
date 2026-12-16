"""Preview and register a project-scoped, declarative JSONL source."""

from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from ..common import canonical
from .adapters import NON_DIALOGUE_TAGS, parse_custom_record


REQUIRED_FIELDS = {'session_id', 'role', 'text'}
OPTIONAL_FIELDS = {'cwd', 'message_id', 'timestamp'}
MAX_SOURCE_FILES = 10000
MAX_DIRECTORY_ENTRIES = 50000


def _object(value, keys, optional=()):
    if not isinstance(value, dict) or not set(keys) <= value.keys() or value.keys() - set(keys) - set(optional):
        raise ValueError('接入配置包含缺失或不支持的字段。')
    return value


def _field(value):
    if not isinstance(value, str) or not 0 < len(value) <= 200 or not re.fullmatch(
        r'[\w-]+(?:\.[\w-]+){0,7}', value,
    ):
        raise ValueError('字段路径必须是简单的对象键，例如 message.text。')
    return value


def _path(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
        raise ValueError('请输入有效的绝对目录。')
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('请输入有效的绝对目录。')
    return path


def _normalize(spec):
    spec = _object(spec, {'version', 'name', 'project_path', 'source', 'fields', 'roles'}, {'visible_when'})
    if type(spec['version']) is not int or spec['version'] != 1:
        raise ValueError('目前只支持版本为 1 的接入配置。')
    name = spec['name']
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100 or any(ord(char) < 32 for char in name):
        raise ValueError('请输入 1 至 100 个字符的 Agent 名称。')
    project_path = _path(spec['project_path'])
    source = _object(spec['source'], {'format', 'root', 'routing'})
    routing = source['routing']
    if source['format'] != 'jsonl' or routing not in ('cwd', 'dedicated_root'):
        raise ValueError('选择 JSONL 及工作目录或项目专用目录归属方式。')
    original = _path(source['root'])
    if source['root'].startswith(('\\\\', '//')):
        raise ValueError('请选择本机日志目录。')
    root = original.resolve(strict=True)
    if original != root or not root.is_dir():
        raise ValueError('请选择真实存在的日志目录，不使用目录别名或符号链接。')
    fields = _object(spec['fields'], REQUIRED_FIELDS, OPTIONAL_FIELDS)
    fields = {name: _field(value) for name, value in fields.items()}
    if routing == 'cwd' and 'cwd' not in fields:
        raise ValueError('共享日志目录必须配置工作目录字段。')
    roles = spec['roles']
    if not isinstance(roles, dict) or not 1 <= len(roles) <= 32 or any(
        not isinstance(key, str) or not 0 < len(key) <= 100 or '\0' in key or key.strip().casefold() in NON_DIALOGUE_TAGS
        or value not in ('user', 'assistant') for key, value in roles.items()
    ):
        raise ValueError('角色映射只允许明确的用户和助手消息。')
    normalized = {
        'version': 1, 'name': name.strip(), 'project_path': canonical(project_path),
        'source': {'format': 'jsonl', 'root': str(root), 'routing': routing}, 'fields': fields, 'roles': roles,
    }
    if 'visible_when' in spec:
        visible = _object(spec['visible_when'], {'field', 'equals'})
        value = visible['equals']
        if not (type(value) is bool or isinstance(value, str) and 0 < len(value) <= 100):
            raise ValueError('可见消息条件只能比较布尔值或短字符串。')
        normalized['visible_when'] = {'field': _field(visible['field']), 'equals': value}
    return root, normalized


def iter_custom_logs(root, *, preview=False):
    """Read only concrete JSONL files below the authorized directory."""
    pending = [root]
    visited = 0
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                visited += 1
                if preview and visited > 4096:
                    return
                if visited > MAX_DIRECTORY_ENTRIES:
                    raise ValueError('日志目录范围过大，请选择更具体的目录。')
                path = Path(entry.path)
                is_junction = getattr(entry, 'is_junction', None)
                if (entry.is_symlink() or (is_junction is not None and is_junction()) or path.resolve() != path
                        or not path.is_relative_to(root)):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif path.suffix == '.jsonl' and entry.is_file(follow_symlinks=False):
                    yield path


def check_custom_overlap(store, project_id, tool, root, routing=None):
    """Shared physical roots are allowed for distinct projects only with per-record working directories."""
    for row in store.db.execute(
        'SELECT d.project_id,d.tool,d.root,c.spec FROM discovery_roots d LEFT JOIN custom_agents c ON c.id=d.tool'
    ):
        if row['tool'] == tool and row['project_id'] == project_id and Path(row['root']) == root:
            continue
        if routing is None and row['spec'] is None:
            continue  # Existing built-in sharing and Cursor conflicts are handled by DiscoveryManager.
        other = Path(row['root'])
        if not (root.is_relative_to(other) or other.is_relative_to(root)):
            continue
        if (routing == 'cwd' and row['spec'] and root == other and project_id != row['project_id']
                and json.loads(row['spec'])['source']['routing'] == 'cwd'):
            continue
        raise ValueError('日志目录与另一个已登记来源重叠，请选择范围明确的目录。')


def _project_context(store, project_id, spec, root):
    store.projects.require(project_id)
    mapped = tuple(sorted(store.projects.mapped_paths(project_id)))
    if spec['project_path'] not in mapped:
        raise ValueError('接入配置中的项目目录与当前项目不一致。')
    if store.path.resolve().parent.is_relative_to(root) or Path.home().resolve().is_relative_to(root):
        raise ValueError('请选择具体日志目录，避免扫描用户或 Memory Hub 数据根目录。')
    return mapped


@contextmanager
def open_custom_log(path, root, identity):
    if path.resolve(strict=True) != path or not path.is_relative_to(root) or _identity(root) != identity:
        raise ValueError('日志已离开授权目录或日志目录已被替换。')
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError('会话来源必须是普通文件。')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        current = path.lstat()
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                or path.resolve(strict=True) != path or _identity(root) != identity):
            raise ValueError('日志文件或目录在读取前发生变化，请重新检查。')
        yield stream


def _sample(discovery, project_id, spec, root, identity):
    remaining = 256 * 1024
    observed = []
    sampled = 0
    for path in iter_custom_logs(root, preview=True):
        if sampled == 16 or remaining <= 0:
            break
        sampled += 1
        with open_custom_log(path, root, identity) as stream:
            for _ in range(32):
                raw = stream.readline(remaining + 1)
                if not raw or len(raw) > remaining or not raw.endswith(b'\n'):
                    break
                remaining -= len(raw)
                try:
                    event = parse_custom_record(raw, spec)
                except (ValueError, RecursionError):
                    continue
                if event:
                    observed.append(event.cwd)
    count = 0
    with discovery.store.lock:
        for cwd in observed:
            if not cwd or discovery.store.resolve_project(cwd) == project_id:
                count += 1
    return sampled, count


def _identity(root):
    if not root.is_dir() or root.resolve(strict=True) != root:
        raise ValueError('日志目录已发生变化，请重新预览。')
    st = root.stat()
    return f'{st.st_dev}:{st.st_ino}'


def _token(discovery, project_id, spec, identity, mapped):
    scope = json.dumps([project_id, spec, identity, mapped], sort_keys=True, ensure_ascii=False).encode()
    return hmac.new(discovery.source_preview_key, scope, hashlib.sha256).hexdigest()


def _existing(store, project_id, root, spec):
    row = store.db.execute('SELECT id,spec FROM custom_agents WHERE project_id=? AND root=?',
                           (project_id, str(root))).fetchone()
    if not row:
        return None
    original = json.loads(row['spec'])
    if any(original.get(key) != spec.get(key) for key in ('source', 'fields', 'roles', 'visible_when')):
        raise ValueError('此项目已用其他解析配置登记该目录。')
    return row['id']


def preview_agent_source(discovery, project_id, spec):
    root, spec = _normalize(spec)
    identity = _identity(root)
    with discovery.store.lock:
        mapped = _project_context(discovery.store, project_id, spec, root)
        existing = _existing(discovery.store, project_id, root, spec)
        check_custom_overlap(discovery.store, project_id, existing, root, spec['source']['routing'])
    sampled, matched = _sample(discovery, project_id, spec, root, identity)
    if _identity(root) != identity:
        raise ValueError('日志目录已发生变化，请重新预览。')
    return {'name': spec['name'], 'root': str(root), 'routing': spec['source']['routing'],
            'sampled_files': sampled, 'matched_messages': matched, 'can_enable': bool(matched or existing),
            'preview_token': _token(discovery, project_id, spec, identity, mapped)}


def enable_agent_source(discovery, project_id, spec, preview_token, *, confirm_dedicated=False):
    root, spec = _normalize(spec)
    identity = _identity(root)
    routing = spec['source']['routing']
    if type(confirm_dedicated) is not bool or (routing == 'dedicated_root' and not confirm_dedicated):
        raise ValueError('请确认此日志目录仅供当前项目使用。')
    if not isinstance(preview_token, str) or not re.fullmatch(r'[0-9a-f]{64}', preview_token):
        raise ValueError('请先预览此来源。')
    store = discovery.store
    with store.lock:
        mapped = _project_context(store, project_id, spec, root)
        id_check = _existing(store, project_id, root, spec)
        check_custom_overlap(store, project_id, id_check, root, routing)
    if not hmac.compare_digest(_token(discovery, project_id, spec, identity, mapped), preview_token):
        raise ValueError('配置或目录已发生变化，请重新预览。')
    files = []
    if id_check is None:
        _, matched = _sample(discovery, project_id, spec, root, identity)
        if not matched:
            raise ValueError('样本中没有找到属于当前项目的可见消息。')
        for path in iter_custom_logs(root):
            files.append(str(path))
            if len(files) > MAX_SOURCE_FILES:
                raise ValueError('日志目录文件过多，请选择更具体的目录。')
    with store.transaction():
        if _project_context(store, project_id, spec, root) != mapped or _identity(root) != identity:
            raise ValueError('项目或日志目录已发生变化，请重新预览。')
        tool = _existing(store, project_id, root, spec)
        check_custom_overlap(store, project_id, tool, root, routing)
        encoded = json.dumps(spec, ensure_ascii=False, sort_keys=True)
        if tool is not None:
            entry = store.db.execute('SELECT id,identity,enabled FROM discovery_roots WHERE '
                                     'project_id=? AND tool=? AND root=?', (project_id, tool, str(root))).fetchone()
            if entry is None or entry['identity'] != identity:
                raise ValueError('已登记的日志目录被替换，请恢复原目录。')
            store.db.execute('UPDATE custom_agents SET name=?,spec=? WHERE id=?', (spec['name'], encoded, tool))
            return {'id': entry['id'], 'project_id': project_id, 'tool': tool, 'root': str(root),
                    'enabled': bool(entry['enabled']), 'name': spec['name']}
        tool = 'custom-' + uuid4().hex
        store.db.execute('INSERT INTO custom_agents(id,project_id,root,name,spec) VALUES(?,?,?,?,?)',
                         (tool, project_id, str(root), spec['name'], encoded))
        registered = discovery.register(project_id, tool, str(root), expected_root=root,
                                        expected_identity=identity, file_snapshot=tuple(files))
    return {**registered, 'name': spec['name']}
