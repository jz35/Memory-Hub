"""Stored payload cleanup shared by message writes and unassigned holds."""

from .sanitize import sanitize


def sanitize_value(value):
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if k.lower() in ("token", "password", "api_key", "secret") else sanitize_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_value(v) for v in value]
    return sanitize(value) if isinstance(value, str) else value
