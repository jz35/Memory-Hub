"""Unit tests for scripts/v082_p0_audit.py using isolated synthetic Git repos."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "v082_p0_audit.py"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("v082_p0_audit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_git_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    return root


def test_collect_production_loc_and_exclusions(tmp_path):
    mod = _load_audit_module()
    repo = _init_git_repo(
        tmp_path,
        {
            "src/memory_hub/__init__.py": "a = 1\nb = 2\n",
            "src/memory_hub/storage/db.py": "x = 1\ny = 2\nz = 3\n",
            "src/memory_hub/api/web.py": "def f():\n    return 1\n",
            "frontend/src/main.tsx": "import './app';\nconsole.log(1);\n",
            "frontend/src/app.ts": "export const v = 1;\n",
            "frontend/src/app.test.ts": "test('x', () => {});\n",
            "frontend/src/app.spec.tsx": "test('y', () => {});\n",
            "frontend/src/__tests__/helper.ts": "export const h = 1;\n",
            "frontend/tests/e2e.test.mjs": "export default 1;\n",
            "docs/note.md": "ignored\n",
        },
    )

    loc = mod.collect_production_loc(repo)
    assert loc["totals"]["backend_files"] == 3
    assert loc["totals"]["backend_loc"] == 7
    assert loc["totals"]["frontend_files"] == 2
    assert loc["totals"]["frontend_loc"] == 3
    assert loc["totals"]["total_loc"] == 10
    assert loc["backend_by_module"] == {"storage": 3, "api": 2, "root": 2}
    assert sorted(loc["excluded_test_files"]) == [
        "frontend/src/__tests__/helper.ts",
        "frontend/src/app.spec.tsx",
        "frontend/src/app.test.ts",
        "frontend/tests/e2e.test.mjs",
    ]


def test_measure_duplication_normalizes_and_avoids_double_counting(tmp_path):
    mod = _load_audit_module()
    dup_block = "\n".join(f"line_{i} = val_{i} + 1" for i in range(8))
    repo = _init_git_repo(
        tmp_path,
        {
            "src/memory_hub/a.py": f"# comment one\n\n{dup_block}\n# tail\n",
            "src/memory_hub/b.py": f"  # comment two\n{dup_block}\n",
            "src/memory_hub/c.py": "unique_1 = 1\nunique_2 = 2\nunique_3 = 3\n",
            "frontend/src/x.ts": "// c\nconst a = 1;\nconst b = 2;\nconst c = 3;\n",
        },
    )
    py_files = ["src/memory_hub/a.py", "src/memory_hub/b.py", "src/memory_hub/c.py"]
    fe_files = ["frontend/src/x.ts"]

    stats = mod.measure_duplication(repo, py_files, fe_files, window_lines=6)
    py = stats["python"]
    assert py["total_normalized_lines"] == 8 + 8 + 3
    # 8 lines in a.py + 8 lines in b.py (no double-counting from overlapping 6-line windows)
    assert py["unique_duplicated_lines"] == 16
    assert py["duplication_pct"] == round((16 / 19) * 100.0, 2)
    assert stats["frontend"]["unique_duplicated_lines"] == 0
    assert stats["frontend"]["duplication_pct"] == 0.0
    assert stats["parameters"]["overlap_double_counting"] is False


def test_static_graph_detects_cycles_and_unreferenced_defs(tmp_path):
    mod = _load_audit_module()
    repo = _init_git_repo(
        tmp_path,
        {
            "src/memory_hub/__init__.py": "",
            "src/memory_hub/api/__init__.py": "",
            "src/memory_hub/api/a.py": (
                "from memory_hub.storage.b import used_fn\n"
                "def dead_helper():\n"
                "    return 42\n"
                "def caller():\n"
                "    return used_fn()\n"
            ),
            "src/memory_hub/storage/__init__.py": "",
            "src/memory_hub/storage/b.py": (
                "from memory_hub.api.a import caller\n"
                "def used_fn():\n"
                "    return 1\n"
                "def loop_back():\n"
                "    return caller()\n"
            ),
            "frontend/src/main.tsx": "import './style.css';\nimport {u} from './used';\nconsole.log(u);\n",
            "frontend/src/style.css": "body { margin: 0; }\n",
            "frontend/src/used.ts": "export const u = 1;\n",
            "frontend/src/preview.tsx": "export const p = 2;\n",
        },
    )
    py_files = [
        "src/memory_hub/__init__.py",
        "src/memory_hub/api/__init__.py",
        "src/memory_hub/api/a.py",
        "src/memory_hub/storage/__init__.py",
        "src/memory_hub/storage/b.py",
    ]
    fe_files = [
        "frontend/src/main.tsx",
        "frontend/src/style.css",
        "frontend/src/used.ts",
        "frontend/src/preview.tsx",
    ]

    graph = mod.analyze_static_graph(repo, py_files, fe_files)
    assert ["api", "storage"] in graph["python"]["package_cycles"]
    assert ["src/memory_hub/api/a.py", "src/memory_hub/storage/b.py"] in graph["python"]["file_cycles"]
    unref_names = {item["name"] for item in graph["python"]["unreferenced_top_level"]}
    assert "dead_helper" in unref_names
    assert "used_fn" not in unref_names
    assert "caller" not in unref_names
    assert graph["frontend"]["unreachable_files"] == ["frontend/src/preview.tsx"]


def test_compare_manifest_computes_net_deltas(tmp_path):
    mod = _load_audit_module()
    repo = _init_git_repo(
        tmp_path,
        {
            "src/memory_hub/storage/db.py": "a = 1\nb = 2\nc = 3\n",
            "frontend/src/main.tsx": "export const x = 1;\n",
        },
    )
    old_loc = mod.collect_production_loc(repo)
    manifest = mod.build_manifest(old_loc)

    (repo / "src/memory_hub/storage/db.py").write_text("a = 1\n", encoding="utf-8")
    new_file = repo / "src/memory_hub/api/new.py"
    new_file.parent.mkdir(parents=True, exist_ok=True)
    new_file.write_text("z = 9\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)

    new_loc = mod.collect_production_loc(repo)
    diff = mod.compare_manifest(manifest, new_loc)
    assert diff["baseline_total_loc"] == 4
    assert diff["current_total_loc"] == 3
    assert diff["net_delta"] == -1
    assert diff["module_deltas"]["storage"]["delta"] == -2
    assert diff["module_deltas"]["api"]["delta"] == 1
    assert diff["added_files"] == ["src/memory_hub/api/new.py"]
    assert diff["removed_files"] == []
