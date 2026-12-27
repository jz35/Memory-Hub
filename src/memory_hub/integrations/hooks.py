"""Stdlib-only lifecycle hook bridge for Codex, Claude Code, Cursor and Antigravity.

Keep this module free of third-party imports so hook subprocesses stay fast
and fail open even when the Memory Hub local service is offline.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

_EVENT_MAP = {
    "sessionstart": "session_start",
    "session_start": "session_start",
    "userpromptsubmit": "prompt_submit",
    "beforesubmitprompt": "prompt_submit",
    "preinvocation": "prompt_submit",
    "prompt_submit": "prompt_submit",
    "posttooluse": "post_tool_use",
    "post_tool_use": "post_tool_use",
    "precompact": "pre_compact",
    "pre_compact": "pre_compact",
    "stop": "stop",
    "afteragentresponse": "stop",
    "sessionend": "session_end",
    "session_end": "session_end",
}
_CURSOR_EVENTS = {"sessionstart", "beforesubmitprompt", "afteragentresponse", "sessionend"}
_WRITE_EVENTS = {"stop", "post_tool_use", "pre_compact", "session_end"}
_MAX_SPOOL_LINES = 500
_MAX_SPOOL_BYTES = 2 * 1024 * 1024
_MAX_LOG_BYTES = 256 * 1024


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_path(value: str) -> str:
    if not value:
        return ""
    try:
        resolved = str(Path(value).resolve())
    except OSError:
        resolved = os.path.abspath(value)
    text = resolved.replace("\\", "/").rstrip("/")
    if os.name == "nt" and len(text) >= 2 and text[1] == ":":
        text = text.lower()
    return text


def detect_tool(raw: dict, explicit: str = "auto") -> str:
    if explicit and explicit != "auto":
        return explicit.lower()
    if any(k in raw for k in ("hookEventName", "conversationId", "workspacePaths", "invocationNum", "artifactDirectoryPath")):
        return "antigravity"
    event_name = str(raw.get("hook_event_name") or raw.get("event") or "").strip().lower()
    if (
        event_name in _CURSOR_EVENTS
        or "workspace_roots" in raw
        or "generation_id" in raw
        or ("conversation_id" in raw and "session_id" not in raw)
    ):
        return "cursor"
    if str(raw.get("tool_hint") or "").lower() in ("claude", "codex", "cursor", "antigravity"):
        return str(raw["tool_hint"]).lower()
    if os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    return "codex"


def normalize_hook_payload(raw: dict, tool: str = "auto", *, mode: str | None = None, max_tokens: int | None = None) -> dict | None:
    """Normalize Codex, Claude Code, Cursor or Antigravity stdin JSON into the Hub hook schema."""
    if not isinstance(raw, dict):
        return None
    original_event = str(raw.get("hook_event_name") or raw.get("hookEventName") or raw.get("event") or "").strip()
    canonical = _EVENT_MAP.get(original_event.lower())
    if not canonical:
        return None
    resolved_tool = detect_tool(raw, tool)
    if (
        resolved_tool == "antigravity"
        and original_event.lower() == "preinvocation"
        and isinstance(raw.get("invocationNum"), int)
        and raw["invocationNum"] > 0
    ):
        return None

    raw_roots = raw.get("workspace_roots") or raw.get("workspacePaths")
    workspace_roots = (
        [str(item).strip() for item in raw_roots if isinstance(item, str) and item.strip()][:10]
        if isinstance(raw_roots, list)
        else []
    )
    cwd = str(raw.get("cwd") or "").strip()
    if not cwd and len(workspace_roots) == 1:
        cwd = workspace_roots[0]
    if not cwd and os.environ.get("CLAUDE_PROJECT_DIR"):
        cwd = os.environ["CLAUDE_PROJECT_DIR"]

    native_session_id = str(
        raw.get("session_id") or raw.get("conversation_id") or raw.get("conversationId") or ""
    ).strip()[:200]
    turn_id = str(raw.get("turn_id") or raw.get("generation_id") or "").strip()[:200]
    prompt = str(raw.get("prompt") or raw.get("user_prompt") or raw.get("lastUserInput") or "").strip()[:4000]
    assistant_message = str(
        raw.get("last_assistant_message") or raw.get("text") or raw.get("response") or ""
    ).strip()[:16000]
    stop_hook_active = bool(raw.get("stop_hook_active") or raw.get("continuationActive"))
    transcript_path = str(raw.get("transcript_path") or raw.get("transcriptPath") or "").strip()[:1024]

    payload: dict = {
        "tool": resolved_tool,
        "event": canonical,
        "original_event_name": original_event,
        "cwd": cwd,
        "workspace_roots": workspace_roots,
        "native_session_id": native_session_id,
        "turn_id": turn_id,
        "prompt": prompt,
        "assistant_message": assistant_message,
        "stop_hook_active": stop_hook_active,
        "transcript_path": transcript_path,
    }
    if canonical == "post_tool_use":
        tool_call = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
        payload["tool_name"] = str(raw.get("tool_name") or tool_call.get("name") or raw.get("tool") or "").strip()[:80]
        tool_input = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else tool_call.get("args")
        if isinstance(tool_input, dict):
            path_val = tool_input.get("file_path") or tool_input.get("path") or tool_input.get("Path") or ""
            if isinstance(path_val, str) and path_val.strip():
                payload["file_path"] = path_val.strip()[:512]
        exit_code = raw.get("exit_code")
        if isinstance(exit_code, int):
            payload["exit_code"] = exit_code
    if mode:
        payload["mode"] = mode
    if isinstance(max_tokens, int) and 100 <= max_tokens <= 4000:
        payload["max_tokens"] = max_tokens

    # Stable idempotency key for replay across offline spooling.
    if canonical in ("stop", "pre_compact"):
        if turn_id:
            payload["idempotency_key"] = f"{canonical}:{native_session_id}:{turn_id}"
        else:
            digest = hashlib.sha256(f"{canonical}|{native_session_id}|{prompt}|{assistant_message}".encode("utf-8")).hexdigest()[:16]
            payload["idempotency_key"] = f"{canonical}:{native_session_id}:{digest}"
    return payload


def format_hook_output(tool: str, original_event: str, canonical_event: str, result: dict) -> dict:
    """Format the Hub hook response back into each client's expected stdout JSON."""
    context = str(result.get("additional_context") or "").strip()
    if tool == "antigravity":
        if canonical_event in ("session_start", "prompt_submit"):
            if not context:
                return {}
            return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
        if canonical_event == "stop" and result.get("decision") == "block" and result.get("reason"):
            return {"decision": "continue", "reason": str(result["reason"])}
        return {}
    if tool == "cursor":
        if canonical_event == "session_start":
            return {"additional_context": context} if context else {}
        if canonical_event == "prompt_submit":
            return {"continue": True, "additional_context": context} if context else {"continue": True}
        return {}
    if canonical_event in ("session_start", "prompt_submit"):
        if not context:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": original_event,
                "additionalContext": context,
            }
        }
    if canonical_event == "stop" and result.get("decision") == "block" and result.get("reason"):
        return {"decision": "block", "reason": str(result["reason"])}
    return {}


