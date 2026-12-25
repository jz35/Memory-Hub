"""Offline replay and sequence parity helpers for verifying migrated capture adapters."""

from ..domain.contracts import AdapterSource, CapturedEvent, Checkpoint
from .ports import CaptureAdapter


def collect_adapter_events(
    adapter: CaptureAdapter,
    source: AdapterSource,
    *,
    max_bytes: int = 512 * 1024,
) -> tuple[list[CapturedEvent], dict[str, Checkpoint], list[dict]]:
    """Read all enumerated sessions offline without touching any production database."""
    events: list[CapturedEvent] = []
    checkpoints: dict[str, Checkpoint] = {}
    diagnostics: list[dict] = []
    for session in adapter.enumerate(source):
        cp: Checkpoint | None = None
        while True:
            batch = adapter.read(source, session, cp, max_bytes=max_bytes)
            events.extend(batch.events)
            diagnostics.extend(batch.diagnostics)
            cp = batch.candidate_checkpoint
            if not batch.has_more:
                break
        checkpoints[session.source_key] = cp
    return events, checkpoints, diagnostics


def compare_event_sequences(
    expected: list[tuple[str, str, str]],
    actual: list[CapturedEvent],
) -> dict:
    """Compare ordered (native_session_id, role, content) sequences for offline parity."""
    got = [(e.native_session_id, e.role, e.content) for e in actual]
    missing = [item for item in expected if item not in got]
    extra = [item for item in got if item not in expected]
    order_mismatches = 0
    if not missing and not extra and len(got) == len(expected) and got != expected:
        order_mismatches = sum(1 for a, b in zip(got, expected, strict=True) if a != b)
    return {
        "matched": got == expected,
        "expected_count": len(expected),
        "actual_count": len(got),
        "missing": missing,
        "extra": extra,
        "order_mismatches": order_mismatches,
    }
