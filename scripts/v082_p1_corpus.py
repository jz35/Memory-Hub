"""Deterministic multi-scale dual-profile corpus and streaming per-record integrity verifier for P1.

Supports two profiles:
- ``codex_only``: pure Codex JSONL (comparable to historical Scale-L soak reports).
- ``mixed_agents``: round-robin across ``codex``, ``claude``, ``cursor``, ``antigravity``,
  and a declarative ``custom-<32hex>`` JSONL source.

All corpora use synthetic data inside disposable directories and never touch user profiles.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from memory_hub.models import Source  # noqa: E402

DEFAULT_SEED = 20270102
BASE_TIME = datetime(2027, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
CUSTOM_AGENT_ID = "custom-0123456789abcdef0123456789abcdef"

SCALE_PRESETS: dict[str, dict[str, int]] = {
    "XS": {"sources": 1, "files": 10, "messages": 1_000},
    "S": {"sources": 3, "files": 100, "messages": 10_000},
    "M": {"sources": 5, "files": 1_000, "messages": 100_000},
    "L": {"sources": 10, "files": 10_000, "messages": 1_000_000},
    "XL": {"sources": 20, "files": 50_000, "messages": 5_000_000},
}

MIXED_TOOL_CYCLE = ("codex", "claude", "cursor", "antigravity", CUSTOM_AGENT_ID)

CJK_PHRASES = (
    "定向增量调度验证",
    "检查点事务幂等",
    "结构化交接漂移检测",
    "跨代理会话溯源",
    "语义暗色模式令牌",
)
CODE_TOKENS = (
    "TargetedScheduler",
    "StructuredHandoff",
    "content_version",
    "mcp_config_json",
    "pre_v23_backup",
)
PATH_TOKENS = (
    "src/memory_hub/ingestion/collector.py",
    "src/memory_hub/retrieval/search.py",
    "src/memory_hub/storage/database.py",
    "src/memory_hub/modules/agents/public.py",
    "frontend/src/App.tsx",
)


def _ts(offset_seconds: int) -> str:
    return (BASE_TIME + timedelta(seconds=offset_seconds)).isoformat().replace("+00:00", "Z")


def make_custom_spec(name: str = "Benchmark JSONL Agent") -> dict:
    """Return a valid declarative JSONL custom_spec compatible with parse_custom_record."""
    return {
        "version": 1,
        "source": {
            "name": name,
            "format": "jsonl",
            "routing": "cwd",
            "max_record_bytes": 4_194_304,
            "max_files": 10_000,
        },
        "fields": {
            "session_id": "conversation.id",
            "role": "speaker.role",
            "text": "message.text",
            "cwd": "workspace.cwd",
            "message_id": "message.id",
            "timestamp": "created_at",
        },
        "roles": {"human": "user", "model": "assistant"},
        "visible_when": {"field": "visibility.public", "equals": True},
    }


def _root_identity(path: Path) -> str:
    st = path.stat()
    return f"{st.st_dev}:{st.st_ino}"


def _json_line(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def format_message_line(
    tool: str,
    session_id: str,
    cwd: str,
    msg_idx: int,
    role: str,
    text: str,
    native_base: str,
    offset_seconds: int,
) -> tuple[str, str]:
    """Return ``(jsonl_line, stored_native_key)`` for any of the 5 supported agent formats."""
    ts = _ts(offset_seconds)
    if tool == "codex":
        ctype = "input_text" if role == "user" else "output_text"
        line = _json_line(
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "type": "message",
                    "role": role,
                    "id": native_base,
                    "content": [{"type": ctype, "text": text}],
                },
            }
        )
        return line, native_base
    if tool == "claude":
        line = _json_line(
            {
                "type": role,
                "timestamp": ts,
                "sessionId": session_id,
                "cwd": cwd,
                "uuid": native_base,
                "message": {"role": role, "content": [{"type": "text", "text": text}]},
            }
        )
        return line, f"{native_base}:0"
    if tool == "cursor":
        line = _json_line(
            {
                "type": role,
                "uuid": native_base,
                "timestamp": ts,
                "cwd": cwd,
                "session_id": session_id,
                "message": {"role": role, "content": text},
            }
        )
        return line, native_base
    if tool == "antigravity":
        rec_type = "USER_INPUT" if role == "user" else "PLANNER_RESPONSE"
        src = "USER_EXPLICIT" if role == "user" else "MODEL"
        line = _json_line(
            {
                "type": rec_type,
                "source": src,
                "step_index": msg_idx,
                "created_at": ts,
                "content": text,
            }
        )
        return line, f"{session_id}:step-{msg_idx}"
    # Declarative custom JSONL source
    mapped_role = "human" if role == "user" else "model"
    line = _json_line(
        {
            "conversation": {"id": session_id},
            "speaker": {"role": mapped_role},
            "message": {"id": native_base, "text": text},
            "workspace": {"cwd": cwd},
            "visibility": {"public": True},
            "created_at": ts,
        }
    )
    return line, native_base


def _expected_message_text(
    seed: int,
    source_idx: int,
    file_global: int,
    file_local_idx: int,
    msg_idx: int,
) -> tuple[str, str]:
    """Deterministically generate ``(role, text)`` including periodic >1200-char multi-chunk entries."""
    role = "user" if msg_idx % 2 == 0 else "assistant"
    h = (seed + file_global * 131 + msg_idx * 17) & 0xFFFFFFFF
    cjk = CJK_PHRASES[h % len(CJK_PHRASES)]
    tok = CODE_TOKENS[(file_global * 3 + msg_idx) % len(CODE_TOKENS)]
    path_tok = PATH_TOKENS[(file_global + msg_idx * 2) % len(PATH_TOKENS)]
    marker = f"probe_{file_global % 500}" if msg_idx == 0 else ""
    body = f"{cjk} {tok} {path_tok} msg_{source_idx}_{file_local_idx}_{msg_idx}"
    if marker:
        body = f"{body} {marker}"
    # Every 50th message exceeds 1,200 chars to exercise multi-chunk FTS5 indexing & excerpts.
    if msg_idx % 50 == 49:
        pad = (" segment_" + tok + "_" + str(file_global)) * 45
        body = f"{body} longchunk_v082{pad}"
    return role, body


def _tool_for_source(profile: str, source_idx: int) -> str:
    if profile == "codex_only":
        return "codex"
    if profile == "mixed_agents":
        return MIXED_TOOL_CYCLE[source_idx % len(MIXED_TOOL_CYCLE)]
    raise ValueError(f"Unsupported profile: {profile!r}")


def _file_path_for(src_dir: Path, tool: str, session_id: str) -> Path:
    if tool == "antigravity":
        return src_dir / session_id / "transcript.jsonl"
    return src_dir / f"{session_id}.jsonl"


def generate_corpus(
    work_dir: Path | str,
    *,
    scale: str = "XS",
    profile: str = "codex_only",
    seed: int = DEFAULT_SEED,
    sources_override: int | None = None,
    files_override: int | None = None,
    messages_override: int | None = None,
) -> dict:
    """Stream a deterministic synthetic corpus to disk and return its compact manifest."""
    if scale not in SCALE_PRESETS:
        raise ValueError(f"Unknown scale {scale!r}; expected one of {sorted(SCALE_PRESETS)}")
    preset = SCALE_PRESETS[scale]
    num_sources = sources_override if sources_override is not None else preset["sources"]
    total_files = files_override if files_override is not None else preset["files"]
    total_messages = messages_override if messages_override is not None else preset["messages"]
    if num_sources < 1 or total_files < num_sources or total_messages < total_files:
        raise ValueError("Require 1 <= sources <= files <= messages")

    root = Path(work_dir).resolve()
    repo_alpha = (root / "repos" / "alpha").resolve()
    repo_beta = (root / "repos" / "beta").resolve()
    repo_alpha.mkdir(parents=True, exist_ok=True)
    repo_beta.mkdir(parents=True, exist_ok=True)

    files_per_source = total_files // num_sources
    rem_files = total_files % num_sources
    msgs_per_file = total_messages // total_files
    rem_msgs = total_messages % total_files

    sources_meta: list[dict] = []
    probe_targets: list[dict] = []
    per_project_expected = {"alpha": 0, "beta": 0}
    digest = hashlib.sha256()
    file_global = 0
    written_total = 0

    for s_idx in range(num_sources):
        tool = _tool_for_source(profile, s_idx)
        proj_key = "alpha" if (s_idx % 2 == 0 or num_sources == 1) else "beta"
        repo = repo_alpha if proj_key == "alpha" else repo_beta
        src_dir = (root / "sources" / f"src_{s_idx:02d}").resolve()
        src_dir.mkdir(parents=True, exist_ok=True)
        custom_spec = make_custom_spec(f"Bench-{s_idx:02d}") if tool.startswith("custom-") else None

        n_files = files_per_source + (1 if s_idx < rem_files else 0)
        file_entries: list[dict] = []
        src_expected = 0

        for f_idx in range(n_files):
            file_global += 1
            n_msgs = msgs_per_file + (1 if file_global <= rem_msgs else 0)
            sid = f"s{s_idx:02d}_f{f_idx:05d}"
            fp = _file_path_for(src_dir, tool, sid)
            fp.parent.mkdir(parents=True, exist_ok=True)
            if tool == "antigravity":
                meta_path = fp.parent / "metadata.json"
                meta_path.write_text(
                    json.dumps({"workspace_paths": [str(repo)]}, ensure_ascii=False),
                    encoding="utf-8",
                )

            lines: list[str] = []
            if tool == "codex":
                lines.append(
                    _json_line(
                        {
                            "type": "session_meta",
                            "timestamp": _ts(file_global),
                            "payload": {"id": sid, "cwd": str(repo)},
                        }
                    )
                )
            for m_idx in range(n_msgs):
                role, text = _expected_message_text(seed, s_idx, file_global, f_idx, m_idx)
                native_base = f"m-{sid}-{m_idx}"
                line, _stored_nid = format_message_line(
                    tool, sid, str(repo), m_idx, role, text, native_base, file_global + m_idx
                )
                lines.append(line)

            fp.write_text("".join(lines), encoding="utf-8")
            file_entries.append(
                {
                    "session_id": sid,
                    "path": str(fp.resolve()),
                    "file_global": file_global,
                    "file_local_idx": f_idx,
                    "count": n_msgs,
                }
            )
            src_expected += n_msgs
            per_project_expected[proj_key] += n_msgs
            written_total += n_msgs
            digest.update(f"{s_idx}:{tool}:{sid}:{n_msgs}\n".encode("utf-8"))

            if f_idx == 0:
                probe_targets.append(
                    {
                        "source_idx": s_idx,
                        "tool": tool,
                        "project_key": proj_key,
                        "cwd": str(repo),
                        "session_id": sid,
                        "path": str(fp.resolve()),
                        "next_msg_idx": n_msgs,
                    }
                )

        sources_meta.append(
            {
                "source_idx": s_idx,
                "tool": tool,
                "project_key": proj_key,
                "path": str(src_dir),
                "cwd": str(repo),
                "authorized_root": str(src_dir) if custom_spec else None,
                "root_identity": _root_identity(src_dir) if custom_spec else None,
                "custom_spec": custom_spec,
                "expected_messages": src_expected,
                "file_count": n_files,
                "first_file_global": file_entries[0]["file_global"],
                "first_msg_count": file_entries[0]["count"],
                "last_msg_count": file_entries[-1]["count"],
            }
        )

    projects = {"alpha": str(repo_alpha)}
    if per_project_expected["beta"] > 0 or num_sources >= 2:
        projects["beta"] = str(repo_beta)

    return {
        "schema": "v0.8.2-p1-corpus-manifest/v1",
        "scale": scale,
        "profile": profile,
        "seed": seed,
        "corpus_sha256": digest.hexdigest(),
        "projects": projects,
        "sources": sources_meta,
        "probe_targets": probe_targets,
        "total_sources": num_sources,
        "total_files": total_files,
        "expected_total": written_total,
        "per_project_expected": {k: v for k, v in per_project_expected.items() if k in projects},
    }


def build_sources(manifest: dict, project_ids: dict[str, str], *, store=None) -> list[Source]:
    """Instantiate real ``Source`` objects (and register custom ``discovery_roots`` when ``store`` is given)."""
    out: list[Source] = []
    for meta in manifest["sources"]:
        pid = project_ids[meta["project_key"]]
        if meta["custom_spec"]:
            if store is not None:
                store.db.execute(
                    "INSERT OR REPLACE INTO discovery_roots(id,project_id,tool,root,identity,enabled,created) "
                    "VALUES(?,?,?,?,?,1,0.0)",
                    (f"bench-{meta['source_idx']}", pid, meta["tool"], meta["authorized_root"], meta["root_identity"]),
                )
            out.append(
                Source(
                    tool=meta["tool"],
                    path=meta["path"],
                    project_id=pid,
                    enabled=True,
                    project_filter=(pid,),
                    authorized_root=meta["authorized_root"],
                    root_identity=meta["root_identity"],
                    custom_spec=meta["custom_spec"],
                )
            )
        else:
            out.append(Source(tool=meta["tool"], path=meta["path"], project_id=pid, enabled=True))
    return out


def append_live_message(
    source_meta: dict,
    file_path: str | Path,
    session_id: str,
    cwd: str,
    msg_idx: int,
    marker: str,
    *,
    role: str = "assistant",
    offset_seconds: int = 100_000,
) -> dict:
    """Append one live message in the source's native format and return its expected record descriptor."""
    tool = source_meta["tool"]
    text = f"live probe {marker}"
    native_base = f"live-{session_id}-{msg_idx}-{marker}"
    line, stored_nid = format_message_line(
        tool, session_id, cwd, msg_idx, role, text, native_base, offset_seconds + msg_idx
    )
    fp = Path(file_path)
    with fp.open("ab") as fh:
        fh.write(line.encode("utf-8"))
    return {
        "session_id": f"{tool}:{session_id}",
        "source": str(fp.resolve()),
        "native_key": stored_nid,
        "project_key": source_meta["project_key"],
        "text": text,
        "order_index": msg_idx,
    }


