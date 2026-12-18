"""Create projects for working directories under user-approved roots. Only session headers are read."""

import json
import os
from pathlib import Path
import re
import time
import unicodedata

from ..common import canonical
from .codex_archive import open_transcript
from .discovery import DiscoveryManager

_HEADER_LIMIT = 65536
_BATCH = 500
_SEPARATORS = re.compile(r"[^0-9a-z]+")


def _slug(text):
    return _SEPARATORS.sub("-", text.casefold()).strip("-")


def cursor_folder_key(text):
    return re.sub(r"[\W_]+", "-", unicodedata.normalize("NFC", text).casefold()).strip("-")


def _plain_directory(path):
    try:
        return (path.is_dir() and not path.is_symlink()
                and os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.abspath(path)))
    except OSError:
        return False


def resolve_cursor_folder(name, *, folder_key=_slug):
    """Existing directory behind a Cursor project folder name; None when missing or ambiguous."""
    if os.name == "nt":
        match = re.fullmatch(r"([A-Za-z])-(.+)", name)
        if not match:
            return None
        start, rest = Path(match.group(1).upper() + ":\\"), match.group(2)
    else:
        start, rest = Path("/"), name
    found = []
    _walk(start, folder_key(rest), found, folder_key)
    return found[0] if len(found) == 1 else None


def _walk(directory, rest, found, folder_key):
    try:
        names = [entry.name for entry in os.scandir(directory)]
    except OSError:
        return
    for name in names:
        slug = folder_key(name)
        if not slug or not (rest == slug or rest.startswith(slug + "-")):
            continue
        path = directory / name
        if not _plain_directory(path):
            continue
        if rest == slug:
            found.append(path)
        else:
            _walk(path, rest[len(slug) + 1:], found, folder_key)
        if len(found) > 1:
            return


def project_root(path, roots):
    """Shallowest Git repository below a root, else the root's first-level folder."""
    key = canonical(str(path))
    for root in sorted((Path(r) for r in roots), key=lambda r: -len(canonical(str(r)))):
        base = canonical(str(root))
        if not key.startswith(base + "/"):
            continue
        parts = key[len(base) + 1:].split("/")
        chosen = root / parts[0]
        for depth in range(1, len(parts) + 1):
            candidate = root.joinpath(*parts[:depth])
            if (candidate / ".git").exists():
                chosen = candidate
                break
        if not _plain_directory(chosen):
            return None
        return Path(os.path.realpath(chosen))
    return None


def _session_cwd(path):
    """Codex session_meta cwd; None means the header is not complete yet."""
    try:
        with open_transcript(path) as stream:
            header = stream.readline(_HEADER_LIMIT + 1)
    except OSError:
        return None
    if len(header) > _HEADER_LIMIT:
        return ""
    if not header.endswith(b"\n"):
        return None
    try:
        meta = json.loads(header)
    except ValueError:
        return ""
    payload = meta.get("payload") if isinstance(meta, dict) else None
    if meta.get("type") != "session_meta" or not isinstance(payload, dict):
        return ""
    return str(payload.get("cwd") or "")


