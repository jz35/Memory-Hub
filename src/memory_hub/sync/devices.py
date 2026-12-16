"""Device display names are metadata; stable IDs continue to own all records."""
import platform
import unicodedata


def validated_name(value):
    if not isinstance(value, str):
        raise ValueError('设备名称必须为文字')
    # Reject controls before stripping so pasted line breaks cannot hide in a name.
    if any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError('设备名称不能包含换行或控制字符')
    value = value.strip()
    if not 1 <= len(value) <= 64:
        raise ValueError('设备名称须为 1–64 个字符')
    return value


def device_profiles(hub):
    with hub.transaction():
        default = {'Windows': 'Windows 设备', 'Darwin': 'macOS 设备'}.get(platform.system(), '本机设备')
        # 2 marks an automatic default, which yields to an existing server name.
        # 1 is an explicit offline edit and must survive incoming metadata.
        hub.db.execute('INSERT OR IGNORE INTO device_names(device_id,name,pending) VALUES(?,?,2)',
                       (hub.local_device_id, default))
        rows = hub.db.execute(
            'SELECT ids.device_id,n.name,coalesce(n.pending,0) AS pending FROM '
            '(SELECT device_id FROM sync_devices UNION SELECT device_id FROM device_names) ids '
            'LEFT JOIN device_names n ON n.device_id=ids.device_id ORDER BY ids.device_id').fetchall()
        return [{'device_id': r['device_id'], 'name': r['name'] or '未命名设备 · ' + r['device_id'][:8],
                 'is_local': r['device_id'] == hub.local_device_id, 'pending': bool(r['pending'])} for r in rows]


def rename_device(hub, device_id, name):
    name = validated_name(name)
    with hub.transaction():
        if not any(p['device_id'] == device_id for p in device_profiles(hub)):
            raise ValueError('设备不存在，请刷新设备列表')
        hub.db.execute('INSERT INTO device_names VALUES(?,?,1) '
                       'ON CONFLICT(device_id) DO UPDATE SET name=excluded.name,pending=1', (device_id, name))