def _iter_exact_expected_for_manifest(manifest: dict, project_ids: dict[str, str]):
    """Exact per-file message counts matching generate_corpus remainder rules."""
    seed = manifest["seed"]
    total_files = manifest["total_files"]
    total_messages = manifest["expected_total"]
    msgs_per_file = total_messages // total_files
    rem_msgs = total_messages % total_files

    file_global = 0
    for meta in manifest["sources"]:
        s_idx = meta["source_idx"]
        tool = meta["tool"]
        pid = project_ids[meta["project_key"]]
        src_dir = Path(meta["path"])
        for f_idx in range(meta["file_count"]):
            file_global += 1
            n_msgs = msgs_per_file + (1 if file_global <= rem_msgs else 0)
            sid = f"s{s_idx:02d}_f{f_idx:05d}"
            fp = _file_path_for(src_dir, tool, sid)
            expected_msgs: list[tuple[str, str]] = []
            for m_idx in range(n_msgs):
                _role, text = _expected_message_text(seed, s_idx, file_global, f_idx, m_idx)
                native_base = f"m-{sid}-{m_idx}"
                if tool == "claude":
                    nid = f"{native_base}:0"
                elif tool == "antigravity":
                    nid = f"{sid}:step-{m_idx}"
                else:
                    nid = native_base
                expected_msgs.append((nid, text))
            yield f"{tool}:{sid}", str(fp.resolve()), pid, expected_msgs


