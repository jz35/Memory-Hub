"""Modular monolith bounded contexts introduced incrementally in v0.8.0."""

BOUNDED_CONTEXTS: tuple[str, ...] = (
    "agents",
    "projects",
    "memory",
    "handoff",
    "collaboration",
    "sync",
    "settings",
)
