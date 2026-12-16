"""Shared locked store reads for MCP tools and the admin status endpoint."""

import json

from ..runtime import ServiceUnavailable


def read_store(runtime, method, *args, **kwargs):
    if runtime is None:
        raise ServiceUnavailable()
    store = runtime.store
    with store.lock:
        result = getattr(store, method)(*args, **kwargs)
    if len(json.dumps(result, ensure_ascii=False)) > 200000:
        raise ValueError("result metadata too large; narrow the query or lower limit")
    return result
