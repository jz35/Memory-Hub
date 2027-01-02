"""Shift-left quality gates enforcing tight code budget, zero stubs, and FTS5 query plans."""

from __future__ import annotations

import ast
from contextlib import closing
from pathlib import Path
import re

from memory_hub.storage.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULES_ROOT = REPO_ROOT / "src" / "memory_hub" / "modules"
SCOPED_FILES = [
    *sorted(MODULES_ROOT.rglob("*.py")),
    REPO_ROOT / "src" / "memory_hub" / "ingestion" / "targeted_scheduler.py",
]
MAX_CORE_LINES = 450
MAX_INFRA_LINES = 650
_PERSONAL_PATH_RE = re.compile(r"(?:C:\\Users\\|/Users/)")
_STUB_MARKER_RE = re.compile(r"\b(?:TODO|FIXME|HACK)\b")


def _is_protocol_class(node: ast.ClassDef) -> bool:
    return any(
        (isinstance(base, ast.Name) and base.id == "Protocol")
        or (isinstance(base, ast.Attribute) and base.attr == "Protocol")
        for base in node.bases
    )


def _is_empty_or_stub_body(body: list[ast.stmt]) -> bool:
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return True
    if isinstance(stmt, ast.Raise) and isinstance(stmt.exc, (ast.Name, ast.Call)):
        exc_name = stmt.exc.id if isinstance(stmt.exc, ast.Name) else getattr(stmt.exc.func, "id", "")
        return exc_name == "NotImplementedError"
    return False


def test_new_modules_stay_lean_and_slop_free():
    violations: list[str] = []
    for path in SCOPED_FILES:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        limit = MAX_INFRA_LINES if "/infrastructure/" in rel else MAX_CORE_LINES
        if len(lines) > limit:
            violations.append(f"{rel}: {len(lines)} lines exceeds {limit}-line budget")
        if _PERSONAL_PATH_RE.search(text):
            violations.append(f"{rel}: contains hardcoded personal path")
        if _STUB_MARKER_RE.search(text):
            violations.append(f"{rel}: contains unresolved TODO/FIXME/HACK marker")

        tree = ast.parse(text, filename=rel)
        protocol_funcs: set[ast.AST] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and _is_protocol_class(node):
                for item in node.body:
                    protocol_funcs.add(item)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node not in protocol_funcs:
                if _is_empty_or_stub_body(node.body):
                    violations.append(f"{rel}:{node.lineno}: stub/empty function {node.name}")

    assert not violations, "Shift-left anti-slop violations:\n" + "\n".join(violations)


def test_fts5_search_query_plan_drives_from_hit_cte(tmp_path):
    with closing(HubStore(tmp_path / "plan.sqlite3")) as store:
        pid = store.create_project("PlanProj", [])
        for i in range(50):
            store.add_message(
                pid, "s1", "codex", f"m{i}", "user", f"token_{i} sample body", source="fix", position=i
            )
        sql = (
            "EXPLAIN QUERY PLAN "
            "WITH hit AS MATERIALIZED ("
            "SELECT message_id, bm25(message_fts) AS relevance FROM message_fts WHERE message_fts MATCH ?) "
            "SELECT m.id, m.seq, m.timestamp, m.collected_at, min(hit.relevance) "
            "FROM hit CROSS JOIN messages m ON m.id=hit.message_id "
            "JOIN sessions s ON s.id=m.session_id "
            "WHERE m.project_id=? AND m.seq<=? GROUP BY m.id"
        )
        rows = [tuple(r) for r in store.db.execute(sql, ('"token_5"', pid, 1000)).fetchall()]
        details = [r[3] for r in rows]
        hit_idx = next((i for i, d in enumerate(details) if "SCAN hit" in d), -1)
        msg_idx = next((i for i, d in enumerate(details) if "m USING" in d), -1)
        assert hit_idx != -1, f"Expected FTS5 hit CTE scan first, got: {details}"
        assert msg_idx > hit_idx, f"Expected messages lookup after hit CTE, got: {details}"


def test_production_search_plan_uses_fts_meta_without_messages_scan(tmp_path):
    with closing(HubStore(tmp_path / "prod_plan.sqlite3")) as store:
        pid = store.create_project("ProdPlanProj", [])
        for i in range(50):
            store.add_message(
                pid, "s1", "codex", f"m{i}", "user", f"token_{i} sample body", source="fix", position=i
            )
        sql, args, _excl = store.search.build_query('"token_5"', pid, 1000)
        assert sql
        details = [r[3] for r in store.db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall()]
        assert any("message_fts" in d for d in details), f"Expected message_fts driver, got: {details}"
        assert any(("fts_meta" in d or "SEARCH fm USING" in d) and "PRIMARY KEY" in d for d in details), (
            f"Expected fts_meta PRIMARY KEY lookup, got: {details}"
        )
        assert not any("SCAN messages" in d for d in details), f"Unexpected SCAN messages: {details}"
        assert not any("TEMP B-TREE FOR GROUP BY" in d for d in details), (
            f"Unexpected TEMP B-TREE FOR GROUP BY: {details}"
        )