def verify_corpus_integrity(
    db_path: Path | str,
    manifest: dict,
    project_ids: dict[str, str],
    *,
    extra_expected: list[dict] | None = None,
    max_samples: int = 20,
) -> dict:
    """Stream-verify every stored message for identity, content, source, project, and within-source order."""
    extras_by_session: dict[str, list[dict]] = {}
    for item in extra_expected or ():
        extras_by_session.setdefault(item["session_id"], []).append(item)
    for items in extras_by_session.values():
        items.sort(key=lambda e: e["order_index"])

    missing_count = 0
    unexpected_or_duplicate_count = 0
    content_mismatch_count = 0
    source_mismatch_count = 0
    project_mismatch_count = 0
    order_violation_count = 0
    samples: list[dict] = []

    def _record_sample(kind: str, detail: dict) -> None:
        if len(samples) < max_samples:
            samples.append({"kind": kind, **detail})

    expected_sessions: set[str] = set()
    expected_total = 0
    resolved_cache: dict[str, str] = {}

    def _resolve_cached(raw_path: str) -> str:
        cached = resolved_cache.get(raw_path)
        if cached is not None:
            return cached
        resolved = str(Path(raw_path).resolve())
        resolved_cache[raw_path] = resolved
        return resolved

    with closing(sqlite3.connect(Path(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        actual_total = int(conn.execute("SELECT count(*) FROM messages").fetchone()[0])

        for full_sid, exp_source, exp_pid, base_msgs in _iter_exact_expected_for_manifest(
            manifest, project_ids
        ):
            expected_sessions.add(full_sid)
            expected_list = [(nid, text, exp_source, exp_pid) for nid, text in base_msgs]
            for extra in extras_by_session.get(full_sid, ()):
                expected_list.append(
                    (extra["native_key"], extra["text"], extra["source"], project_ids[extra["project_key"]])
                )
            expected_total += len(expected_list)
            expected_index = {nid: idx for idx, (nid, _t, _s, _p) in enumerate(expected_list)}
            expected_map = {nid: (text, src, pid) for nid, text, src, pid in expected_list}

            rows = conn.execute(
                "SELECT native_key, text, source, project_id, position, seq "
                "FROM messages WHERE session_id=? ORDER BY seq ASC",
                (full_sid,),
            ).fetchall()

            seen_nids: set[str] = set()
            observed_order: list[int] = []
            for row in rows:
                nid = row["native_key"]
                if nid in seen_nids or nid not in expected_map:
                    unexpected_or_duplicate_count += 1
                    _record_sample(
                        "unexpected_or_duplicate",
                        {"session_id": full_sid, "native_key": nid},
                    )
                    continue
                seen_nids.add(nid)
                exp_text, exp_src, exp_p = expected_map[nid]
                if row["text"] != exp_text:
                    content_mismatch_count += 1
                    _record_sample("content_mismatch", {"session_id": full_sid, "native_key": nid})
                if _resolve_cached(row["source"]) != exp_src:
                    source_mismatch_count += 1
                    _record_sample(
                        "source_mismatch",
                        {"session_id": full_sid, "native_key": nid, "actual": row["source"]},
                    )
                if row["project_id"] != exp_p:
                    project_mismatch_count += 1
                    _record_sample(
                        "project_mismatch",
                        {"session_id": full_sid, "native_key": nid, "actual": row["project_id"]},
                    )
                observed_order.append(expected_index[nid])

            missing = len(expected_map) - len(seen_nids)
            if missing > 0:
                missing_count += missing
                missing_keys = [nid for nid in expected_map if nid not in seen_nids][:3]
                _record_sample("missing", {"session_id": full_sid, "count": missing, "keys": missing_keys})

            for prev_idx, cur_idx in zip(observed_order, observed_order[1:], strict=False):
                if cur_idx < prev_idx:
                    order_violation_count += 1
                    _record_sample(
                        "order_violation",
                        {"session_id": full_sid, "prev_expected_idx": prev_idx, "cur_expected_idx": cur_idx},
                    )

        # Flag any unexpected rows living under non-manifest sessions.
        db_sessions = {
            row[0] for row in conn.execute("SELECT DISTINCT session_id FROM messages").fetchall()
        }
        extra_sessions = sorted(db_sessions - expected_sessions)
        for sid in extra_sessions:
            cnt = int(
                conn.execute("SELECT count(*) FROM messages WHERE session_id=?", (sid,)).fetchone()[0]
            )
            unexpected_or_duplicate_count += cnt
            _record_sample("unexpected_session", {"session_id": sid, "count": cnt})

    passed = (
        actual_total == expected_total
        and missing_count == 0
        and unexpected_or_duplicate_count == 0
        and content_mismatch_count == 0
        and source_mismatch_count == 0
        and project_mismatch_count == 0
        and order_violation_count == 0
    )
    return {
        "passed": passed,
        "expected_total": expected_total,
        "actual_total": actual_total,
        "missing_count": missing_count,
        "unexpected_or_duplicate_count": unexpected_or_duplicate_count,
        "content_mismatch_count": content_mismatch_count,
        "source_mismatch_count": source_mismatch_count,
        "project_mismatch_count": project_mismatch_count,
        "order_violation_count": order_violation_count,
        "sample_violations": samples,
    }
