"""Parse CLI stream-json separately from Claude transcript JSONL."""

import json
from collections import Counter
from ...collaboration_models import RunnerEvent, RunResult
from ...ingestion.adapters import _visible
from ..collaboration_policy import digest, encode, redact


def classify(text):
    text = text.lower()
    if "402" in text or "balance" in text or "insufficient credit" in text:
        return "balance"
    if any(k in text for k in ("401", "403", "authentication", "invalid api key", "unauthorized")):
        return "authentication"
    return ""


class ClaudeStream:
    def __init__(self, attempt, model, secrets, allowed, expected_session=None):
        self.attempt, self.model, self.secrets, self.allowed = attempt, model, secrets, allowed
        self.expected_session = expected_session
        self.session = None
        self.seq = 0
        self.seen = {}
        self.calls = {}
        self.operations = Counter()
        self.operation_by_call = {}
        self.receipts = {}
        self.stop_reason = ""
        self.final = None
        self.failed = False
        self.reported_unknown_record = False

    def feed(self, line):
        events = []

        def emit(kind, text, key="", call=""):
            for secret in self.secrets:
                if secret:
                    text = text.replace(secret, "[REDACTED]")
            self.seq += 1
            events.append(
                RunnerEvent(
                    self.attempt, key or f"cli:{self.attempt}:{self.seq}", self.seq, kind, redact(text), call
                )
            )

        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError
        except (ValueError, TypeError):
            self.failed = True
            emit("diagnostic", "invalid_record")
            return events
        typ = row.get("type")
        sid = row.get("session_id")
        if row.get("isSidechain") or row.get("isMeta") or typ == "stream_event":
            return []
        if sid and self.session and sid != self.session:
            self.stop_reason = "session_mismatch"
            return []
        if typ == "system" and row.get("subtype") == "init":
            if not sid or (self.expected_session and sid != self.expected_session):
                self.stop_reason = "session_mismatch"
            elif row.get("model") != self.model:
                self.stop_reason = "model_mismatch"
            elif not self.stop_reason:
                self.session = sid
            return []
        if typ == "result":
            if self.final is not None:
                self.failed = True
            self.final = row
            if row.get("permission_denials"):
                self.stop_reason = "permission"
            if row.get("is_error") is not False or row.get("subtype") != "success":
                self.stop_reason = self.stop_reason or classify(str(row.get("result"))) or "cli_error"
            summary = row.get("result")
            if not isinstance(summary, str) or not summary.strip() or not _visible("assistant", summary):
                self.failed = True
                summary = "invalid_result"
            emit("result", self.stop_reason or summary)
            usage = row.get("usage")
            if isinstance(usage, dict):
                emit(
                    "usage",
                    encode(
                        {k: usage[k] for k in ("input_tokens", "output_tokens") if type(usage.get(k)) is int}
                    ),
                )
            return events
        if typ not in ("assistant", "user"):
            if not self.reported_unknown_record:
                emit("diagnostic", "unknown_record")
                self.reported_unknown_record = True
            return events
        msg = row.get("message") or {}
        if self.final is not None or not self.session or not isinstance(msg, dict):
            self.stop_reason = "invalid_sequence"
            return []
        if typ == "assistant" and msg.get("model") == "<synthetic>":
            # CLI diagnostics have no model output and must never count as proof.
            self.stop_reason = classify(str(msg.get("content", ""))) or "cli_error"
            return []
        # Only this pinned CLI profile reports a shorter name on assistant events.
        # The initialization event above must still match the exact configured model.
        short_reply = self.model == "deepseek-flash[1m]" and msg.get("model") == "deepseek-flash"
        if typ == "assistant" and msg.get("model") not in (None, self.model) and not short_reply:
            self.stop_reason = "model_mismatch"
            return []
        blocks = msg.get("content", [])
        if isinstance(blocks, str):
            blocks = [dict(type="text", text=blocks)]
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                self.failed = True
                continue
            kind = block.get("type")
            if kind in ("thinking", "redacted_thinking", "analysis"):
                continue
            key = f"{row['uuid']}:{index}" if row.get("uuid") else ""
            fingerprint = digest(block)
            if key:
                if self.seen.setdefault(key, fingerprint) != fingerprint:
                    self.stop_reason = "event_conflict"
                    continue
                if self.seen.get(("sent", key)):
                    continue
                self.seen["sent", key] = True
            if kind == "text":
                text = block.get("text")
                if typ == "assistant" and isinstance(text, str) and _visible("assistant", text):
                    emit("assistant", text, key)
            elif (kind, typ) in (("tool_use", "assistant"), ("tool_result", "user")):
                start = kind == "tool_use"
                call = block.get("id" if start else "tool_use_id")
                if not call:
                    self.failed = True
                    emit("diagnostic", "orphan_tool")
                    continue
                table = self.calls if start else self.receipts
                if call in table:
                    if table[call] != fingerprint:
                        self.stop_reason = "event_conflict"
                    continue
                table[call] = fingerprint
                if start and block.get("name") not in self.allowed:
                    self.stop_reason = "permission"
                    emit("diagnostic", "unauthorized_tool", key, call)
                    continue
                elif start:
                    if not isinstance(block.get("input"), dict):
                        self.failed = True
                    operation = block["name"].removeprefix("mcp__hub__"), digest(block.get("input", {}))
                    self.operation_by_call[call] = operation
                    self.operations[operation] += 1
                    evidence = dict(name=block["name"], input=block.get("input"))
                else:
                    content = block.get("content")
                    if isinstance(content, list):
                        content = [
                            b["text"]
                            for b in content
                            if isinstance(b, dict)
                            and b.get("type") == "text"
                            and isinstance(b.get("text"), str)
                            and _visible("tool", b["text"])
                        ]
                    if (
                        not isinstance(content, (list, str))
                        or not content
                        or block.get("is_error", False) is not False
                    ):
                        self.failed = True
                    evidence = dict(
                        content=content if isinstance(content, (list, str)) else "",
                        is_error=bool(block.get("is_error")),
                    )
                if not start and call not in self.calls:
                    emit("diagnostic", "unmatched_result", call=call)
                emit("tool_call" if start else "tool_result", encode(evidence), key, call)
            else:
                emit("diagnostic", "unknown_block")
        return events

    def result(self, code, stderr=""):
        reason = self.stop_reason or stderr
        if not reason:
            if code != 0:
                reason = "process_error"
            elif not self.session or self.final is None:
                reason = "missing_result"
            elif self.failed or self.calls.keys() != self.receipts.keys():
                reason = "invalid_evidence"
        return RunResult(code, bool(reason), reason or "success", "", 0, not reason)
