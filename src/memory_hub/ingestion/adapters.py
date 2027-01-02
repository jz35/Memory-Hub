"""Explicit supported formats. Unknown events never become user messages."""

import json
import re

from ..models import Event
from .oversized_records import absolute_cwd

CURSOR_PARSER_VERSION = 2
NON_DIALOGUE_TAGS = frozenset({
    'analysis', 'reasoning', 'thinking', 'redacted_thinking', 'private', 'hidden',
    'system', 'developer', 'metadata', 'tool', 'tool_call', 'tool_use', 'tool_result',
    'function', 'function_call', 'function_call_output',
})


def _mapped_field(record, field):
    for key in field.split('.'):
        if not isinstance(record, dict):
            return None
        record = record.get(key)
    return record


def parse_custom_record(raw, spec):
    """Parse one explicitly mapped visible message without inheriting record metadata."""
    record = _json_record(raw.decode('utf-8-sig'))
    visible = spec.get('visible_when')
    if visible:
        value = _mapped_field(record, visible['field'])
        expected = visible['equals']
        if type(value) is not type(expected) or value != expected:
            return None
    for key in ('channel', 'visibility', 'type'):
        marker = record.get(key)
        if isinstance(marker, str) and marker.casefold() in NON_DIALOGUE_TAGS:
            return None
    if any(record.get(key) is True for key in ('hidden', 'is_hidden', 'isSidechain', 'is_sidechain')):
        return None

    values = {key: _mapped_field(record, field) for key, field in spec['fields'].items()}
    role = values['role']
    role = spec['roles'].get(role) if isinstance(role, str) else None
    session, text = values['session_id'], values['text']
    if (not role or not isinstance(session, str) or not session.strip() or len(session) > 512
            or '\0' in session or not isinstance(text, str) or not text.strip()):
        return None
    cwd = values.get('cwd', record.get('cwd'))
    if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 4096 or not absolute_cwd(cwd)):
        return None
    if spec['source']['routing'] == 'cwd' and not cwd:
        return None
    native = values.get('message_id')
    if native is not None and (not isinstance(native, str) or not native.strip() or len(native) > 512 or '\0' in native):
        return None
    timestamp = values.get('timestamp')
    return Event(role=role, text=text, native_id=native or '', session_id=session, cwd=cwd or '',
                 timestamp=timestamp if isinstance(timestamp, str) and len(timestamp) <= 100 else '')


def normalize_cursor_text(role: str, text: str) -> str:
    """Unwrap the verified client envelope, preserving literal markup inside the request."""
    if role != "user":
        return text
    envelope = re.fullmatch(
        r"(?:<timestamp>[^<>\r\n]*</timestamp>\s*)?<user_query>([\s\S]*)</user_query>",
        text.strip(),
    )
    return envelope.group(1).strip() if envelope else text


_INJECTIONS = (
    "<environment_context>",
    "<turn_aborted>",
    "<recommended_plugins>",
    "<memory_hub_context>",
    "<system_reminder>",
)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(x.get("text", ""))
            for x in content
            if isinstance(x, dict) and x.get("type", "text") in ("text", "input_text", "output_text")
        )
    return ""


def _visible(role, text, **kwargs):
    if role not in ("user", "assistant", "tool") or not text.strip():
        return None
    if text.lstrip().startswith(_INJECTIONS):
        return None
    return Event(role=role, text=text.strip(), **kwargs)


def session_lineage(payload: dict) -> tuple[str, str, str]:
    """Parent thread id, session kind and short agent label from a Codex session_meta payload."""
    parent = str(payload.get("parent_thread_id") or "")
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    if not isinstance(subagent, dict):
        return parent, "main", ""
    spawn = subagent.get("thread_spawn")
    if isinstance(spawn, dict):
        parent = str(spawn.get("parent_thread_id") or parent)
        label = str(spawn.get("agent_nickname") or spawn.get("agent_path") or "")
        return parent, "subagent", label[:200]
    if subagent.get("other") == "guardian" or payload.get("thread_source") == "guardian_review":
        return parent, "guardian", "guardian"
    if payload.get("thread_source") == "subagent":
        return parent, "subagent", ""
    return parent, "main", ""


def _json_record(raw: str | bytes) -> dict:
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid JSON record") from exc
    if not isinstance(obj, dict):
        raise ValueError("JSON record must be an object")
    return obj


def claude_context(obj: dict) -> tuple[str, str]:
    if obj.get("type") not in ("user", "assistant") or obj.get("isSidechain"):
        return "", ""
    sid, cwd = obj.get("sessionId"), obj.get("cwd")
    if isinstance(sid, str) and sid and "\0" not in sid and isinstance(cwd, str) and absolute_cwd(cwd):
        return sid, cwd
    return "", ""


def read_claude_cwd(path):
    """Return the first verified working directory or the discovery state of an unreadable prefix."""
    # Queue and file history records can precede the first message with a working directory.
    remaining = 256 * 1024
    invalid = False
    with path.open("rb") as stream:
        for _ in range(64):
            raw = stream.readline(remaining + 1)
            if len(raw) > remaining:
                break
            if not raw.endswith(b"\n"):
                return "", "invalid" if invalid else "pending"
            remaining -= len(raw)
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except (ValueError, RecursionError):
                invalid = True
                continue
            if not isinstance(record, dict):
                invalid = True
                continue
            _, cwd = claude_context(record)
            if cwd:
                return cwd, "matched"
    return "", "invalid" if invalid else "metadata_limit"


