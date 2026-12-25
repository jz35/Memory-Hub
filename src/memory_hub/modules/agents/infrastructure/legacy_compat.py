"""Compatibility mappings between legacy Source/checkpoint dicts and v0.8.0 contracts."""

from pathlib import Path

from ....models import Source
from ..domain.contracts import AdapterSource, Checkpoint


def legacy_source_key(tool: str, path: str | Path) -> str:
    """Match Collector.key(source, path) exactly for existing checkpoints."""
    return f"{tool}:{Path(path).resolve()}"


def from_legacy_source(source: Source) -> AdapterSource:
    """Convert a legacy models.Source dataclass into an AdapterSource."""
    filt: tuple[str, ...] | None = None
    if isinstance(source.project_filter, str):
        filt = (source.project_filter,)
    elif isinstance(source.project_filter, tuple):
        filt = source.project_filter
    options = {"custom_spec": dict(source.custom_spec)} if source.custom_spec else {}
    return AdapterSource(
        agent_id=source.tool,
        path=source.path,
        source_id=legacy_source_key(source.tool, source.path),
        project_id=source.project_id,
        enabled=source.enabled,
        project_filter=filt,
        authorized_root=source.authorized_root,
        root_identity=source.root_identity,
        options=options,
    )


def to_legacy_source(adapter_source: AdapterSource) -> Source:
    """Convert an AdapterSource back to a legacy models.Source dataclass."""
    custom_spec = adapter_source.options.get("custom_spec")
    return Source(
        tool=adapter_source.agent_id,
        path=adapter_source.path,
        project_id=adapter_source.project_id,
        enabled=adapter_source.enabled,
        project_filter=adapter_source.project_filter,
        authorized_root=adapter_source.authorized_root,
        root_identity=adapter_source.root_identity,
        custom_spec=custom_spec,
    )


def checkpoint_from_legacy_dict(
    source_key: str,
    adapter_id: str,
    legacy_cp: dict | None,
    *,
    default_version: int = 1,
) -> Checkpoint | None:
    """Wrap an existing SQLite checkpoint JSON dict without mutating its stored schema."""
    if not legacy_cp:
        return None
    cursor = {
        k: v
        for k, v in legacy_cp.items()
        if k not in ("offset", "generation", "prefix_hash", "identity", "parser_version")
    }
    return Checkpoint(
        source_key=source_key,
        adapter_id=adapter_id,
        cursor_version=int(legacy_cp.get("parser_version", default_version)),
        offset=int(legacy_cp.get("offset", 0)),
        generation=int(legacy_cp.get("generation", 0)),
        prefix_hash=str(legacy_cp.get("prefix_hash", "")),
        identity=str(legacy_cp.get("identity", "")),
        cursor=cursor,
    )


def checkpoint_to_legacy_dict(checkpoint: Checkpoint) -> dict:
    """Serialize a Checkpoint back into the legacy Collector checkpoint dict shape."""
    return {
        **dict(checkpoint.cursor),
        "offset": checkpoint.offset,
        "generation": checkpoint.generation,
        "prefix_hash": checkpoint.prefix_hash,
        "identity": checkpoint.identity,
        "parser_version": checkpoint.cursor_version,
    }
