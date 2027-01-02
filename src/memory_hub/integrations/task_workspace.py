"""Isolated Git checkouts. Only the task checkout gets a new index and branch."""

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from ..collaboration_models import WorkspaceSnapshot, DiffManifest
from ..common import canonical
from .collaboration_policy import digest, require, safe_path, rules_digest, redact


@dataclass(frozen=True)
class Workspace:
    project: str
    task: str
    id: str
    path: Path
    snapshot: WorkspaceSnapshot
    base_commit: str
    git_dir: str


def environment():
    return {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LANG", "LC_ALL", "PATHEXT"}
    }


def syntax_command(argv):
    if getattr(sys, "frozen", False) and argv[0] == sys.executable:
        require(len(argv) == 6 and list(argv[1:5]) == ["-I", "-S", "-m", "py_compile"])
        return [sys.executable, "--collaboration-syntax", argv[-1]]
    return argv


def safe_git_env(base_env, *, strict_config=False, index=None):
    env = {key: value for key, value in base_env.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        LC_ALL="C",
    )
    if strict_config:
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_LITERAL_PATHSPECS="1",
            GIT_NO_REPLACE_OBJECTS="1",
        )
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def git(root, *args, data=b"", index=None):
    env = safe_git_env(environment(), strict_config=True, index=index)
    cmd = [
        "git",
        "-c",
        "core.hooksPath=" + os.devnull,
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.autocrlf=false",
        "-c",
        "user.name=Memory Hub",
        "-c",
        "user.email=local@memory.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "gc.auto=0",
        "-c",
        "submodule.recurse=false",
        *args,
    ]
    result = subprocess.run(cmd, cwd=root, input=data, capture_output=True, env=env, timeout=90,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise ValueError(f"git {args[0]} failed ({result.returncode})")
    return result.stdout


def rev(root, *args):
    return git(root, "rev-parse", *args).decode().rstrip("\r\n")


def inspect_checkout(root):
    root = Path(root)
    require(root.is_absolute() and root.resolve() == root and root.is_dir(), "invalid checkout")
    top, common, gd, head, branch = rev(
        root,
        "--path-format=absolute",
        "--show-toplevel",
        "--git-common-dir",
        "--absolute-git-dir",
        "HEAD",
        "--abbrev-ref",
        "HEAD",
    ).splitlines()
    require(
        Path(top).resolve() == root
        and not any(
            (Path(gd) / name).exists()
            for name in (
                "MERGE_HEAD",
                "CHERRY_PICK_HEAD",
                "rebase-merge",
                "rebase-apply",
                "REVERT_HEAD",
                "index.lock",
            )
        ),
        "checkout busy or wrong root",
    )
    return canonical(common), str(Path(gd).resolve()), head, branch


def index_digest(gd):
    index = Path(gd) / "index"
    require(index.is_file() and not index.is_symlink(), "missing Git index")
    return hashlib.sha256(index.read_bytes()).hexdigest()


def entries(root, tree=None):
    raw = git(root, "ls-tree", "-rz", tree) if tree else git(root, "ls-files", "--stage", "-z")
    result = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, second, third = meta.decode().split()
        require(tree or third == "0", "unmerged index")
        result[path.decode()] = [mode, third if tree else second]
    return result


def checked_path(root, name):
    path = safe_path(root, name)
    require(
        path.name.casefold()
        not in {
            ".env",
            ".npmrc",
            ".netrc",
            "id_rsa",
            "id_ed25519",
            "credentials.json",
            "settings.local.json",
            ".git-credentials",
            "admin.token",
            "read.token",
        }
        and not path.name.casefold().startswith(".env.")
        and path.suffix.lower() not in {".pem", ".p12", ".key", ".pfx"},
        "sensitive path",
    )
    require(
        not any((p / ".git").exists() for p in path.parents if p != root and root in p.parents),
        "nested repository",
    )
    return path


def read_file(root, name):
    path = checked_path(root, name)
    if not path.exists():
        return None
    st = path.stat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "unsupported file type")
    data = path.read_bytes()
    end = checked_path(root, name).stat()
    require(
        os.path.samestat(st, end) and (end.st_mtime_ns, end.st_size) == (st.st_mtime_ns, st.st_size),
        "file changed",
    )
    return data


def describe(data, mode="100644"):
    return None if data is None else [mode, hashlib.sha256(data).hexdigest()]


def mode_at(path, default):
    if os.name == "nt":
        return default
    return "100755" if path.stat().st_mode & stat.S_IXUSR else "100644"


