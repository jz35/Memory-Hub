"""Reproducible v0.8.2 P0 audit harness for LOC, duplication, static graph, and coverage.

Operates solely on Git-tracked files using Python stdlib and installed repo tools.
Never emits personal paths, usernames, credentials, or timestamps in frozen manifests.
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_TOTAL_LOC = 32_626
TARGET_MAX_LOC = 16_313
BASELINE_BACKEND_LOC = 26_176
BASELINE_FRONTEND_LOC = 6_450

FRONTEND_EXTS = (".ts", ".js", ".tsx", ".jsx", ".vue", ".css", ".scss")
TEST_NAME_MARKERS = (".test.", ".spec.")
KNOWN_BACKEND_BUCKETS = (
    "storage",
    "integrations",
    "modules",
    "ingestion",
    "api",
    "sync",
    "desktop",
    "retrieval",
    "sync_server",
    "root",
)
DYNAMIC_DECORATOR_HINTS = ("route", "command", "tool", "fixture", "property", "setter", "abstractmethod")
MAX_CORE_LINES = 450
MAX_INFRA_LINES = 650

_WS_RE = re.compile(r"\s+")
_ES_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?[^;'"\n]*?\s+from\s+['"]([^'"]+)['"]"""
    r"""|import\s+['"]([^'"]+)['"]"""
    r"""|import\s*\(\s*['"]([^'"]+)['"]\s*\)""",
    re.MULTILINE,
)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\()?['"]([^'"]+)['"]\)?""")


def _git_output(repo_root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=repo_root,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_filesystem(path: Path) -> str:
    try:
        if os.name == "nt":
            anchor = Path(path.resolve().anchor)
            buf = ctypes.create_unicode_buffer(64)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                str(anchor), None, 0, None, None, None, buf, len(buf)
            )
            if ok and buf.value:
                return buf.value
        elif hasattr(os, "statvfs"):
            res = subprocess.run(
                ["df", "-T", str(path.resolve())],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            lines = res.stdout.strip().splitlines()
            if res.returncode == 0 and len(lines) >= 2:
                parts = lines[1].split()
                if len(parts) >= 2:
                    return parts[1]
    except Exception:
        return "unknown"
    return "unknown"


def _cmd_version(cmd: list[str], cwd: Path) -> str:
    try:
        res = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            shell=(os.name == "nt" and cmd[0] in {"npm", "node"}),
        )
        if res.returncode == 0:
            return (res.stdout or res.stderr).strip().splitlines()[0]
    except Exception:
        return "unavailable"
    return "unavailable"


def _parse_schema_version(repo_root: Path) -> int | None:
    mig = repo_root / "src" / "memory_hub" / "storage" / "migrations.py"
    if not mig.is_file():
        return None
    tree = ast.parse(mig.read_text(encoding="utf-8"), filename=str(mig))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "SCHEMA_VERSION":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int):
                        return node.value.value
    return None


def _parse_config_fields(repo_root: Path) -> list[dict[str, str]]:
    cfg = repo_root / "src" / "memory_hub" / "config.py"
    if not cfg.is_file():
        return []
    tree = ast.parse(cfg.read_text(encoding="utf-8"), filename=str(cfg))
    fields: list[dict[str, str]] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "HubConfig":
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    default = ast.unparse(item.value) if item.value is not None else "<required>"
                    fields.append(
                        {
                            "name": item.target.id,
                            "type": ast.unparse(item.annotation),
                            "default": default,
                        }
                    )
    return fields


def _total_ram_gib() -> float | None:
    try:
        import psutil

        return round(psutil.virtual_memory().total / 2**30, 2)
    except Exception:
        return None


def collect_environment(repo_root: Path = REPO_ROOT) -> dict:
    """Collect reproducible host/toolchain/schema metadata without personal paths."""
    git_sha = _git_output(repo_root, "rev-parse", "HEAD").strip()
    branch = _git_output(repo_root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    dirty_tracked = [
        line
        for line in _git_output(repo_root, "status", "--porcelain", "--untracked-files=no").splitlines()
        if line.strip()
    ]
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "git_sha": git_sha,
        "git_branch": branch,
        "tracked_dirty_count": len(dirty_tracked),
        "os": platform.platform(),
        "machine": platform.machine(),
        "filesystem": _detect_filesystem(repo_root),
        "cpu_count": os.cpu_count(),
        "ram_gib": _total_ram_gib(),
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
        "node_version": _cmd_version(["node", "--version"], repo_root),
        "npm_version": _cmd_version(["npm", "--version"], repo_root),
        "pytest_version": _cmd_version([sys.executable, "-m", "pytest", "--version"], repo_root),
        "ruff_version": _cmd_version([sys.executable, "-m", "ruff", "--version"], repo_root),
        "schema_version": _parse_schema_version(repo_root),
        "config_fields": _parse_config_fields(repo_root),
    }


def is_frontend_test_file(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    name = parts[-1]
    return (
        "__tests__" in parts
        or any(marker in name for marker in TEST_NAME_MARKERS)
        or rel_posix.startswith("frontend/tests/")
    )


def backend_bucket(rel_posix: str) -> str:
    parts = rel_posix.split("/")
    if len(parts) >= 4 and parts[0] == "src" and parts[1] == "memory_hub":
        return parts[2]
    return "root"


def collect_production_loc(repo_root: Path = REPO_ROOT) -> dict:
    """Count physical lines for Git-tracked production files using frozen v0.8.2 rules."""
    tracked = sorted(
        line.strip().replace("\\", "/")
        for line in _git_output(repo_root, "ls-files").splitlines()
        if line.strip()
    )
    backend_files: list[dict] = []
    frontend_files: list[dict] = []
    excluded_tests: list[str] = []
    backend_by_module: dict[str, int] = defaultdict(int)
    backend_counts_by_module: dict[str, int] = defaultdict(int)

    for rel in tracked:
        path = repo_root / rel
        if not path.is_file():
            continue
        if rel.startswith("src/memory_hub/") and rel.endswith(".py"):
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            lines = len(text.splitlines())
            bucket = backend_bucket(rel)
            backend_by_module[bucket] += lines
            backend_counts_by_module[bucket] += 1
            backend_files.append(
                {
                    "path": rel,
                    "module": bucket,
                    "lines": lines,
                    "sha256": _sha256_bytes(raw),
                }
            )
        elif rel.startswith("frontend/src/") and rel.endswith(FRONTEND_EXTS):
            if is_frontend_test_file(rel):
                excluded_tests.append(rel)
                continue
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            lines = len(text.splitlines())
            frontend_files.append({"path": rel, "lines": lines, "sha256": _sha256_bytes(raw)})
        elif rel.startswith("frontend/tests/"):
            excluded_tests.append(rel)

    backend_total = sum(item["lines"] for item in backend_files)
    frontend_total = sum(item["lines"] for item in frontend_files)
    total = backend_total + frontend_total

    ordered_modules = {
        k: backend_by_module[k]
        for k in sorted(backend_by_module, key=lambda name: (-backend_by_module[name], name))
    }
    ordered_counts = {k: backend_counts_by_module[k] for k in ordered_modules}

    return {
        "rules": {
            "backend_glob": "src/memory_hub/**/*.py",
            "frontend_glob": "frontend/src/**/*.{ts,js,tsx,jsx,vue,css,scss}",
            "frontend_exclusions": ["*.test.*", "*.spec.*", "*/__tests__/*", "frontend/tests/**"],
            "line_count_method": "len(text.splitlines()) on UTF-8 decoded Git-tracked files",
        },
        "baseline_reference": {
            "backend_loc": BASELINE_BACKEND_LOC,
            "frontend_loc": BASELINE_FRONTEND_LOC,
            "total_loc": BASELINE_TOTAL_LOC,
            "target_max_loc": TARGET_MAX_LOC,
        },
        "totals": {
            "backend_files": len(backend_files),
            "backend_loc": backend_total,
            "frontend_files": len(frontend_files),
            "frontend_loc": frontend_total,
            "total_files": len(backend_files) + len(frontend_files),
            "total_loc": total,
            "delta_vs_baseline": total - BASELINE_TOTAL_LOC,
            "remaining_to_target": max(0, total - TARGET_MAX_LOC),
        },
        "backend_by_module": ordered_modules,
        "backend_file_counts_by_module": ordered_counts,
        "excluded_test_files": sorted(excluded_tests),
        "backend": backend_files,
        "frontend": frontend_files,
    }


def _normalize_lines(rel_posix: str, text: str) -> list[tuple[int, str]]:
    is_py = rel_posix.endswith(".py")
    is_css = rel_posix.endswith((".css", ".scss"))
    in_block_comment = False
    result: list[tuple[int, str]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not is_py:
            if in_block_comment:
                if "*/" in stripped:
                    stripped = stripped.split("*/", 1)[1].strip()
                    in_block_comment = False
                else:
                    continue
            while "/*" in stripped:
                before, after = stripped.split("/*", 1)
                if "*/" in after:
                    after = after.split("*/", 1)[1]
                    stripped = (before + " " + after).strip()
                else:
                    stripped = before.strip()
                    in_block_comment = True
                    break
            if not stripped:
                continue
        if is_py and stripped.startswith("#"):
            continue
        if not is_py and not is_css and stripped.startswith("//"):
            continue
        normalized = _WS_RE.sub(" ", stripped)
        if normalized:
            result.append((lineno, normalized))
    return result


def _measure_duplication_group(
    repo_root: Path,
    rel_paths: list[str],
    *,
    window_lines: int = 6,
    top_clusters: int = 20,
) -> dict:
    if window_lines < 2:
        raise ValueError("window_lines must be >= 2")

    normalized_by_file: dict[str, list[tuple[int, str]]] = {}
    kgram_hits: dict[tuple[str, ...], list[tuple[str, int, int]]] = defaultdict(list)
    total_norm_lines = 0

    for rel in sorted(rel_paths):
        path = repo_root / rel
        if not path.is_file():
            continue
        norm = _normalize_lines(rel, path.read_text(encoding="utf-8", errors="replace"))
        normalized_by_file[rel] = norm
        total_norm_lines += len(norm)
        if len(norm) < window_lines:
            continue
        texts = [item[1] for item in norm]
        for idx in range(len(norm) - window_lines + 1):
            key = tuple(texts[idx : idx + window_lines])
            kgram_hits[key].append((rel, idx, idx + window_lines))

    dup_lines_by_file: dict[str, set[int]] = defaultdict(set)
    cluster_rows: list[dict] = []

    for key, occurrences in kgram_hits.items():
        if len(occurrences) < 2:
            continue
        # Ensure at least two non-overlapping occurrences (avoid self-overlapping runs of identical lines).
        accepted: list[tuple[str, int, int]] = []
        last_by_file: dict[str, int] = {}
        for rel, start, end in occurrences:
            if rel in last_by_file and start < last_by_file[rel]:
                continue
            accepted.append((rel, start, end))
            last_by_file[rel] = end
        if len(accepted) < 2:
            continue

        for rel, start, end in accepted:
            norm = normalized_by_file[rel]
            for lineno, _ in norm[start:end]:
                dup_lines_by_file[rel].add(lineno)

        files_involved = sorted({item[0] for item in accepted})
        cluster_rows.append(
            {
                "occurrences": len(accepted),
                "window_lines": window_lines,
                "files": files_involved,
                "sample": "\n".join(key[:3]),
                "locations": [
                    {
                        "file": rel,
                        "start_line": normalized_by_file[rel][start][0],
                        "end_line": normalized_by_file[rel][end - 1][0],
                    }
                    for rel, start, end in accepted[:6]
                ],
            }
        )

    dup_total = sum(len(lines) for lines in dup_lines_by_file.values())
    pct = round((dup_total / total_norm_lines) * 100.0, 2) if total_norm_lines else 0.0

    # Deduplicate overlapping cluster reporting by prioritizing highest occurrence * window_lines.
    cluster_rows.sort(key=lambda c: (-c["occurrences"], -len(c["files"]), c["files"]))
    seen_anchors: set[tuple[str, int]] = set()
    distinct_clusters: list[dict] = []
    for row in cluster_rows:
        if any((loc["file"], loc["start_line"]) in seen_anchors for loc in row["locations"][:2]):
            continue
        for loc in row["locations"]:
            seen_anchors.add((loc["file"], loc["start_line"]))
        distinct_clusters.append(row)
        if len(distinct_clusters) >= top_clusters:
            break

    by_file = sorted(
        (
            {
                "file": rel,
                "duplicated_lines": len(lines),
                "normalized_lines": len(normalized_by_file[rel]),
                "rate_pct": round((len(lines) / len(normalized_by_file[rel])) * 100.0, 2)
                if normalized_by_file[rel]
                else 0.0,
            }
            for rel, lines in dup_lines_by_file.items()
        ),
        key=lambda item: (-item["duplicated_lines"], item["file"]),
    )
    return {
        "files_scanned": len(normalized_by_file),
        "total_normalized_lines": total_norm_lines,
        "unique_duplicated_lines": dup_total,
        "duplication_pct": pct,
        "top_files": by_file[:20],
        "top_clusters": distinct_clusters,
    }


def measure_duplication(
    repo_root: Path,
    py_files: list[str],
    fe_files: list[str],
    *,
    window_lines: int = 6,
) -> dict:
    """Measure non-overlapping duplicate lines separately and combined."""
    py_stats = _measure_duplication_group(repo_root, py_files, window_lines=window_lines)
    fe_stats = _measure_duplication_group(repo_root, fe_files, window_lines=window_lines)
    combined_norm = py_stats["total_normalized_lines"] + fe_stats["total_normalized_lines"]
    combined_dup = py_stats["unique_duplicated_lines"] + fe_stats["unique_duplicated_lines"]
    return {
        "parameters": {
            "window_lines": window_lines,
            "strip_blank_lines": True,
            "strip_single_line_comments": True,
            "strip_block_comments_non_python": True,
            "collapse_internal_whitespace": True,
            "overlap_double_counting": False,
        },
        "python": py_stats,
        "frontend": fe_stats,
        "combined": {
            "files_scanned": py_stats["files_scanned"] + fe_stats["files_scanned"],
            "total_normalized_lines": combined_norm,
            "unique_duplicated_lines": combined_dup,
            "duplication_pct": round((combined_dup / combined_norm) * 100.0, 2) if combined_norm else 0.0,
        },
    }


def _py_module_name(rel_posix: str) -> str:
    stripped = rel_posix
    if stripped.startswith("src/"):
        stripped = stripped[4:]
    if stripped.endswith(".py"):
        stripped = stripped[:-3]
    parts = stripped.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_py_imports(tree: ast.AST, rel_posix: str) -> list[str]:
    mod_name = _py_module_name(rel_posix)
    current_pkg = mod_name if rel_posix.endswith("/__init__.py") else mod_name.rsplit(".", 1)[0]
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module:
                    imports.append(node.module)
            else:
                parts = current_pkg.split(".")
                up = node.level - 1
                base = parts[: len(parts) - up] if up > 0 else parts
                if node.module:
                    imports.append(".".join([*base, node.module]))
                else:
                    for alias in node.names:
                        imports.append(".".join([*base, alias.name]))
    return imports


def _find_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Find directed elementary cycles deterministically using Tarjan SCC + cycle witness."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(graph.get(node, ())):
            if neighbor not in graph:
                continue
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            scc: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                scc.append(w)
                if w == node:
                    break
            if len(scc) > 1:
                sccs.append(sorted(scc))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return sccs


def _is_thin_wrapper(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if node.end_lineno is None or (node.end_lineno - node.lineno + 1) > 8:
        return False
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        if isinstance(body[0].value.value, str):
            body = body[1:]
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Call):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        return True
    return False


def _decorator_hints(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> list[str]:
    hints: list[str] = []
    for dec in node.decorator_list:
        text = ast.unparse(dec).lower()
        if any(hint in text for hint in DYNAMIC_DECORATOR_HINTS):
            hints.append(text)
    return hints


def _resolve_es_target(repo_root: Path, src_rel: str, spec: str) -> str | None:
    if not spec.startswith("."):
        return None
    src_dir = (repo_root / src_rel).parent
    raw = (src_dir / spec).resolve()
    candidates = [raw]
    for ext in FRONTEND_EXTS:
        candidates.append(Path(str(raw) + ext))
        candidates.append(raw / f"index{ext}")
    for cand in candidates:
        if cand.is_file():
            try:
                return cand.relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                return None
    return None


def analyze_static_graph(
    repo_root: Path,
    py_files: list[str],
    fe_files: list[str],
) -> dict:
    """Analyze Python/Frontend import graphs, cycles, thin wrappers, large files, and unreferenced defs."""
    py_mod_to_file: dict[str, str] = {}
    trees: dict[str, ast.AST] = {}
    large_files: list[dict] = []
    thin_wrappers: list[dict] = []
    top_level_defs: list[dict] = []

    for rel in sorted(py_files):
        path = repo_root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = len(text.splitlines())
        limit = MAX_INFRA_LINES if "/infrastructure/" in rel else MAX_CORE_LINES
        if lines > limit:
            large_files.append({"file": rel, "lines": lines, "budget": limit, "excess": lines - limit})
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError:
            continue
        trees[rel] = tree
        py_mod_to_file[_py_module_name(rel)] = rel

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_dunder = node.name.startswith("__") and node.name.endswith("__")
                decs = _decorator_hints(node)
                top_level_defs.append(
                    {
                        "file": rel,
                        "name": node.name,
                        "kind": "function",
                        "line": node.lineno,
                        "flags": (["dunder"] if is_dunder else [])
                        + (["decorated"] if decs else [])
                        + (["entrypoint"] if node.name in {"main", "cli_main"} else []),
                    }
                )
            elif isinstance(node, ast.ClassDef):
                is_proto = any(
                    (isinstance(b, ast.Name) and b.id == "Protocol")
                    or (isinstance(b, ast.Attribute) and b.attr == "Protocol")
                    for b in node.bases
                )
                top_level_defs.append(
                    {
                        "file": rel,
                        "name": node.name,
                        "kind": "class",
                        "line": node.lineno,
                        "flags": (["protocol"] if is_proto else [])
                        + (["decorated"] if _decorator_hints(node) else []),
                    }
                )

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_thin_wrapper(node):
                thin_wrappers.append(
                    {
                        "file": rel,
                        "name": node.name,
                        "line": node.lineno,
                        "span_lines": (node.end_lineno or node.lineno) - node.lineno + 1,
                    }
                )

    # Import graphs (package-level, module-level, file-level)
    pkg_graph: dict[str, set[str]] = defaultdict(set)
    mod_graph: dict[str, set[str]] = defaultdict(set)
    file_graph: dict[str, set[str]] = defaultdict(set)
    for rel, tree in trees.items():
        src_pkg = backend_bucket(rel)
        pkg_graph.setdefault(src_pkg, set())
        file_graph.setdefault(rel, set())
        parts = rel.split("/")
        src_mod = parts[3] if len(parts) >= 5 and parts[2] == "modules" else None
        if src_mod:
            mod_graph.setdefault(src_mod, set())

        for target in _resolve_py_imports(tree, rel):
            if not target.startswith("memory_hub"):
                continue
            target_file = py_mod_to_file.get(target)
            if target_file and target_file != rel:
                file_graph[rel].add(target_file)
            tparts = target.split(".")
            if len(tparts) >= 2:
                dst_pkg = tparts[1] if tparts[1] in KNOWN_BACKEND_BUCKETS else "root"
                if dst_pkg != src_pkg:
                    pkg_graph[src_pkg].add(dst_pkg)
            if src_mod and len(tparts) >= 3 and tparts[1] == "modules":
                dst_mod = tparts[2]
                if dst_mod != src_mod:
                    mod_graph[src_mod].add(dst_mod)

    # Collect static references across src/, tests/, and scripts/
    ref_counts: dict[str, int] = defaultdict(int)
    scan_dirs = [repo_root / "src", repo_root / "tests", repo_root / "scripts"]
    scan_files: list[Path] = []
    for base in scan_dirs:
        if base.is_dir():
            scan_files.extend(sorted(base.rglob("*.py")))
    for path in scan_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                ref_counts[node.id] += 1
            elif isinstance(node, ast.Attribute):
                ref_counts[node.attr] += 1
            elif isinstance(node, ast.alias):
                ref_counts[node.name.split(".")[-1]] += 1
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # Catch string-based dynamic dispatch/getattr/registry mentions conservatively.
                if node.value.isidentifier():
                    ref_counts[node.value] += 1

    unreferenced_defs = [
        item
        for item in top_level_defs
        if ref_counts.get(item["name"], 0) == 0 and not item["flags"]
    ]
    unreferenced_flagged = [
        item
        for item in top_level_defs
        if ref_counts.get(item["name"], 0) == 0 and item["flags"]
    ]

    # Frontend static ES import graph & reachability from main.tsx
    fe_set = set(fe_files)
    fe_graph: dict[str, set[str]] = {rel: set() for rel in sorted(fe_files)}
    for rel in sorted(fe_files):
        path = repo_root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        specs = []
        if rel.endswith((".css", ".scss")):
            specs.extend(_CSS_IMPORT_RE.findall(text))
        else:
            for m1, m2, m3 in _ES_IMPORT_RE.findall(text):
                specs.append(m1 or m2 or m3)
            specs.extend(_CSS_IMPORT_RE.findall(text))
        for spec in specs:
            resolved = _resolve_es_target(repo_root, rel, spec)
            if resolved and resolved in fe_set:
                fe_graph[rel].add(resolved)

    entrypoint = "frontend/src/main.tsx"
    reachable: set[str] = set()
    if entrypoint in fe_graph:
        stack = [entrypoint]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(fe_graph.get(cur, ()))
    fe_unreachable = sorted(fe_set - reachable) if entrypoint in fe_graph else []

    # Frontend large files
    for rel in sorted(fe_files):
        path = repo_root / rel
        if not path.is_file():
            continue
        lines = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
        if lines > MAX_CORE_LINES:
            large_files.append({"file": rel, "lines": lines, "budget": MAX_CORE_LINES, "excess": lines - MAX_CORE_LINES})

    large_files.sort(key=lambda item: (-item["lines"], item["file"]))

    return {
        "python": {
            "files_analyzed": len(trees),
            "module_cycles": _find_cycles(mod_graph),
            "package_cycles": _find_cycles(pkg_graph),
            "file_cycles": _find_cycles(file_graph),
            "package_edges": {k: sorted(v) for k, v in sorted(pkg_graph.items())},
            "module_edges": {k: sorted(v) for k, v in sorted(mod_graph.items())},
            "thin_wrapper_count": len(thin_wrappers),
            "thin_wrappers_top": thin_wrappers[:60],
            "unreferenced_top_level_count": len(unreferenced_defs),
            "unreferenced_top_level": unreferenced_defs[:80],
            "unreferenced_flagged_count": len(unreferenced_flagged),
        },
        "frontend": {
            "files_analyzed": len(fe_files),
            "entrypoint": entrypoint,
            "reachable_count": len(reachable),
            "unreachable_files": fe_unreachable,
            "cycles": _find_cycles(fe_graph),
        },
        "large_files": large_files,
    }


def _executable_lines(py_path: Path) -> set[int]:
    tree = ast.parse(py_path.read_text(encoding="utf-8", errors="replace"), filename=str(py_path))
    lines: set[int] = set()
    doc_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                val = node.body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    doc_nodes.add(id(node.body[0]))
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt) and id(node) not in doc_nodes and hasattr(node, "lineno"):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                lines.add(node.lineno)
            elif not isinstance(node, (ast.Pass,)):
                lines.add(node.lineno)
    return lines


def run_python_line_coverage(
    repo_root: Path = REPO_ROOT,
    pytest_args: list[str] | None = None,
) -> dict:
    """Measure Python line coverage across src/memory_hub via stdlib sys.monitoring."""
    if not hasattr(sys, "monitoring"):
        raise RuntimeError("sys.monitoring line coverage requires Python 3.12+")
    import pytest

    src_prefix = (repo_root / "src" / "memory_hub").resolve()
    src_str = str(src_prefix)
    executed: dict[str, set[int]] = defaultdict(set)
    file_cache: dict[str, str | None] = {}

    tool_id = getattr(sys.monitoring, "COVERAGE_ID", 1)
    engine = "stdlib sys.monitoring"

    def _norm_target(filename: str) -> str | None:
        if filename in file_cache:
            return file_cache[filename]
        if filename.startswith("<") or not filename.endswith(".py"):
            file_cache[filename] = None
            return None
        try:
            resolved = Path(filename).resolve()
            if resolved.is_relative_to(src_prefix) or str(resolved).startswith(src_str):
                rel = resolved.relative_to(repo_root.resolve()).as_posix()
                file_cache[filename] = rel
                return rel
        except (OSError, ValueError):
            pass
        file_cache[filename] = None
        return None

    def _on_line(code, lineno: int):
        rel = _norm_target(code.co_filename)
        if rel is None:
            return sys.monitoring.DISABLE
        executed[rel].add(lineno)
        return None

    class _CounterPlugin:
        def __init__(self) -> None:
            self.passed = 0
            self.failed = 0
            self.skipped = 0
            self.errors = 0

        def pytest_runtest_logreport(self, report) -> None:
            if report.when == "call":
                if report.passed:
                    self.passed += 1
                elif report.failed:
                    self.failed += 1
                elif report.skipped:
                    self.skipped += 1
            elif report.when == "setup" and report.skipped:
                self.skipped += 1
            elif report.when in {"setup", "teardown"} and report.failed:
                self.errors += 1

    plugin = _CounterPlugin()
    args = list(pytest_args) if pytest_args else ["-q"]
    repo_str = str(repo_root.resolve())
    inserted_repo = False
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
        inserted_repo = True
    sys.monitoring.use_tool_id(tool_id, "v082_p0_audit")
    try:
        sys.monitoring.register_callback(tool_id, sys.monitoring.events.LINE, _on_line)
        sys.monitoring.set_events(tool_id, sys.monitoring.events.LINE)
        exit_code = int(pytest.main(args, plugins=[plugin]))
    finally:
        sys.monitoring.set_events(tool_id, 0)
        sys.monitoring.register_callback(tool_id, sys.monitoring.events.LINE, None)
        sys.monitoring.free_tool_id(tool_id)
        if inserted_repo and repo_str in sys.path:
            sys.path.remove(repo_str)

    per_file: list[dict] = []
    mod_exec: dict[str, int] = defaultdict(int)
    mod_total: dict[str, int] = defaultdict(int)
    total_exec = 0
    total_stmts = 0

    for py_path in sorted(src_prefix.rglob("*.py")):
        rel = py_path.relative_to(repo_root.resolve()).as_posix()
        stmts = _executable_lines(py_path)
        hit = stmts & executed.get(rel, set())
        bucket = backend_bucket(rel)
        mod_exec[bucket] += len(hit)
        mod_total[bucket] += len(stmts)
        total_exec += len(hit)
        total_stmts += len(stmts)
        per_file.append(
            {
                "file": rel,
                "module": bucket,
                "executed_lines": len(hit),
                "executable_lines": len(stmts),
                "coverage_pct": round((len(hit) / len(stmts)) * 100.0, 2) if stmts else 100.0,
            }
        )

    per_module = {
        mod: {
            "executed_lines": mod_exec[mod],
            "executable_lines": mod_total[mod],
            "coverage_pct": round((mod_exec[mod] / mod_total[mod]) * 100.0, 2) if mod_total[mod] else 100.0,
        }
        for mod in sorted(mod_total, key=lambda name: (-mod_total[name], name))
    }
    return {
        "engine": engine,
        "coverage_py_installed": False,
        "method": "AST stmt line starts (excluding docstrings and pass) vs sys.monitoring LINE events",
        "command": f"pytest {' '.join(args)}",
        "pytest_exit_code": exit_code,
        "counts": {
            "passed": plugin.passed,
            "failed": plugin.failed,
            "skipped": plugin.skipped,
            "errors": plugin.errors,
        },
        "overall": {
            "executed_lines": total_exec,
            "executable_lines": total_stmts,
            "coverage_pct": round((total_exec / total_stmts) * 100.0, 2) if total_stmts else 100.0,
        },
        "per_module": per_module,
        "lowest_files": sorted(per_file, key=lambda item: (item["coverage_pct"], -item["executable_lines"]))[:25],
    }


def build_manifest(loc_data: dict) -> dict:
    """Produce a deterministic, machine-independent frozen LOC manifest."""
    return {
        "schema": "v0.8.2-production-loc-manifest/v1",
        "rules": loc_data["rules"],
        "baseline_reference": loc_data["baseline_reference"],
        "totals": loc_data["totals"],
        "backend_by_module": loc_data["backend_by_module"],
        "backend_file_counts_by_module": loc_data["backend_file_counts_by_module"],
        "excluded_test_files": loc_data["excluded_test_files"],
        "backend": loc_data["backend"],
        "frontend": loc_data["frontend"],
    }


def compare_manifest(manifest: dict, current_loc: dict) -> dict:
    """Compare current production LOC against a frozen baseline manifest."""
    old_total = manifest["totals"]["total_loc"]
    new_total = current_loc["totals"]["total_loc"]
    old_mods = manifest["backend_by_module"]
    new_mods = current_loc["backend_by_module"]
    all_mods = sorted(set(old_mods) | set(new_mods))
    module_deltas = {
        mod: {
            "baseline": old_mods.get(mod, 0),
            "current": new_mods.get(mod, 0),
            "delta": new_mods.get(mod, 0) - old_mods.get(mod, 0),
        }
        for mod in all_mods
    }
    old_files = {item["path"] for item in manifest["backend"] + manifest["frontend"]}
    new_files = {item["path"] for item in current_loc["backend"] + current_loc["frontend"]}
    target = manifest["baseline_reference"]["target_max_loc"]
    return {
        "baseline_total_loc": old_total,
        "current_total_loc": new_total,
        "net_delta": new_total - old_total,
        "target_max_loc": target,
        "remaining_to_target": max(0, new_total - target),
        "meets_target": new_total <= target,
        "backend_delta": current_loc["totals"]["backend_loc"] - manifest["totals"]["backend_loc"],
        "frontend_delta": current_loc["totals"]["frontend_loc"] - manifest["totals"]["frontend_loc"],
        "module_deltas": module_deltas,
        "added_files": sorted(new_files - old_files),
        "removed_files": sorted(old_files - new_files),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run reproducible v0.8.2 P0 audit harness.")
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument("--out", default="work/v082-p0/audit.json")
    parser.add_argument("--write-manifest", default="")
    parser.add_argument("--compare-manifest", default="")
    parser.add_argument("--window-lines", type=int, default=6)
    parser.add_argument("--with-coverage", action="store_true")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    loc_data = collect_production_loc(repo_root)

    if args.write_manifest:
        dest = Path(args.write_manifest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        manifest = build_manifest(loc_data)
        dest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "manifest_path": str(dest.as_posix()),
                    "total_loc": manifest["totals"]["total_loc"],
                    "backend_loc": manifest["totals"]["backend_loc"],
                    "frontend_loc": manifest["totals"]["frontend_loc"],
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.compare_manifest:
        baseline = json.loads(Path(args.compare_manifest).read_text(encoding="utf-8"))
        diff = compare_manifest(baseline, loc_data)
        print(json.dumps(diff, ensure_ascii=False, indent=2))
        return 0

    py_files = [item["path"] for item in loc_data["backend"]]
    fe_files = [item["path"] for item in loc_data["frontend"]]
    report = {
        "environment": collect_environment(repo_root),
        "loc": {k: v for k, v in loc_data.items() if k not in {"backend", "frontend"}},
        "duplication": measure_duplication(repo_root, py_files, fe_files, window_lines=args.window_lines),
        "static_graph": analyze_static_graph(repo_root, py_files, fe_files),
        "coverage": run_python_line_coverage(repo_root) if args.with_coverage else None,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "report_path": str(out_path.as_posix()),
        "total_loc": loc_data["totals"]["total_loc"],
        "backend_loc": loc_data["totals"]["backend_loc"],
        "frontend_loc": loc_data["totals"]["frontend_loc"],
        "duplication_python_pct": report["duplication"]["python"]["duplication_pct"],
        "duplication_frontend_pct": report["duplication"]["frontend"]["duplication_pct"],
        "duplication_combined_pct": report["duplication"]["combined"]["duplication_pct"],
        "module_cycles": len(report["static_graph"]["python"]["module_cycles"]),
        "package_cycles": len(report["static_graph"]["python"]["package_cycles"]),
        "file_cycles": len(report["static_graph"]["python"]["file_cycles"]),
        "large_files": len(report["static_graph"]["large_files"]),
        "coverage_pct": report["coverage"]["overall"]["coverage_pct"] if report["coverage"] else None,
        "coverage_counts": report["coverage"]["counts"] if report["coverage"] else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if report["coverage"] and report["coverage"]["pytest_exit_code"] != 0:
        return int(report["coverage"]["pytest_exit_code"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