def capture_git_snapshot(cwd: str) -> dict:
    """Capture a tiny, fast, lock-free Git summary for stop/pre_compact checkpoints."""
    if not cwd or not Path(cwd).is_dir():
        return {}
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        status_proc = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain=v1", "-b"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=0.4, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if status_proc.returncode != 0:
        return {}
    lines = [line for line in status_proc.stdout.splitlines() if line.strip()]
    branch = ""
    dirty_files: list[str] = []
    for line in lines:
        if line.startswith("## "):
            raw_branch = line[3:].strip()
            branch = raw_branch.split("...", 1)[0].split(" ", 1)[0][:120]
        elif len(line) >= 4:
            dirty_files.append(line[3:].strip()[:260])
    snapshot: dict = {"dirty_count": len(dirty_files)}
    if branch and branch != "HEAD":
        snapshot["branch"] = branch
    if dirty_files:
        snapshot["dirty_files"] = dirty_files[:20]
    try:
        head_proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=0.3, env=env,
        )
        if head_proc.returncode == 0 and head_proc.stdout.strip():
            snapshot["head"] = head_proc.stdout.strip()[:64]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return snapshot


class HookSpool:
    """Bounded local spool and project-overview cache for offline resilience."""

    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "hooks"
        self.spool_path = self.root / "spool.jsonl"
        self.cache_dir = self.root / "cache"
        self.paths_file = self.cache_dir / "paths.json"
        self.log_path = self.root / "hook.log"

    def log(self, message: str) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > _MAX_LOG_BYTES:
                backup = self.root / "hook.log.1"
                backup.unlink(missing_ok=True)
                self.log_path.replace(backup)
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(f"{_utc_now()} {message.strip()[:300]}\n")
        except OSError:
            pass

    def queue_size(self) -> int:
        if not self.spool_path.is_file():
            return 0
        try:
            with self.spool_path.open("r", encoding="utf-8") as stream:
                return sum(1 for line in stream if line.strip())
        except OSError:
            return 0

    def enqueue(self, payload: dict) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            line = json.dumps(payload, ensure_ascii=False) + "\n"
            existing: list[str] = []
            if self.spool_path.is_file():
                existing = [ln for ln in self.spool_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if len(existing) >= _MAX_SPOOL_LINES:
                self.log("spool full; dropping oldest event")
                existing = existing[-(_MAX_SPOOL_LINES - 1) :]
            body = ("\n".join(existing) + ("\n" if existing else "") + line).encode("utf-8")
            if len(body) > _MAX_SPOOL_BYTES:
                self.log("spool byte limit exceeded; event not queued")
                return False
            tmp = self.spool_path.with_suffix(".tmp")
            tmp.write_bytes(body)
            tmp.replace(self.spool_path)
            return True
        except OSError as exc:
            self.log(f"spool write failed: {type(exc).__name__}")
            return False

    def drain(self, post_json, *, max_batch: int = 50) -> dict:
        if not self.spool_path.is_file():
            return {"processed": 0, "deduplicated": 0, "skipped": 0, "remaining": 0}
        try:
            raw_lines = [ln for ln in self.spool_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            return {"processed": 0, "deduplicated": 0, "skipped": 0, "remaining": 0}
        if not raw_lines:
            return {"processed": 0, "deduplicated": 0, "skipped": 0, "remaining": 0}
        batch_lines = raw_lines[:max_batch]
        rest = raw_lines[max_batch:]
        events = []
        for ln in batch_lines:
            try:
                item = json.loads(ln)
                if isinstance(item, dict):
                    events.append(item)
            except ValueError:
                continue
        if not events:
            self._write_lines(rest)
            return {"processed": 0, "deduplicated": 0, "skipped": len(batch_lines), "remaining": len(rest)}
        response = post_json("/admin/hooks/flush", {"events": events})
        if response is None:
            return {"processed": 0, "deduplicated": 0, "skipped": 0, "remaining": len(raw_lines)}
        self._write_lines(rest)
        return {
            "processed": int(response.get("processed", 0)),
            "deduplicated": int(response.get("deduplicated", 0)),
            "skipped": int(response.get("skipped", 0)),
            "remaining": len(rest),
        }

    def _write_lines(self, lines: list[str]) -> None:
        try:
            if not lines:
                self.spool_path.unlink(missing_ok=True)
                return
            tmp = self.spool_path.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(self.spool_path)
        except OSError:
            pass

    def save_overview(self, cwd: str, cached_overview: dict | None) -> None:
        if not isinstance(cached_overview, dict):
            return
        project_id = cached_overview.get("project_id")
        overview_text = cached_overview.get("overview_text")
        if not isinstance(project_id, str) or not project_id or not isinstance(overview_text, str):
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            entry_path = self.cache_dir / f"{project_id}.json"
            tmp = entry_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cached_overview, ensure_ascii=False), encoding="utf-8")
            tmp.replace(entry_path)
            if cwd:
                norm = _norm_path(cwd)
                paths_map: dict[str, str] = {}
                if self.paths_file.is_file():
                    try:
                        loaded = json.loads(self.paths_file.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            paths_map = {str(k): str(v) for k, v in loaded.items()}
                    except ValueError:
                        paths_map = {}
                paths_map[norm] = project_id
                tmp_paths = self.paths_file.with_suffix(".tmp")
                tmp_paths.write_text(json.dumps(paths_map, ensure_ascii=False), encoding="utf-8")
                tmp_paths.replace(self.paths_file)
        except OSError:
            pass

    def load_overview(self, cwd: str, workspace_roots: list[str] | None = None) -> dict | None:
        if not self.paths_file.is_file():
            return None
        try:
            paths_map = json.loads(self.paths_file.read_text(encoding="utf-8"))
            if not isinstance(paths_map, dict):
                return None
        except (OSError, ValueError):
            return None
        candidates = [_norm_path(cwd)] if cwd else []
        if workspace_roots:
            for root in workspace_roots:
                norm = _norm_path(root)
                if norm and norm not in candidates:
                    candidates.append(norm)
        # Reject ambiguous multi-root matches just like the online resolver.
        if workspace_roots and len(workspace_roots) > 1:
            matched_ids = set()
            for root in workspace_roots:
                pid = self._longest_match(paths_map, _norm_path(root))
                if pid:
                    matched_ids.add(pid)
            if len(matched_ids) > 1:
                return None
        for candidate in candidates:
            pid = self._longest_match(paths_map, candidate)
            if not pid:
                continue
            entry_path = self.cache_dir / f"{pid}.json"
            if not entry_path.is_file():
                continue
            try:
                cached = json.loads(entry_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and isinstance(cached.get("overview_text"), str):
                    return cached
            except (OSError, ValueError):
                continue
        return None

    @staticmethod
    def _longest_match(paths_map: dict, target: str) -> str | None:
        if not target:
            return None
        best_key = ""
        best_pid = None
        for key, pid in paths_map.items():
            norm_key = str(key).rstrip("/")
            if target == norm_key or target.startswith(norm_key + "/"):
                if len(norm_key) > len(best_key):
                    best_key = norm_key
                    best_pid = str(pid)
        return best_pid


def _load_connection(data_dir: Path) -> tuple[int, str] | None:
    try:
        config_path = data_dir / "config.json"
        token_path = data_dir / "admin.token"
        if not config_path.is_file() or not token_path.is_file():
            return None
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        port = int(cfg.get("port", 8765))
        if not 1024 <= port <= 65535:
            return None
        token = token_path.read_text(encoding="utf-8").strip()
        if not token:
            return None
        return port, token
    except (OSError, ValueError, TypeError):
        return None


def _http_json(port: int, token: str, path: str, body: dict | None = None, *, timeout: float = 1.5) -> dict | None:
    conn = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=min(timeout, 0.25))
        sock.settimeout(timeout)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.sock = sock
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Connection": "close",
        }
        method = "POST" if payload is not None else "GET"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        if not 200 <= resp.status < 300:
            return None
        return json.loads(raw.decode("utf-8"))
    except (OSError, TimeoutError, http.client.HTTPException, ValueError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def run_hook_event(
    raw: dict,
    data_dir: str | Path,
    *,
    tool: str = "auto",
    mode: str | None = None,
    timeout: float = 1.5,
    max_tokens: int | None = None,
    capture_git: bool = True,
) -> dict:
    """Process one hook stdin object and return the client-specific stdout dict."""
    hub_dir = Path(data_dir)
    normalized = normalize_hook_payload(raw, tool=tool, mode=mode, max_tokens=max_tokens)
    if normalized is None:
        return {}
    resolved_tool = normalized["tool"]
    canonical = normalized["event"]
    original_event = normalized["original_event_name"]

    if capture_git and canonical in ("stop", "pre_compact") and normalized.get("cwd"):
        normalized["git_snapshot"] = capture_git_snapshot(normalized["cwd"])

    spool = HookSpool(hub_dir)
    conn = _load_connection(hub_dir)
    if conn is not None:
        port, token = conn
        result = _http_json(port, token, "/admin/hooks/event", normalized, timeout=timeout)
        if isinstance(result, dict):
            if result.get("cached_overview"):
                spool.save_overview(normalized.get("cwd", ""), result["cached_overview"])
            if spool.queue_size() > 0:
                spool.drain(
                    lambda path, body: _http_json(port, token, path, body, timeout=min(timeout, 1.0)),
                    max_batch=20,
                )
            return format_hook_output(resolved_tool, original_event, canonical, result)

    # Fail-open offline degradation.
    if canonical in _WRITE_EVENTS:
        spool.enqueue(normalized)
        spool.log(f"offline queued {resolved_tool}/{canonical}")
        return {}
    if canonical == "session_start":
        cached = spool.load_overview(normalized.get("cwd", ""), normalized.get("workspace_roots"))
        if cached:
            text = cached["overview_text"] + "\n(offline cached snapshot)"
            return format_hook_output(resolved_tool, original_event, canonical, {"additional_context": text})
    if canonical == "prompt_submit" and resolved_tool == "cursor":
        return {"continue": True}
    return {}


def flush_spool_cli(data_dir: str | Path, *, timeout: float = 3.0) -> dict:
    hub_dir = Path(data_dir)
    spool = HookSpool(hub_dir)
    conn = _load_connection(hub_dir)
    if conn is None:
        return {"status": "offline", "remaining": spool.queue_size()}
    port, token = conn
    stats = spool.drain(
        lambda path, body: _http_json(port, token, path, body, timeout=timeout),
        max_batch=200,
    )
    return {"status": "flushed", **stats}


def status_hook_cli(data_dir: str | Path, *, timeout: float = 2.0) -> dict:
    hub_dir = Path(data_dir)
    spool = HookSpool(hub_dir)
    conn = _load_connection(hub_dir)
    queued = spool.queue_size()
    if conn is None:
        return {"status": "offline", "queued_events": queued}
    port, token = conn
    result = _http_json(port, token, "/admin/hooks/status", None, timeout=timeout)
    if result is None:
        return {"status": "offline", "queued_events": queued}
    return {"status": "online", "queued_events": queued, **result}


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Memory Hub deterministic lifecycle hook bridge")
    parser.add_argument("--data-dir", default=".memory-hub")
    parser.add_argument("--tool", choices=("auto", "codex", "claude", "cursor", "antigravity"), default="auto")
    parser.add_argument("--mode", choices=("basic", "auto", "strict"), default=None)
    parser.add_argument("--timeout", type=float, default=1.5)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--flush", action="store_true", help="flush offline spooled hook events")
    parser.add_argument("--status", action="store_true", help="show hook service status and queue depth")
    args = parser.parse_args(argv)

    if args.flush:
        print(json.dumps(flush_spool_cli(args.data_dir, timeout=max(args.timeout, 2.0)), ensure_ascii=False))
        return 0
    if args.status:
        print(json.dumps(status_hook_cli(args.data_dir, timeout=max(args.timeout, 2.0)), ensure_ascii=False))
        return 0

    try:
        raw_text = sys.stdin.read()
        if not raw_text.strip():
            return 0
        raw = json.loads(raw_text)
    except (OSError, ValueError):
        return 0
    try:
        output = run_hook_event(
            raw,
            args.data_dir,
            tool=args.tool,
            mode=args.mode,
            timeout=args.timeout,
            max_tokens=args.max_tokens,
        )
    except Exception as exc:
        HookSpool(Path(args.data_dir)).log(f"hook error: {type(exc).__name__}")
        return 0
    if output:
        print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