class ProjectScout:
    def __init__(self, store, discovery, config):
        self.store, self.discovery, self.config = store, discovery, config

    def active(self):
        return bool(self.config.auto_roots)

    def watch_roots(self):
        return [str(self.config.codex_root)] if self.active() and self.config.codex_root.is_dir() else []

    def auto_projects(self):
        return [dict(r) for r in self.store.db.execute(
            "SELECT a.project_id,a.path,a.created,p.name,p.enabled FROM auto_projects a "
            "JOIN projects p ON p.id=a.project_id ORDER BY a.created")]

    def scan(self):
        if not self.active():
            return
        root = self.config.codex_root
        snapshot = {}
        if root.is_dir():
            root = root.resolve()
            info = root.stat()
            identity = f'{info.st_dev}:{info.st_ino}'
            files = tuple(DiscoveryManager.files(root, "codex"))
            snapshot[str(root), "codex", identity] = files
        with self.store.lock:
            if not self.active() or root != self.config.codex_root.resolve():
                return
            if snapshot:
                current = root.stat()
                if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                    return
                self._remember_codex(files)
            self._remember_cursor()
            roots = [Path(r) for r in self.config.auto_roots if Path(r).is_dir()]
            for (path,) in self.store.db.execute(
                    "SELECT DISTINCT path FROM scout_seen WHERE key LIKE 'codex:%' AND path!=''").fetchall():
                if self.discovery.stopping:
                    return
                pid = self._owner(path, roots)
                if pid and snapshot:
                    self._codex_source(pid, root, identity, files)
            for key, path in self.store.db.execute(
                    "SELECT key,path FROM scout_seen WHERE key LIKE 'cursor:%' AND path!=''").fetchall():
                if self.discovery.stopping:
                    return
                pid = self._owner(path, roots)
                if pid:
                    self._cursor_source(pid, key.split(":", 1)[1])
            count = self.store.db.execute("SELECT count(*) FROM auto_projects").fetchone()[0]
            self.store.diagnostic("auto-projects", "watching", f"{len(roots)} roots; {count} auto-created projects")

        return snapshot

    def _remember_codex(self, files):
        known = {r[0] for r in self.store.db.execute("SELECT key FROM scout_seen WHERE key LIKE 'codex:%'")}
        added = 0
        with self.store.transaction():
            for path in files:
                if self.discovery.stopping:
                    return
                key = "codex:" + str(path)
                if path.suffix != ".jsonl" or key in known:
                    continue
                cwd = _session_cwd(path)
                if cwd is None:
                    continue
                self.store.db.execute("INSERT OR IGNORE INTO scout_seen VALUES(?,?)", (key, cwd))
                added += 1
                if added >= _BATCH:
                    break

    def _remember_cursor(self):
        root = self.config.cursor_root
        if not root.is_dir():
            return
        known = {r[0] for r in self.store.db.execute("SELECT key FROM scout_seen WHERE key LIKE 'cursor:%'")}
        with self.store.transaction():
            for entry in os.scandir(root):
                if self.discovery.stopping:
                    return
                key = "cursor:" + entry.name
                if key in known or not _plain_directory(Path(entry.path) / "agent-transcripts"):
                    continue
                target = resolve_cursor_folder(entry.name)
                self.store.db.execute("INSERT OR IGNORE INTO scout_seen VALUES(?,?)",
                                      (key, str(target) if target else ""))

    def _owner(self, path, roots):
        pid = self.store.resolve_project(path, include_paused=True)
        if pid:
            enabled = self.store.db.execute("SELECT enabled FROM projects WHERE id=?", (pid,)).fetchone()[0]
            return pid if enabled else None
        directory = project_root(path, roots)
        if directory is None:
            return None
        with self.store.transaction():
            pid = self.store.create_project(directory.name, [str(directory)])
            self.store.db.execute("INSERT INTO auto_projects VALUES(?,?,?)", (pid, str(directory), time.time()))
        return pid

    def _codex_source(self, pid, root, identity, files):
        if not root.is_dir() or self.store.db.execute(
                "SELECT 1 FROM discovery_roots WHERE project_id=? AND tool='codex'", (pid,)).fetchone():
            return
        self.discovery.register(pid, "codex", str(root), include_history=self.config.auto_history,
                                expected_root=root, expected_identity=identity, file_snapshot=files)

    def _cursor_source(self, pid, folder):
        transcripts = self.config.cursor_root / folder / "agent-transcripts"
        if not _plain_directory(transcripts) or self.store.db.execute(
                "SELECT 1 FROM discovery_roots WHERE tool='cursor' AND root=?",
                (str(transcripts.resolve()),)).fetchone():
            return
        try:
            self.discovery.register(pid, "cursor", str(transcripts), include_history=self.config.auto_history)
        except ValueError as exc:
            self.store.diagnostic("auto-projects:" + folder, "error", str(exc))
