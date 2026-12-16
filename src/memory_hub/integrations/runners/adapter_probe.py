"""Synthetic-only checks for locally approved adapters. No project or policy mutation."""
from dataclasses import dataclass
from secrets import token_hex
from threading import Event

from ..collaboration_policy import require


@dataclass(frozen=True)
class ProbeResult:
    status: str
    version: str = ""
    # An echo alone does not establish filesystem isolation or write safety.
    verified_roles: tuple[str, ...] = ()


def check_adapter(adapter, cancel=None, timeout=15):
    cancel = cancel or Event()
    require(0 < timeout <= 60)
    if cancel.is_set():
        return ProbeResult("cancelled")
    marker = token_hex(16)
    try:
        answer, version = adapter.echo("Reply with only this exact string: " + marker, cancel, timeout)
        if cancel.is_set():
            return ProbeResult("cancelled")
        return ProbeResult("reachable" if answer.strip() == marker else "invalid_response", version)
    except TimeoutError:
        return ProbeResult("timeout")
    except PermissionError:
        return ProbeResult("permission_denied")
    except Exception:
        # Never surface provider payloads, command arguments or credentials.
        return ProbeResult("cancelled" if cancel.is_set() else "unavailable")
