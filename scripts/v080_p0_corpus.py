"""Deterministic seeded ingestion corpus and edge-case validator for v0.8.0 P0."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import random

import zstandard as zstd

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore

DEFAULT_SEED = 20261216
BASE_TIME = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)

SCALE_PRESETS: dict[str, dict[str, int]] = {
    "mini": {"sources": 3, "files": 12, "messages": 120},
    "S": {"sources": 3, "files": 100, "messages": 10_000},
    "M": {"sources": 5, "files": 1_000, "messages": 100_000},
    "L": {"sources": 10, "files": 10_000, "messages": 1_000_000},
}


def _ts(offset_seconds: int) -> str:
    return (BASE_TIME + timedelta(seconds=offset_seconds)).isoformat().replace("+00:00", "Z")


def _jsonl_line(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def codex_meta(session_id: str, cwd: str, offset_seconds: int = 0) -> str:
    return _jsonl_line(
        {
            "type": "session_meta",
            "timestamp": _ts(offset_seconds),
            "payload": {"id": session_id, "cwd": cwd},
        }
    )


def codex_message(role: str, text: str, native_id: str, offset_seconds: int = 0) -> str:
    content_type = "input_text" if role == "user" else "output_text"
    return _jsonl_line(
        {
            "type": "response_item",
            "timestamp": _ts(offset_seconds),
            "payload": {
                "type": "message",
                "role": role,
                "id": native_id,
                "content": [{"type": content_type, "text": text}],
            },
        }
    )


def codex_hidden_reasoning(text: str, offset_seconds: int = 0) -> str:
    return _jsonl_line(
        {
            "type": "response_item",
            "timestamp": _ts(offset_seconds),
            "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": text}]},
        }
    )


def claude_message(
    session_id: str,
    cwd: str,
    role: str,
    text: str,
    uuid: str,
    offset_seconds: int = 0,
    *,
    is_sidechain: bool = False,
    is_meta: bool = False,
) -> str:
    obj: dict = {
        "type": role,
        "timestamp": _ts(offset_seconds),
        "sessionId": session_id,
        "cwd": cwd,
        "uuid": uuid,
        "message": {"role": role, "content": [{"type": "text", "text": text}]},
    }
    if is_sidechain:
        obj["isSidechain"] = True
    if is_meta:
        obj["isMeta"] = True
    return _jsonl_line(obj)


def cursor_message(
    session_id: str,
    cwd: str,
    role: str,
    text: str,
    uuid: str,
    offset_seconds: int = 0,
    *,
    wrap_query: bool = True,
) -> str:
    body = f"<user_query>\n{text}\n</user_query>" if (role == "user" and wrap_query) else text
    return _jsonl_line(
        {
            "type": role,
            "timestamp": _ts(offset_seconds),
            "session_id": session_id,
            "cwd": cwd,
            "uuid": uuid,
            "message": {"role": role, "content": body},
        }
    )


def _fetch_project_messages(hub: HubStore, project_id: str, session_id: str) -> list[dict]:
    rows = hub.db.execute(
        "SELECT id, session_id, role, text, native_key, position, source "
        "FROM messages WHERE project_id=? AND session_id=? ORDER BY position, id",
        (project_id, session_id),
    ).fetchall()
    return [dict(r) for r in rows]


def _count_project_messages(hub: HubStore, project_id: str) -> int:
    return hub.db.execute("SELECT count(*) FROM messages WHERE project_id=?", (project_id,)).fetchone()[0]


def _count_all_messages(hub: HubStore) -> int:
    return hub.db.execute("SELECT count(*) FROM messages").fetchone()[0]


def _check_ordered(actual: list[dict], expected: list[tuple[str, str]]) -> dict:
    got = [(row["role"], row["text"]) for row in actual]
    loss = sum(1 for item in expected if item not in got)
    duplicates = len(got) - len(set(got)) if len(expected) == len(set(expected)) else max(0, len(got) - len(expected))
    out_of_order = 0
    if loss == 0 and len(got) == len(expected) and got != expected:
        out_of_order = sum(1 for a, b in zip(got, expected, strict=True) if a != b)
    return {
        "ok": got == expected,
        "expected_count": len(expected),
        "actual_count": len(got),
        "loss": loss,
        "duplicates": duplicates,
        "out_of_order": out_of_order,
    }


def _compress_zst(data: bytes) -> bytes:
    return zstd.ZstdCompressor(level=3).compress(data)


def run_edge_case_suite(workspace_dir: Path | str, seed: int = DEFAULT_SEED) -> dict:
    """Run all seven deterministic P0.3 ingestion edge-case scenarios against unmodified Collector."""
    rng = random.Random(seed)
    root = Path(workspace_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    alpha = root / "project_alpha"
    beta = root / "project_beta"
    paused_dir = root / "project_paused"
    unmapped_dir = root / "unmapped_dir"
    for d in (alpha, beta, paused_dir, unmapped_dir):
        d.mkdir(parents=True, exist_ok=True)

    codex_dir = root / "sources/codex"
    claude_dir = root / "sources/claude"
    cursor_dir = root / "sources/cursor"
    for d in (codex_dir, claude_dir, cursor_dir):
        d.mkdir(parents=True, exist_ok=True)

    token = f"seed{rng.randrange(100000, 999999)}"
    scenarios: dict[str, dict] = {}
    cross_project_leaks = 0
    total_expected = 0
    total_actual = 0
    total_loss = 0
    total_dups = 0
    total_ooo = 0

    def record(name: str, check: dict, extra: dict | None = None) -> None:
        nonlocal total_expected, total_actual, total_loss, total_dups, total_ooo
        total_expected += check.get("expected_count", 0)
        total_actual += check.get("actual_count", 0)
        total_loss += check.get("loss", 0)
        total_dups += check.get("duplicates", 0)
        total_ooo += check.get("out_of_order", 0)
        entry = {**check, **(extra or {})}
        scenarios[name] = entry

    with closing(HubStore(root / "p0-edge.sqlite3")) as hub:
        p_alpha = hub.create_project("alpha", [str(alpha)])
        p_beta = hub.create_project("beta", [str(beta)])
        p_paused = hub.create_project("paused", [str(paused_dir)])
        hub.pause(p_paused)

        sources = [
            Source("codex", str(codex_dir)),
            Source("claude", str(claude_dir)),
            Source("cursor", str(cursor_dir)),
        ]
        collector = Collector(hub, sources)

        # 1. append (two-step appends across Codex, Claude, Cursor)
        c_file = codex_dir / "append.jsonl"
        l_file = claude_dir / "append.jsonl"
        u_file = cursor_dir / "append.jsonl"
        c_sid = f"cx-append-{token}"
        l_sid = f"cl-append-{token}"
        u_sid = f"cu-append-{token}"
        c_file.write_text(
            codex_meta(c_sid, str(alpha), 1)
            + codex_message("user", f"codex step 1 {token}", "cx-a1", 2),
            encoding="utf-8",
        )
        l_file.write_text(
            claude_message(l_sid, str(alpha), "user", f"claude step 1 {token}", "cl-a1", 3),
            encoding="utf-8",
        )
        u_file.write_text(
            cursor_message(u_sid, str(alpha), "user", f"cursor step 1 {token}", "cu-a1", 4),
            encoding="utf-8",
        )
        collector.scan_once()
        cp_before = {
            "codex": hub.checkpoint(collector.key(sources[0], c_file)).get("offset", 0),
            "claude": hub.checkpoint(collector.key(sources[1], l_file)).get("offset", 0),
            "cursor": hub.checkpoint(collector.key(sources[2], u_file)).get("offset", 0),
        }
        with c_file.open("a", encoding="utf-8") as fh:
            fh.write(codex_message("assistant", f"codex step 2 {token}", "cx-a2", 5))
        with l_file.open("a", encoding="utf-8") as fh:
            fh.write(claude_message(l_sid, str(alpha), "assistant", f"claude step 2 {token}", "cl-a2", 6))
        with u_file.open("a", encoding="utf-8") as fh:
            fh.write(cursor_message(u_sid, str(alpha), "assistant", f"cursor step 2 {token}", "cu-a2", 7))
        collector.scan_once()
        cp_after = {
            "codex": hub.checkpoint(collector.key(sources[0], c_file)).get("offset", 0),
            "claude": hub.checkpoint(collector.key(sources[1], l_file)).get("offset", 0),
            "cursor": hub.checkpoint(collector.key(sources[2], u_file)).get("offset", 0),
        }
        c_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"codex:{c_sid}"),
            [("user", f"codex step 1 {token}"), ("assistant", f"codex step 2 {token}")],
        )
        l_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"claude:{l_sid}"),
            [("user", f"claude step 1 {token}"), ("assistant", f"claude step 2 {token}")],
        )
        u_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"cursor:{u_sid}"),
            [("user", f"cursor step 1 {token}"), ("assistant", f"cursor step 2 {token}")],
        )
        grew = all(cp_after[k] > cp_before[k] > 0 for k in ("codex", "claude", "cursor"))
        record(
            "append",
            {
                "ok": c_chk["ok"] and l_chk["ok"] and u_chk["ok"] and grew,
                "expected_count": c_chk["expected_count"] + l_chk["expected_count"] + u_chk["expected_count"],
                "actual_count": c_chk["actual_count"] + l_chk["actual_count"] + u_chk["actual_count"],
                "loss": c_chk["loss"] + l_chk["loss"] + u_chk["loss"],
                "duplicates": c_chk["duplicates"] + l_chk["duplicates"] + u_chk["duplicates"],
                "out_of_order": c_chk["out_of_order"] + l_chk["out_of_order"] + u_chk["out_of_order"],
            },
            {"checkpoints_grew": grew, "cp_before": cp_before, "cp_after": cp_after},
        )

        # 2. partial_line (incomplete multi-byte UTF-8 JSON line without trailing newline)
        p_file = codex_dir / "partial.jsonl"
        p_sid = f"cx-partial-{token}"
        first_part = (
            codex_meta(p_sid, str(alpha), 10)
            + codex_message("user", f"first complete {token}", "cx-p1", 11)
        ).encode("utf-8")
        second_line = codex_message("assistant", f"中文断点续传 {token}", "cx-p2", 12).encode("utf-8")
        # Split strictly inside a multi-byte UTF-8 Chinese sequence
        split_at = second_line.index("中文".encode("utf-8")) + 1
        p_file.write_bytes(first_part + second_line[:split_at])
        collector.scan_once()
        mid_cp = hub.checkpoint(collector.key(sources[0], p_file)).get("offset", 0)
        mid_rows = _fetch_project_messages(hub, p_alpha, f"codex:{p_sid}")
        with p_file.open("ab") as fh:
            fh.write(second_line[split_at:])
        collector.scan_once()
        end_cp = hub.checkpoint(collector.key(sources[0], p_file)).get("offset", 0)
        p_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"codex:{p_sid}"),
            [("user", f"first complete {token}"), ("assistant", f"中文断点续传 {token}")],
        )
        mid_ok = len(mid_rows) == 1 and mid_cp == len(first_part) and end_cp == len(first_part) + len(second_line)
        record(
            "partial_line",
            {**p_chk, "ok": p_chk["ok"] and mid_ok},
            {"mid_offset_held": mid_ok, "mid_offset": mid_cp, "end_offset": end_cp},
        )

        # 3. truncation (shorter rewritten file with kept record 1 + new record 3)
        t_file = codex_dir / "truncate.jsonl"
        t_sid = f"cx-trunc-{token}"
        t_file.write_text(
            codex_meta(t_sid, str(alpha), 20)
            + codex_message("user", f"trunc keep {token}", "cx-t1", 21)
            + codex_message("assistant", f"trunc very long removable text {'x' * 300} {token}", "cx-t2", 22),
            encoding="utf-8",
        )
        collector.scan_once()
        t_file.write_text(
            codex_meta(t_sid, str(alpha), 20)
            + codex_message("user", f"trunc keep {token}", "cx-t1", 21)
            + codex_message("assistant", f"trunc new {token}", "cx-t3", 23),
            encoding="utf-8",
        )
        collector.scan_once()
        t_rows = _fetch_project_messages(hub, p_alpha, f"codex:{t_sid}")
        t_texts = [r["text"] for r in t_rows]
        t_keep_count = t_texts.count(f"trunc keep {token}")
        t_new_present = f"trunc new {token}" in t_texts
        t_dups = len(t_texts) - len(set(t_texts))
        record(
            "truncation",
            {
                "ok": t_keep_count == 1 and t_new_present and t_dups == 0,
                "expected_count": 2,
                "actual_count": 2 if (t_keep_count == 1 and t_new_present) else len(t_rows),
                "loss": int(t_keep_count < 1) + int(not t_new_present),
                "duplicates": t_dups,
                "out_of_order": 0,
            },
            {"retained_rows": len(t_rows), "keep_count": t_keep_count, "new_present": t_new_present},
        )

        # 4. rotation (rename active -> prev, write fresh active log)
        r_active = codex_dir / "rotate-active.jsonl"
        r_prev = codex_dir / "rotate-prev.jsonl"
        r_old_sid = f"cx-rot-old-{token}"
        r_new_sid = f"cx-rot-new-{token}"
        r_active.write_text(
            codex_meta(r_old_sid, str(alpha), 30)
            + codex_message("user", f"rotate old 1 {token}", "cx-r1", 31),
            encoding="utf-8",
        )
        collector.scan_once()
        r_active.rename(r_prev)
        with r_prev.open("a", encoding="utf-8") as fh:
            fh.write(codex_message("assistant", f"rotate old 2 {token}", "cx-r2", 32))
        r_active.write_text(
            codex_meta(r_new_sid, str(alpha), 33)
            + codex_message("user", f"rotate new 1 {token}", "cx-r3", 34),
            encoding="utf-8",
        )
        collector.scan_once()
        r_old_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"codex:{r_old_sid}"),
            [("user", f"rotate old 1 {token}"), ("assistant", f"rotate old 2 {token}")],
        )
        r_new_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"codex:{r_new_sid}"),
            [("user", f"rotate new 1 {token}")],
        )
        distinct_cp = (
            hub.checkpoint(collector.key(sources[0], r_prev)).get("offset", 0) > 0
            and hub.checkpoint(collector.key(sources[0], r_active)).get("offset", 0) > 0
        )
        record(
            "rotation",
            {
                "ok": r_old_chk["ok"] and r_new_chk["ok"] and distinct_cp,
                "expected_count": r_old_chk["expected_count"] + r_new_chk["expected_count"],
                "actual_count": r_old_chk["actual_count"] + r_new_chk["actual_count"],
                "loss": r_old_chk["loss"] + r_new_chk["loss"],
                "duplicates": r_old_chk["duplicates"] + r_new_chk["duplicates"],
                "out_of_order": r_old_chk["out_of_order"] + r_new_chk["out_of_order"],
            },
            {"distinct_checkpoints": distinct_cp},
        )

        # 5. compressed_archive (archive-only + plain->zst transition)
        z_only_logical = codex_dir / "archive-only.jsonl"
        z_only_file = codex_dir / "archive-only.jsonl.zst"
        z_only_sid = f"cx-zonly-{token}"
        z_only_raw = (
            codex_meta(z_only_sid, str(alpha), 40)
            + codex_message("user", f"zstd only 1 {token}", "cx-z1", 41)
            + codex_message("assistant", f"zstd only 2 {token}", "cx-z2", 42)
        ).encode("utf-8")
        z_only_file.write_bytes(_compress_zst(z_only_raw))

        z_tr_plain = codex_dir / "transition.jsonl"
        z_tr_file = codex_dir / "transition.jsonl.zst"
        z_tr_sid = f"cx-ztr-{token}"
        tr_first = (
            codex_meta(z_tr_sid, str(alpha), 43)
            + codex_message("user", f"zstd transition 1 {token}", "cx-zt1", 44)
        ).encode("utf-8")
        tr_second = codex_message("assistant", f"zstd transition 2 {token}", "cx-zt2", 45).encode("utf-8")
        z_tr_plain.write_bytes(tr_first)
        collector.scan_once()
        z_tr_file.write_bytes(_compress_zst(tr_first + tr_second))
        z_tr_plain.unlink()
        collector.scan_once()

        z_only_cp = hub.checkpoint(collector.key(sources[0], z_only_logical))
        z_tr_cp = hub.checkpoint(collector.key(sources[0], z_tr_plain))
        z_only_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"codex:{z_only_sid}"),
            [("user", f"zstd only 1 {token}"), ("assistant", f"zstd only 2 {token}")],
        )
        z_tr_chk = _check_ordered(
            _fetch_project_messages(hub, p_alpha, f"codex:{z_tr_sid}"),
            [("user", f"zstd transition 1 {token}"), ("assistant", f"zstd transition 2 {token}")],
        )
        z_meta_ok = (
            z_only_cp.get("storage") == "zstd"
            and z_only_cp.get("archive_complete") is True
            and z_tr_cp.get("storage") == "zstd"
            and z_tr_cp.get("archive_complete") is True
        )
        record(
            "compressed_archive",
            {
                "ok": z_only_chk["ok"] and z_tr_chk["ok"] and z_meta_ok,
                "expected_count": z_only_chk["expected_count"] + z_tr_chk["expected_count"],
                "actual_count": z_only_chk["actual_count"] + z_tr_chk["actual_count"],
                "loss": z_only_chk["loss"] + z_tr_chk["loss"],
                "duplicates": z_only_chk["duplicates"] + z_tr_chk["duplicates"],
                "out_of_order": z_only_chk["out_of_order"] + z_tr_chk["out_of_order"],
            },
            {"zstd_checkpoint_metadata_ok": z_meta_ok},
        )

        # 6. duplicate_events (same native_id deduplicated; identical text with distinct IDs preserved)
        d_file = codex_dir / "duplicates.jsonl"
        d_sid = f"cx-dup-{token}"
        d_file.write_text(
            codex_meta(d_sid, str(alpha), 50)
            + codex_message("user", f"same text {token}", "cx-d1", 51)
            + codex_message("user", f"same text {token}", "cx-d1", 52)
            + codex_hidden_reasoning(f"hidden reasoning {token}", 53)
            + codex_message("user", f"same text {token}", "cx-d2", 54),
            encoding="utf-8",
        )
        d_cl_file = claude_dir / "hidden.jsonl"
        d_cl_sid = f"cl-hid-{token}"
        d_cl_file.write_text(
            claude_message(d_cl_sid, str(alpha), "user", f"visible claude {token}", "cl-h1", 55)
            + claude_message(
                d_cl_sid, str(alpha), "assistant", f"sidechain hidden {token}", "cl-h2", 56, is_sidechain=True
            ),
            encoding="utf-8",
        )
        collector.scan_once()
        d_rows = _fetch_project_messages(hub, p_alpha, f"codex:{d_sid}")
        d_cl_rows = _fetch_project_messages(hub, p_alpha, f"claude:{d_cl_sid}")
        d_chk = _check_ordered(
            d_rows,
            [("user", f"same text {token}"), ("user", f"same text {token}")],
        )
        d_cl_chk = _check_ordered(d_cl_rows, [("user", f"visible claude {token}")])
        hidden_leaked = any("hidden" in r["text"] for r in d_rows + d_cl_rows)
        record(
            "duplicate_events",
            {
                "ok": d_chk["ok"] and d_cl_chk["ok"] and not hidden_leaked,
                "expected_count": 3,
                "actual_count": len(d_rows) + len(d_cl_rows),
                "loss": d_chk["loss"] + d_cl_chk["loss"],
                "duplicates": max(0, len(d_rows) - 2) + max(0, len(d_cl_rows) - 1),
                "out_of_order": 0,
            },
            {"hidden_leaked": hidden_leaked},
        )

        # 7. multi_project (alpha vs beta vs paused vs unmapped)
        mp_beta = codex_dir / "mp_beta.jsonl"
        mp_beta_sid = f"cx-beta-{token}"
        mp_beta.write_text(
            codex_meta(mp_beta_sid, str(beta), 60)
            + codex_message("user", f"beta only {token}", "cx-b1", 61),
            encoding="utf-8",
        )
        mp_paused = codex_dir / "mp_paused.jsonl"
        mp_paused_sid = f"cx-paused-{token}"
        mp_paused.write_text(
            codex_meta(mp_paused_sid, str(paused_dir), 62)
            + codex_message("user", f"paused only {token}", "cx-ps1", 63),
            encoding="utf-8",
        )
        mp_unmapped = codex_dir / "mp_unmapped.jsonl"
        mp_unmapped_sid = f"cx-unmap-{token}"
        mp_unmapped.write_text(
            codex_meta(mp_unmapped_sid, str(unmapped_dir), 64)
            + codex_message("user", f"unmapped only {token}", "cx-um1", 65),
            encoding="utf-8",
        )
        collector.scan_once()
        beta_rows = _fetch_project_messages(hub, p_beta, f"codex:{mp_beta_sid}")
        alpha_has_beta = any(
            f"beta only {token}" in r["text"]
            for r in hub.db.execute("SELECT text FROM messages WHERE project_id=?", (p_alpha,)).fetchall()
        )
        paused_count = _count_project_messages(hub, p_paused)
        unmapped_hits = hub.db.execute(
            "SELECT count(*) FROM messages WHERE session_id=?", (f"codex:{mp_unmapped_sid}",)
        ).fetchone()[0]
        if alpha_has_beta or paused_count > 0 or unmapped_hits > 0:
            cross_project_leaks += int(alpha_has_beta) + paused_count + unmapped_hits
        mp_chk = _check_ordered(beta_rows, [("user", f"beta only {token}")])
        record(
            "multi_project",
            {
                **mp_chk,
                "ok": mp_chk["ok"] and not alpha_has_beta and paused_count == 0 and unmapped_hits == 0,
            },
            {
                "alpha_has_beta": alpha_has_beta,
                "paused_count": paused_count,
                "unmapped_hits": unmapped_hits,
                "cross_project_leaks": cross_project_leaks,
            },
        )

        # Replay idempotency check
        before_replay = _count_all_messages(hub)
        collector.scan_once()
        after_replay = _count_all_messages(hub)
        replay_ok = before_replay == after_replay

    passed = all(s["ok"] for s in scenarios.values()) and replay_ok and cross_project_leaks == 0
    return {
        "passed": passed,
        "seed": seed,
        "token": token,
        "scenarios": scenarios,
        "replay_idempotent": replay_ok,
        "total_expected_messages": total_expected,
        "total_actual_messages": total_actual,
        "loss": total_loss,
        "duplicates": total_dups,
        "out_of_order": total_ooo,
        "cross_project_leaks": cross_project_leaks,
    }


def generate_scale_corpus(
    root_dir: Path | str, scale: str = "S", seed: int = DEFAULT_SEED
) -> dict:
    """Generate a deterministic multi-source corpus and write expected.json."""
    if scale not in SCALE_PRESETS:
        raise ValueError(f"Unsupported scale {scale!r}; expected one of {tuple(SCALE_PRESETS)}")
    preset = SCALE_PRESETS[scale]
    rng = random.Random(seed)
    root = Path(root_dir).resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError(f"Corpus directory must be empty: {root}")
    root.mkdir(parents=True, exist_ok=True)

    projects = {
        "alpha": root / "projects/alpha",
        "beta": root / "projects/beta",
    }
    for p in projects.values():
        p.mkdir(parents=True, exist_ok=True)

    tools = ("codex", "claude", "cursor")
    source_count = preset["sources"]
    source_dirs: list[tuple[str, str, Path]] = []
    for i in range(source_count):
        tool = tools[i % len(tools)]
        name = f"{tool}-{i}"
        path = root / "sources" / name
        path.mkdir(parents=True, exist_ok=True)
        source_dirs.append((name, tool, path))

    total_files = preset["files"]
    total_messages = preset["messages"]
    base_per_file, remainder = divmod(total_messages, total_files)

    per_project = {"alpha": 0, "beta": 0}
    per_source_files = {name: 0 for name, _, _ in source_dirs}
    sample_tokens: list[dict] = []
    probe_target: dict | None = None
    msg_index = 0
    hasher = hashlib.sha256()

    for f_idx in range(total_files):
        name, tool, sdir = source_dirs[f_idx % source_count]
        proj_key = "alpha" if (f_idx % 2 == 0) else "beta"
        cwd = str(projects[proj_key])
        session_id = f"{tool}-s{seed % 10000}-{f_idx:05d}"
        file_path = sdir / f"session-{f_idx:05d}.jsonl"
        n_msgs = base_per_file + (1 if f_idx < remainder else 0)
        lines: list[str] = []
        if tool == "codex":
            lines.append(codex_meta(session_id, cwd, msg_index))
        for m_idx in range(n_msgs):
            role = "user" if m_idx % 2 == 0 else "assistant"
            tag = f"p0tok_{rng.randrange(10**9):09d}"
            text = (
                f"任务讨论 {tag} 项目 {proj_key} 文件 {f_idx} 序号 {m_idx}。"
                "确认验证码 TTL 为 300 秒，修改前核对边界测试。"
            )
            native_id = f"m-{f_idx}-{m_idx}"
            if tool == "codex":
                lines.append(codex_message(role, text, native_id, msg_index))
            elif tool == "claude":
                lines.append(claude_message(session_id, cwd, role, text, native_id, msg_index))
            else:
                lines.append(cursor_message(session_id, cwd, role, text, native_id, msg_index))
            per_project[proj_key] += 1
            if m_idx == 0 and len(sample_tokens) < 10:
                sample_tokens.append({"project": proj_key, "session_id": f"{tool}:{session_id}", "token": tag})
            msg_index += 1
        payload = "".join(lines)
        file_path.write_text(payload, encoding="utf-8")
        hasher.update(payload.encode("utf-8"))
        per_source_files[name] += 1
        if probe_target is None and tool == "codex":
            probe_target = {
                "path": str(file_path),
                "tool": tool,
                "session_id": session_id,
                "project": proj_key,
                "cwd": cwd,
            }

    manifest = {
        "scale": scale,
        "seed": seed,
        "sources": [{"name": n, "tool": t, "path": str(p)} for n, t, p in source_dirs],
        "projects": {k: str(v) for k, v in projects.items()},
        "expected_files": total_files,
        "expected_messages": msg_index,
        "per_project_messages": per_project,
        "per_source_files": per_source_files,
        "sample_tokens": sample_tokens,
        "probe_target": probe_target,
        "corpus_sha256": hasher.hexdigest(),
    }
    (root / "expected.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def append_probe_message(
    target_file: Path | str, tool: str, session_id: str, cwd: str, index: int, marker: str
) -> None:
    """Append a single unique probe record to target_file for incremental latency sampling."""
    path = Path(target_file)
    text = f"增量探针 {marker} index={index} 核对单文件追加延迟。"
    native_id = f"probe-{index}-{marker}"
    if tool == "codex":
        line = codex_message("user", text, native_id, 100_000 + index)
    elif tool == "claude":
        line = claude_message(session_id, cwd, "user", text, native_id, 100_000 + index)
    else:
        line = cursor_message(session_id, cwd, "user", text, native_id, 100_000 + index)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate or verify deterministic P0 ingestion corpus.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_edge = sub.add_parser("edge", help="Run the 7 deterministic edge-case scenarios.")
    p_edge.add_argument("--dir", required=True)
    p_edge.add_argument("--seed", type=int, default=DEFAULT_SEED)

    p_scale = sub.add_parser("scale", help="Generate a scale corpus (mini/S/M/L).")
    p_scale.add_argument("--dir", required=True)
    p_scale.add_argument("--scale", choices=tuple(SCALE_PRESETS), default="S")
    p_scale.add_argument("--seed", type=int, default=DEFAULT_SEED)

    args = parser.parse_args()
    if args.cmd == "edge":
        result = run_edge_case_suite(args.dir, seed=args.seed)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["passed"] else 1
    manifest = generate_scale_corpus(args.dir, scale=args.scale, seed=args.seed)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
