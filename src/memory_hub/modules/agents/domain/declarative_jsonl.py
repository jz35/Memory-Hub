"""Declarative versioned JSONL adapter config validator and precompiled record extractor."""

from dataclasses import dataclass
from pathlib import PureWindowsPath
import re

NON_DIALOGUE_TAGS: frozenset[str] = frozenset({
    "analysis", "reasoning", "thinking", "redacted_thinking", "private", "hidden",
    "system", "developer", "metadata", "tool", "tool_call", "tool_use", "tool_result",
    "function", "function_call", "function_call_output",
})

FORBIDDEN_CONFIG_KEYS: frozenset[str] = frozenset({
    "command", "shell", "script", "eval", "exec", "python",
    "expr", "expression", "code", "template", "hook", "subprocess",
})

REQUIRED_FIELDS: frozenset[str] = frozenset({"session_id", "role", "text"})
OPTIONAL_FIELDS: frozenset[str] = frozenset({"cwd", "message_id", "timestamp"})
DEFAULT_MAX_RECORD_BYTES = 4 * 1024 * 1024
MIN_RECORD_BYTES = 1024
MAX_RECORD_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_FILES = 10000

_FIELD_PATH_RE = re.compile(r"[\w-]+(?:\.[\w-]+){0,7}")
_AGENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_FORBIDDEN_SELECTOR_TOKENS = ("$(", "`", ";", "|")


@dataclass(frozen=True)
class CompiledFieldPath:
    """Precompiled nested object key lookup tuple."""

    parts: tuple[str, ...]

    def extract(self, record: dict):
        current = record
        for part in self.parts:
            if not isinstance(current, dict):
                return None
            current = current.get(part)
        return current


@dataclass(frozen=True)
class CompiledVisibleRule:
    """Precompiled exact-match visibility filter."""

    path: CompiledFieldPath
    equals: bool | str


@dataclass(frozen=True)
class CompiledJsonlConfig:
    """Validated, precompiled declarative JSONL capture configuration."""

    version: int
    agent_id: str
    name: str
    root: str
    routing: str  # "cwd" | "dedicated_root"
    fields: dict[str, CompiledFieldPath]
    roles: dict[str, str]
    visible_when: CompiledVisibleRule | None = None
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES
    max_files: int = DEFAULT_MAX_FILES


def _reject_forbidden_keys(obj) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key.casefold() in FORBIDDEN_CONFIG_KEYS:
                raise ValueError(f"forbidden executable config key: {key}")
            _reject_forbidden_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            _reject_forbidden_keys(item)


def _check_keys(obj, required: set[str], optional: set[str] | None = None) -> dict:
    if not isinstance(obj, dict):
        raise ValueError("configuration section must be an object")
    keys = set(obj.keys())
    if not required <= keys:
        raise ValueError(f"missing required config keys: {sorted(required - keys)}")
    extra = keys - required - (optional or set())
    if extra:
        raise ValueError(f"unsupported config keys: {sorted(extra)}")
    return obj


def _compile_field_path(value) -> CompiledFieldPath:
    if not isinstance(value, str) or not 0 < len(value) <= 200:
        raise ValueError("field path must be a non-empty string up to 200 chars")
    if any(tok in value for tok in _FORBIDDEN_SELECTOR_TOKENS):
        raise ValueError("shell or expression syntax is forbidden in field paths")
    if not _FIELD_PATH_RE.fullmatch(value):
        raise ValueError(f"invalid field selector path: {value!r}")
    return CompiledFieldPath(tuple(value.split(".")))


