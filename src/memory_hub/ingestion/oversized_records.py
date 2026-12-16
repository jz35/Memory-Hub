"""Inspect an oversized JSONL line without retaining its large JSON strings."""

import codecs
import json
from pathlib import Path, PureWindowsPath
import re

_CHUNK_SIZE = 65536
_STRING_LIMIT = 8192
_PROJECTION_LIMIT = 65536
_STRING_TOKEN = re.compile(rb'["\\\x00-\x1f]')
_ESCAPES = b'"\\/bfnrt'
_HEX = b"0123456789abcdefABCDEF"
_CODEX_NON_CONTEXT = {
    "response_item", "item.completed", "item.started", "item.updated", "event_msg",
    "world_state", "token_usage_record", "inter_agent_communication_metadata", "compacted",
}


def _extend(target, chunk, start, end, limit):
    if len(target) + end - start > limit:
        return False
    target.extend(chunk[start:end])
    return True


class _Projection:
    """Preserve JSON structure and short strings. Long string values become null."""

    def __init__(self):
        self.output = bytearray()
        self.string = None
        self.in_string = False
        self.escaped = False
        self.hex_left = 0
        self.valid = True
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")()

    def feed(self, chunk):
        if not self.valid:
            return
        try:
            self.decoder.decode(chunk)
        except UnicodeError:
            self.valid = False
            return
        index = 0
        while index < len(chunk) and self.valid:
            if not self.in_string:
                quote = chunk.find(b'"', index)
                end = len(chunk) if quote == -1 else quote
                self.valid = _extend(self.output, chunk, index, end, _PROJECTION_LIMIT)
                if quote == -1:
                    break
                self.in_string = True
                self.string = bytearray(b'"')
                index = quote + 1
                continue
            if self.escaped or self.hex_left:
                byte = chunk[index]
                if self.hex_left:
                    self.valid = byte in _HEX
                    self.hex_left -= 1
                elif byte == ord("u"):
                    self.hex_left = 4
                else:
                    self.valid = byte in _ESCAPES
                self.escaped = False
                end = index + 1
            else:
                token = _STRING_TOKEN.search(chunk, index)
                end = token.end() if token else len(chunk)
                if token:
                    byte = chunk[end - 1]
                    self.escaped = byte == ord("\\")
                    self.in_string = byte != ord('"')
                    self.valid = byte >= 0x20
            if self.string is not None and not _extend(self.string, chunk, index, end, _STRING_LIMIT):
                self.string = None
            if not self.in_string:
                value = b"null" if self.string is None else self.string
                self.valid = self.valid and _extend(self.output, value, 0, len(value), _PROJECTION_LIMIT)
            index = end

    def load(self):
        if not self.valid or self.in_string:
            return None
        try:
            self.decoder.decode(b"", final=True)
            return json.loads(self.output, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            return None


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def absolute_cwd(value):
    return "\0" not in value and (Path(value).is_absolute() or PureWindowsPath(value).is_absolute())


def _scope(tool, item):
    if not isinstance(item, dict):
        return None
    typ = item.get("type")
    if tool == "codex":
        if typ in ("session_meta", "turn_context"):
            payload = item.get("payload")
            if not isinstance(payload, dict):
                return None
            keys = {"cwd": "cwd"}
            if typ == "session_meta":
                keys["session"] = "id"
            item = payload
        elif isinstance(typ, str) and typ in _CODEX_NON_CONTEXT:
            return {}
        else:
            return None
    elif tool == "claude":
        if typ not in ("user", "assistant") or item.get("isSidechain"):
            return {}
        keys = {"cwd": "cwd", "session": "sessionId"}
        if not all(item.get(key) for key in keys.values()):
            return None
    elif typ == "turn_ended":
        return {}
    else:
        message = item.get("message", item)
        if not isinstance(message, dict):
            return None
        role = message.get("role") or item.get("role") or typ
        if role not in ("user", "assistant", "tool", "system", "developer"):
            return None
        keys = {"cwd": "cwd", "session": "session_id"}
    if any(key in item and not isinstance(item[key], str) for key in keys.values()):
        return None
    fields = {field: item[key] for field, key in keys.items() if item.get(key)}
    if ("cwd" in fields and not absolute_cwd(fields["cwd"])) or "\0" in fields.get("session", ""):
        return None
    return fields


def read_oversized_line(tool, stream, first, consumed, snapshot_size):
    """Return the hash and verified context of a complete line, or None at a partial tail."""
    digest = consumed.copy()
    projection = _Projection()
    for start in range(0, len(first), _CHUNK_SIZE):
        chunk = first[start:start + _CHUNK_SIZE]
        digest.update(chunk)
        projection.feed(chunk)
    while not chunk.endswith(b"\n"):
        remaining = snapshot_size - stream.tell()
        if remaining <= 0:
            return None
        chunk = stream.readline(min(remaining, _CHUNK_SIZE))
        if not chunk:
            return None
        digest.update(chunk)
        projection.feed(chunk)
    return digest, _scope(tool, projection.load())
