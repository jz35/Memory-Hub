"""Opaque page cursors shared by topic lists and conversation reads."""

import base64
import json


def pack(data):
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode()


def unpack(cursor, scope):
    try:
        if len(cursor) > 4096:
            raise ValueError()
        data = json.loads(base64.urlsafe_b64decode(cursor))
        if data["scope"] != scope:
            raise ValueError()
        return data
    except Exception as exc:
        raise ValueError("invalid cursor or cursor belongs to a different query") from exc
