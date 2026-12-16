"""Display labels for stored conversations and Cursor transcript folders."""

import os
from collections.abc import Iterable
from pathlib import Path
import re

from ..ingestion.adapters import normalize_cursor_text

_TITLE_LIMIT = 80
_SKIP_PREFIXES = (
    "# AGENTS.md instructions",
    "<external_",
    "<environment_context>",
    "<INSTRUCTIONS>",
    "The following is the Codex agent history",
    "text(await tools.",
    "text((await tools.",
    "const r = await tools.",
    "const results = await ",
)
_INTERNAL_LINE = re.compile(r"^\[\d+\] ")
_HISTORY_USER = re.compile(r"^\[\d+\][ \t]+user:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
_HISTORY_PREFIX = "The following is the Codex agent history"
_CHILD_LIMIT = 12


def meaningful_line(text: str) -> str | None:
    """First user sentence that is not an injected instruction or tool transcript."""
    return _title_line(text)


def session_title(
    messages: Iterable[tuple[str, str, str | None]], *, kind="main", agent_label=""
) -> tuple[str, str]:
    """Choose a title from messages in ingestion order, with their source."""
    assistant = resume = None
    call_ids = set()
    ungrouped = 0
    for index, (role, text, call_id) in enumerate(messages):
        if role == "user":
            if title := meaningful_line(text):
                return title, "user"
            if index == 0 and text.lstrip().startswith(_HISTORY_PREFIX):
                for request in reversed(_HISTORY_USER.findall(text)):
                    if resume := meaningful_line(request):
                        break
        elif role == "assistant" and assistant is None:
            assistant = meaningful_line(text)
        elif role == "tool":
            if call_id:
                call_ids.add(call_id)
            else:
                ungrouped += 1
    if kind == "subagent":
        label = agent_label.rsplit("/", 1)[-1] if agent_label.startswith("/") else agent_label
        return (f"子任务：{label}" if label else "子任务"), "subagent"
    if resume:
        return f"续：{resume}", "resume"
    if assistant:
        return assistant, "assistant"
    return f"工具执行记录（{len(call_ids) + ungrouped} 次调用）", "fallback"


def _title_line(text: str) -> str | None:
    stripped = normalize_cursor_text("user", text).strip()
    if not stripped or _skipped(stripped):
        return None
    for raw in stripped.splitlines():
        line = " ".join(raw.split())
        if not line or _skipped(line):
            continue
        if len(line) > _TITLE_LIMIT:
            return line[:_TITLE_LIMIT].rstrip() + "…"
        return line
    return None


def _skipped(text: str) -> bool:
    return text.startswith(_SKIP_PREFIXES) or _INTERNAL_LINE.match(text) is not None


def cursor_slug(path: str) -> str:
    """Cursor's project folder name for a Windows or POSIX path."""
    text = path.replace("/", "\\")
    if len(text) >= 2 and text[1] == ":":
        text = text[0].lower() + text[2:]
    return text.replace("\\", "-").strip("-")


def cursor_transcript_candidates(paths: list[str], projects_root: Path) -> list[dict]:
    """Suggest agent-transcripts directories for the project's own folders."""
    root = Path(projects_root)
    names = sorted(entry.name for entry in root.iterdir() if entry.is_dir()) if root.is_dir() else []
    result = []
    seen = set()
    for path in paths:
        slug = cursor_slug(path)
        if not slug:
            continue
        exact_name = next((name for name in names if name.casefold() == slug.casefold()), "")
        exact = root / (exact_name or slug) / "agent-transcripts"
        _add(result, seen, exact, "这个项目目录", exact.is_dir())
        prefix = (exact_name or slug).casefold() + "-"
        children = []
        for name in names:
            if name.casefold() == slug.casefold() or not name.casefold().startswith(prefix):
                continue
            candidate = root / name / "agent-transcripts"
            if candidate.is_dir():
                children.append(candidate)
        children.sort(key=lambda item: (len(item.parent.name), item.parent.name))
        for candidate in children[:_CHILD_LIMIT]:
            _add(result, seen, candidate, "单独打开的子目录", True)
    return result


def _add(result: list[dict], seen: set[str], path: Path, label: str, exists: bool) -> None:
    key = os.path.normcase(str(path))
    if key in seen:
        return
    seen.add(key)
    result.append({"path": str(path), "label": label, "exists": exists})