def worker_entry(root, name, index, base):
    # A link is represented by its literal target, never by the target's contents.
    parent, _, leaf = name.rpartition("/")
    directory = checked_path(root, parent) if parent else root
    require(leaf not in ("", ".", "..") and "\\" not in leaf and ":" not in leaf)
    path = directory / leaf
    if path.is_symlink():
        return "120000", os.fsencode(os.readlink(path))
    mode, oid = index.get(name, ["100644", ""])
    if mode == "160000":
        require(not path.exists() or path.is_dir(), "ambiguous gitlink")
        return mode, oid.encode("ascii")
    data = read_file(root, name)
    if data is None:
        return mode, None
    if mode == "120000":
        return mode, data
    require(mode in ("100644", "100755"))
    original = base.get(name, ["100644"])[0]
    return (mode if mode != original else mode_at(path, mode)), data


def scan(root, names, modes, *, worker_base=None):
    records = {}
    content = {}
    for name in sorted(names):
        if worker_base is not None:
            mode, data = worker_entry(root, name, modes, worker_base)
        else:
            data = read_file(root, name)
            if data is not None:
                mode = mode_at(root / name, modes.get(name, ["100644"])[0])
                require(mode in ("100644", "100755"), "special Git entry")
        if data is None:
            continue
        if b"\0" not in data:
            text = data.decode("utf-8", "replace")
            require(redact(text) == text, "sensitive file content")
        records[name] = describe(data, mode)
        content[name] = data
    return records, content


def file_names(root):
    return {x.decode() for x in git(root, "ls-files", "--cached", "--others", "-z").split(b"\0") if x}


def tree_from_bytes(root, records, content, scratch=None):
    # Hash the captured bytes, never a path that could have changed since approval.
    with tempfile.TemporaryDirectory(dir=scratch or root.parent) as directory:
        tmp = Path(directory)
        index = tmp / "index"
        names = sorted(n for n in records if records[n][0] != "160000")
        for i, name in enumerate(names):
            (tmp / str(i)).write_bytes(content[name])
        paths = b"".join((str(tmp / str(i)) + "\n").encode() for i in range(len(names)))
        hashes = (
            git(root, "hash-object", "-w", "--no-filters", "--stdin-paths", data=paths).splitlines()
            if paths
            else []
        )
        info = b"".join(
            records[name][0].encode() + b" " + oid + b"\t" + name.encode() + b"\0"
            for name, oid in zip(names, hashes, strict=True)
        )
        info += b"".join(
            b"160000 " + content[n] + b"\t" + n.encode() + b"\0" for n in records if records[n][0] == "160000"
        )
        git(root, "update-index", "-z", "--index-info", index=index, data=info)
        return git(root, "write-tree", index=index).decode().strip()


def capture_baseline(root, selected, fault, check_project):
    common, gd, head, branch = inspect_checkout(root)
    index_hash = index_digest(gd)
    index = entries(root)
    original = entries(root, head)
    require(all(v[0] in ("100644", "100755") for v in index.values()), "unsupported index entry")
    require(not set(selected).intersection(index), "selection already tracked")
    if selected:
        untracked = {
            n.decode()
            for n in git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
            if n
        }
        require(set(selected) <= untracked, "ignored or missing selection")
    names = set(index) | set(selected)
    require(len({name.casefold() for name in names}) == len(names), "ambiguous path")
    for name in names:
        check_project(root / name)
    manifest, data = scan(root, names, index)
    require(set(selected) <= manifest.keys(), "missing selected file")
    fault("captured")
    require(
        scan(root, names, index)[0] == manifest
        and inspect_checkout(root) == (common, gd, head, branch)
        and index_digest(gd) == index_hash,
        "checkout changed during capture",
    )
    staged = tuple(sorted(k for k in original.keys() | index.keys() if original.get(k) != index.get(k)))
    return WorkspaceSnapshot(
        str(root), common, head, branch, index_hash, manifest, index, staged, tuple(selected)
    ), data


