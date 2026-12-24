"""Static AST architecture checks enforcing modular monolith boundaries and acyclic deps."""

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "memory_hub"
MODULES_ROOT = SRC_ROOT / "modules"

DOMAIN_FORBIDDEN_PREFIXES = (
    "sqlite3",
    "subprocess",
    "httpx",
    "starlette",
    "uvicorn",
    "mcp",
    "watchfiles",
    "memory_hub.storage",
    "memory_hub.api",
    "memory_hub.desktop",
    "memory_hub.ingestion",
    "memory_hub.integrations",
    "memory_hub.sync",
    "memory_hub.sync_server",
)

APPLICATION_FORBIDDEN_PREFIXES = (
    "sqlite3",
    "starlette",
    "uvicorn",
    "mcp",
    "memory_hub.storage",
    "memory_hub.api",
    "memory_hub.desktop",
)


def _module_name_for(py_file: Path) -> str:
    rel = py_file.relative_to(SRC_ROOT.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    current_pkg = _module_name_for(py_file)
    if py_file.name != "__init__.py":
        current_pkg = current_pkg.rsplit(".", 1)[0]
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


def _matches_prefix(target: str, prefixes: tuple[str, ...]) -> bool:
    return any(target == p or target.startswith(p + ".") for p in prefixes)


def _module_of(dotted: str) -> str | None:
    prefix = "memory_hub.modules."
    if not dotted.startswith(prefix):
        return None
    rest = dotted[len(prefix) :]
    return rest.split(".", 1)[0] if rest else None


def test_module_layer_imports_and_public_boundaries():
    violations: list[str] = []
    graph: dict[str, set[str]] = {}

    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(SRC_ROOT)
        mod_name = _module_name_for(py_file)
        src_module = _module_of(mod_name)
        imports = _resolve_imports(py_file)

        if src_module:
            graph.setdefault(src_module, set())
            parts = rel.parts
            layer = parts[2] if len(parts) > 2 else ""

            for target in imports:
                if layer == "domain":
                    if _matches_prefix(target, DOMAIN_FORBIDDEN_PREFIXES):
                        violations.append(f"{rel}: domain imports forbidden {target}")
                    if target.startswith(f"memory_hub.modules.{src_module}.application") or target.startswith(
                        f"memory_hub.modules.{src_module}.infrastructure"
                    ):
                        violations.append(f"{rel}: domain imports outer layer {target}")
                elif layer == "application":
                    if _matches_prefix(target, APPLICATION_FORBIDDEN_PREFIXES):
                        violations.append(f"{rel}: application imports forbidden {target}")
                    if target.startswith(f"memory_hub.modules.{src_module}.infrastructure"):
                        violations.append(f"{rel}: application imports infrastructure {target}")

                dst_module = _module_of(target)
                if dst_module and dst_module != src_module:
                    graph[src_module].add(dst_module)
                    allowed = {
                        f"memory_hub.modules.{dst_module}",
                        f"memory_hub.modules.{dst_module}.public",
                    }
                    if target not in allowed:
                        violations.append(f"{rel}: cross-module private import {target}")
        else:
            for target in imports:
                dst_module = _module_of(target)
                if dst_module:
                    allowed = {
                        f"memory_hub.modules.{dst_module}",
                        f"memory_hub.modules.{dst_module}.public",
                    }
                    if target not in allowed:
                        violations.append(f"{rel}: external private module import {target}")

    assert not violations, "Architecture violations:\n" + "\n".join(violations)

    # Detect cycles across modules
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> None:
        if node in visiting:
            raise AssertionError(f"Module dependency cycle involving {node}")
        if node in visited:
            return
        visiting.add(node)
        for dep in graph.get(node, ()):
            _dfs(dep)
        visiting.remove(node)
        visited.add(node)

    for node in sorted(graph):
        _dfs(node)