def _validate_root_string(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096 or "\0" in value:
        raise ValueError("source.root must be a valid non-empty path string")
    if value.startswith(("\\\\", "//")):
        raise ValueError("source.root must be a local path, not a network share")
    is_abs = value.startswith("/") or bool(PureWindowsPath(value).drive)
    if not is_abs:
        raise ValueError("source.root must be an absolute path")
    return value


def validate_declarative_jsonl_config(spec: dict) -> CompiledJsonlConfig:
    """Validate and precompile a declarative version-1 JSONL agent configuration."""
    if not isinstance(spec, dict):
        raise ValueError("declarative JSONL config must be a JSON object")
    _reject_forbidden_keys(spec)
    top = _check_keys(
        spec,
        {"version", "agent_id", "name", "source", "fields", "roles"},
        {"visible_when"},
    )
    if type(top["version"]) is not int or top["version"] != 1:
        raise ValueError("only declarative JSONL config version 1 is supported")
    agent_id = top["agent_id"]
    if not isinstance(agent_id, str) or not _AGENT_ID_RE.fullmatch(agent_id):
        raise ValueError("invalid agent_id; expected lowercase slug up to 64 chars")
    name = top["name"]
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name.strip()) > 100
        or any(ord(ch) < 32 for ch in name)
    ):
        raise ValueError("name must be 1-100 printable characters")

    source = _check_keys(
        top["source"],
        {"format", "root", "routing"},
        {"max_record_bytes", "max_files"},
    )
    if source["format"] != "jsonl":
        raise ValueError("source.format must be 'jsonl'")
    routing = source["routing"]
    if routing not in ("cwd", "dedicated_root"):
        raise ValueError("source.routing must be 'cwd' or 'dedicated_root'")
    root = _validate_root_string(source["root"])

    max_record_bytes = source.get("max_record_bytes", DEFAULT_MAX_RECORD_BYTES)
    if type(max_record_bytes) is not int or not MIN_RECORD_BYTES <= max_record_bytes <= MAX_RECORD_BYTES:
        raise ValueError(f"max_record_bytes must be between {MIN_RECORD_BYTES} and {MAX_RECORD_BYTES}")
    max_files = source.get("max_files", DEFAULT_MAX_FILES)
    if type(max_files) is not int or not 1 <= max_files <= DEFAULT_MAX_FILES:
        raise ValueError(f"max_files must be between 1 and {DEFAULT_MAX_FILES}")

    raw_fields = _check_keys(top["fields"], set(REQUIRED_FIELDS), set(OPTIONAL_FIELDS))
    compiled_fields = {key: _compile_field_path(path) for key, path in raw_fields.items()}
    if routing == "cwd" and "cwd" not in compiled_fields:
        raise ValueError("shared 'cwd' routing requires fields.cwd")

    roles = top["roles"]
    if not isinstance(roles, dict) or not 1 <= len(roles) <= 32:
        raise ValueError("roles must map 1-32 source role labels")
    normalized_roles: dict[str, str] = {}
    for src_role, dst_role in roles.items():
        if (
            not isinstance(src_role, str)
            or not 0 < len(src_role) <= 100
            or "\0" in src_role
            or src_role.strip().casefold() in NON_DIALOGUE_TAGS
            or dst_role not in ("user", "assistant")
        ):
            raise ValueError("roles may only map visible labels to 'user' or 'assistant'")
        normalized_roles[src_role] = dst_role

    visible_rule = None
    if "visible_when" in top:
        vw = _check_keys(top["visible_when"], {"field", "equals"})
        equals = vw["equals"]
        if not (type(equals) is bool or (isinstance(equals, str) and 0 < len(equals) <= 100)):
            raise ValueError("visible_when.equals must be a boolean or short non-empty string")
        visible_rule = CompiledVisibleRule(path=_compile_field_path(vw["field"]), equals=equals)

    return CompiledJsonlConfig(
        version=1,
        agent_id=agent_id,
        name=name.strip(),
        root=root,
        routing=routing,
        fields=compiled_fields,
        roles=normalized_roles,
        visible_when=visible_rule,
        max_record_bytes=max_record_bytes,
        max_files=max_files,
    )


def _is_abs_cwd(value: str) -> bool:
    return value.startswith("/") or bool(PureWindowsPath(value).drive)


def extract_jsonl_record(record: dict, compiled: CompiledJsonlConfig) -> dict | None:
    """Apply precompiled selectors to one decoded JSON object without dynamic evaluation."""
    if not isinstance(record, dict):
        raise ValueError("JSON record must be an object")
    if compiled.visible_when is not None:
        observed = compiled.visible_when.path.extract(record)
        if type(observed) is not type(compiled.visible_when.equals) or observed != compiled.visible_when.equals:
            return None
    for marker_key in ("channel", "visibility", "type"):
        marker = record.get(marker_key)
        if isinstance(marker, str) and marker.casefold() in NON_DIALOGUE_TAGS:
            return None
    if any(record.get(flag) is True for flag in ("hidden", "is_hidden", "isSidechain", "is_sidechain")):
        return None

    values = {key: path.extract(record) for key, path in compiled.fields.items()}
    raw_role = values["role"]
    role = compiled.roles.get(raw_role) if isinstance(raw_role, str) else None
    session_id = values["session_id"]
    text = values["text"]
    if (
        not role
        or not isinstance(session_id, str)
        or not session_id.strip()
        or len(session_id) > 512
        or "\0" in session_id
        or not isinstance(text, str)
        or not text.strip()
    ):
        return None

    cwd = values.get("cwd", record.get("cwd"))
    if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 4096 or not _is_abs_cwd(cwd)):
        return None
    if compiled.routing == "cwd" and not cwd:
        return None

    native_id = values.get("message_id")
    if native_id is not None and (
        not isinstance(native_id, str) or not native_id.strip() or len(native_id) > 512 or "\0" in native_id
    ):
        return None

    timestamp = values.get("timestamp")
    return {
        "role": role,
        "text": text,
        "session_id": session_id,
        "cwd": cwd or "",
        "native_id": native_id or "",
        "timestamp": timestamp if isinstance(timestamp, str) and len(timestamp) <= 100 else None,
    }