def parse_claude_record(raw: str | bytes) -> list[Event]:
    obj = _json_record(raw)
    role = obj.get("type")
    if role not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta"):
        return []
    sid, cwd = claude_context(obj)
    uid = obj.get("uuid")
    message = obj.get("message")
    if not (sid and isinstance(uid, str) and uid and "\0" not in uid
            and isinstance(message, dict) and message.get("role") == role):
        raise ValueError("Claude Code message is missing its identity, working directory or role")
    content = message.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        raise ValueError("invalid Claude Code message content")
    events = []
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        fields = dict(native_id=f"{uid}:{index}", timestamp=str(obj.get("timestamp") or ""),
                      session_id=sid, cwd=cwd)
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            event = _visible(role, block["text"], **fields)
            if event:
                events.append(event)
        elif kind == "tool_use" and role == "assistant":
            events.append(Event(
                role="tool", text=json.dumps(block.get("input", {}), ensure_ascii=False, sort_keys=True),
                evidence={"tool_name": block.get("name"), "call_id": block.get("id"), "status": "invoked"},
                **fields,
            ))
        elif kind == "tool_result" and role == "user":
            events.append(Event(
                role="tool", text=_text(block.get("content")),
                evidence={"call_id": block.get("tool_use_id"),
                          "status": "failed" if block.get("is_error") else "output_recorded"},
                **fields,
            ))
    return events


def parse_record(tool: str, raw: str) -> Event | None:
    if tool not in ("codex", "cursor"):
        raise ValueError("unsupported tool; supported tools: codex, cursor")
    obj = _json_record(raw)
    typ, ts = obj.get("type"), str(obj.get("timestamp") or "")
    if tool == "codex":
        payload = obj.get("payload", {})
        if not isinstance(payload, dict):
            return None
        if typ in ("session_meta", "turn_context"):
            parent, kind, label = session_lineage(payload) if typ == "session_meta" else ("", "main", "")
            return Event(
                session_id=str(payload.get("id", "")) if typ == "session_meta" else "",
                cwd=str(payload.get("cwd", "")),
                parent_session_id=parent,
                kind=kind,
                agent_label=label,
            )
        if typ == "response_item":
            kind = payload.get("type")
            if kind == "message":
                if payload.get("channel") in ("analysis", "reasoning"):
                    return None
                return _visible(
                    payload.get("role"),
                    _text(payload.get("content")),
                    native_id=str(payload.get("id") or ""),
                    timestamp=ts,
                )
            if kind in ("function_call", "custom_tool_call"):
                return Event(
                    role="tool",
                    text=str(payload.get("arguments") or payload.get("input") or ""),
                    native_id=str(payload.get("call_id") or "") + ":call",
                    timestamp=ts,
                    evidence={
                        "tool_name": payload.get("name"),
                        "call_id": payload.get("call_id"),
                        "status": "invoked",
                    },
                )
            if kind in ("function_call_output", "custom_tool_call_output"):
                return Event(
                    role="tool",
                    text=_text(payload.get("output")) or str(payload.get("output", "")),
                    native_id=str(payload.get("call_id") or "") + ":output",
                    timestamp=ts,
                    evidence={"call_id": payload.get("call_id"), "status": "output_recorded"},
                )
            if kind in ("reasoning", "additional_tools", "agent_message", "compaction", "configuration_update"):
                return None  # hidden reasoning, tool declarations, inter-agent transport, encrypted compaction
            raise ValueError("unsupported Codex response_item subtype; source format needs an adapter update")
        if typ in ("item.completed", "item.started", "item.updated"):
            item = obj.get("item", {})
            kind = item.get("type")
            if typ != "item.completed":
                return None  # never index unfinished streaming snapshots
            if kind in ("agent_message", "user_message"):
                return _visible(
                    "assistant" if kind == "agent_message" else "user",
                    _text(item.get("text")),
                    native_id=str(item.get("id") or ""),
                    timestamp=ts,
                )
            if kind == "command_execution":
                code = item.get("exit_code")
                return Event(
                    role="tool",
                    text=str(item.get("aggregated_output") or ""),
                    native_id=str(item.get("id") or ""),
                    timestamp=ts,
                    evidence={
                        "tool_name": "shell",
                        "command": item.get("command"),
                        "exit_code": code,
                        "status": "succeeded" if code == 0 else "failed" if code is not None else "unknown",
                    },
                )
        if typ in (
            "event_msg",
            "world_state",
            "token_usage_record",
            "inter_agent_communication_metadata",
            "compacted",
        ):
            return None  # metadata or duplicate transport representation in verified rollout
        raise ValueError("unsupported Codex record type; source format needs an adapter update")
    if typ == "turn_ended":
        return None
    msg = obj.get("message", obj)
    if not isinstance(msg, dict):
        return None
    role = msg.get("role") or obj.get("role") or (typ if typ in ("user", "assistant", "tool") else "")
    if role not in ("user", "assistant", "tool", "system", "developer"):
        raise ValueError("unsupported Cursor record schema; expected a visible role and message")
    return _visible(
        role,
        normalize_cursor_text(role, _text(msg.get("content") or msg.get("text"))),
        native_id=str(obj.get("uuid") or obj.get("id") or ""),
        timestamp=ts,
        cwd=str(obj.get("cwd") or ""),
        session_id=str(obj.get("session_id") or ""),
    )


def parse_cursor_text(text: str) -> list[Event]:
    """Cursor agent-transcripts text export: user:/assistant: at line starts."""
    matches = list(re.finditer(r"(?m)^(user|assistant):\s*$", text))
    if not matches and text.strip():
        raise ValueError("unsupported Cursor text: expected user:/assistant: transcript")
    result = []
    for index, match in enumerate(matches):
        body = text[
            match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(text)
        ].strip()
        body = normalize_cursor_text(match.group(1), body)
        event = _visible(match.group(1), body)
        if event:
            # Position identity is deliberate: repeated same text is a different message.
            event.native_id = f"text:{index}"
            result.append(event)
    return result