class TaskWorkspaceManager:
    def __init__(self, collaboration, managed_root, *, fault=lambda point: None):
        self.c = collaboration
        self.base = Path(managed_root)
        require(self.base.is_absolute() and self.base.resolve() == self.base)
        self.fault = fault

    def create_workspace(self, p, key):
        task, policy = self.c.workspace_context(p, key)
        require(task["execution_state"] == "claimed")
        root = Path(policy.registered_root)
        require(not self.base.is_relative_to(root) and not root.is_relative_to(self.base))
        self.base.mkdir(parents=True, exist_ok=True)
        require(self.base.resolve() == self.base)
        require(not self.c.has_workspace(key), "workspace already registered")

        def check_project(path):
            with self.c.store.lock:
                require(self.c.store.projects.resolve(str(path)) == p, "project boundary changed")

        snapshot, data = capture_baseline(root, task["spec"]["selected_untracked"], self.fault, check_project)
        wid = uuid4().hex
        path = self.base / wid
        require(not os.path.lexists(path))
        tree = tree_from_bytes(root, snapshot.entries, data, self.base)
        commit = (
            git(root, "commit-tree", tree, "-p", snapshot.head, "-m", "Memory Hub task baseline")
            .decode()
            .strip()
        )
        require(self.c.workspace_context(p, key)[0]["state_version"] == task["state_version"])
        require(snapshot.common == self.c.policy(p)["common_dir"], "repository changed")
        git(root, "worktree", "add", "--no-checkout", "-b", "mh/" + key, str(path), commit)
        git(path, "read-tree", commit)
        for name, body in data.items():
            dest = checked_path(path, name)
            dest.parent.mkdir(exist_ok=True, parents=True)
            with dest.open("xb") as f:
                f.write(body)
            if snapshot.entries[name][0] == "100755":
                dest.chmod(0o755)
        common, gd, head, branch = inspect_checkout(path)
        require((common, head, branch) == (snapshot.common, commit, "mh/" + key))
        require(scan(path, file_names(path), snapshot.entries)[0] == snapshot.entries, "baseline mismatch")
        require(rules_digest(path, policy.allowed_paths) == policy.rules_digest, "workspace rules changed")
        w = Workspace(p, key, wid, path, snapshot, commit, gd)
        self.c.register_baseline(p, key, w, task["state_version"])
        return w

    def load(self, p, key):
        row = self.c.workspace_record(p, key)
        raw = json.loads(row["snapshot"])
        require(digest(raw) == row["base_digest"])
        for field in ("staged", "selected"):
            raw[field] = tuple(raw[field])
        return Workspace(
            p, key, row["id"], Path(row["path"]), WorkspaceSnapshot(**raw), row["base_commit"], row["git_dir"]
        )

    def verify(self, w):
        require(
            self.load(w.project, w.task) == w
            and self.base.resolve() == self.base
            and w.path == self.base / w.id
            and w.path.parent == self.base,
            "unmanaged workspace",
        )
        common, gd, head, branch = inspect_checkout(w.path)
        require(
            (common, gd, branch) == (w.snapshot.common, w.git_dir, "mh/" + w.task),
            "workspace identity changed",
        )
        require(head == w.base_commit, "task branch changed")
        return head

    def collect_task_diff(self, w, *, retention=False):
        self.verify(w)
        task = (
            self.c.get_task(w.project, w.task)
            if retention
            else self.c.workspace_context(w.project, w.task)[0]
        )
        require(tuple(task["spec"]["selected_untracked"]) == w.snapshot.selected, "selection changed")
        base = w.snapshot.entries
        index = entries(w.path)
        current, _ = scan(w.path, file_names(w.path) | base.keys(), index, worker_base=base)
        changes = {
            n: current.get(n) for n in sorted(base.keys() | current.keys()) if base.get(n) != current.get(n)
        }
        require(set(changes) <= set(task["spec"]["allowed_paths"]), "out of scope changes")
        return DiffManifest(digest([w.base_commit, changes]), changes)

    def prepare_environment(self, w, commands):
        self.verify(w)
        task, policy = self.c.workspace_context(w.project, w.task)
        require(task["execution_state"] == "claimed")
        require(rules_digest(w.path, policy.allowed_paths) == policy.rules_digest, "workspace rules changed")
        return self.run_commands(w, commands, "prepare")

    def run_commands(self, w, commands, stage):
        require(stage in ("prepare", "validate"))
        self.verify(w)
        task, policy = self.c.workspace_context(w.project, w.task)
        bindings = dict(policy.command_argv)
        require(
            isinstance(commands, (list, tuple))
            and set(commands) <= set(task["spec"]["allowed_commands"])
            and set(commands) <= bindings.keys(),
            "command not approved",
        )
        cwd = w.path if stage == "prepare" else Path(w.snapshot.root)
        budget = policy.attempt_seconds
        for name in commands:
            current, _ = self.c.workspace_context(w.project, w.task)
            require(current["revision"] == task["revision"])
            if stage == "prepare":
                require(current["execution_state"] == "claimed")
                self.verify(w)
                require(rules_digest(cwd, policy.allowed_paths) == policy.rules_digest, "rules changed")
            else:
                require(current["integration_state"] == "planned")
                require(self.c.journal(w.project, w.task)["plan"]["mode"] == "auto_apply")
            timeout = min(budget, policy.total_seconds - current["execution_seconds"])
            require(timeout > 0, "time limit")
            start = time.monotonic()
            try:
                code = subprocess.run(
                    syntax_command(bindings[name]),
                    cwd=cwd,
                    env=environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                ).returncode
            except (OSError, subprocess.TimeoutExpired):
                code = -1
            seconds = math.ceil(time.monotonic() - start)
            budget -= seconds
            self.c.record_command(w.project, w.task, name, code, seconds, stage)
            if code or seconds > timeout or (stage == "prepare" and seconds == timeout):
                return False
        return True
