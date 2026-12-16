"""Versioned, serializable local synchronization operations."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json


def archive_entity(project_id, session_id):
    key = json.dumps([project_id, session_id]).encode()
    return "archive:" + sha256(key).hexdigest()


@dataclass(frozen=True)
class SyncOperation:
    protocol_version: int
    op_id: str
    device_id: str
    global_project_id: str
    entity_id: str
    kind: str
    revision: int
    payload: dict

    def encode(self):
        if (self.protocol_version != 1 or self.kind not in
                ('session.upsert', 'message.upsert', 'message.delete', 'archive.set')):
            raise ValueError('unsupported sync operation')
        if (type(self.revision) is not int or self.revision < 1 or
                not all(isinstance(v, str) and v for v in
                        (self.op_id, self.device_id, self.global_project_id, self.entity_id)) or
                not isinstance(self.payload, dict)):
            raise ValueError('invalid sync operation')
        if self.kind == 'archive.set':
            if set(self.payload) != {'archived', 'session_id'}:
                raise ValueError('invalid archive payload')
            session = self.payload['session_id']
            if (type(self.payload['archived']) is not bool
                    or session is not None and (not isinstance(session, str) or not 1 <= len(session) <= 128)
                    or self.entity_id != archive_entity(self.global_project_id, session)):
                raise ValueError('invalid archive payload or identity')
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, allow_nan=False)
