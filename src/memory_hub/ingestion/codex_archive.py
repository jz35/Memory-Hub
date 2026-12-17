"""Codex replaces a finished session log with a zstd file of the same name."""

import hashlib
from pathlib import Path

import zstandard

ARCHIVE_SUFFIX = ".jsonl.zst"
# One oversized compressed record may expand this far past the bytes already read.
UNCOMPRESSED_LINE_CEILING = 256 * 1024 * 1024


def logical_jsonl(path: Path) -> Path:
    name = path.name
    if name.endswith(ARCHIVE_SUFFIX):
        return path.with_name(name[:-len(".zst")])
    return path


def archived_codex(path: Path) -> Path | None:
    """Sibling `name.jsonl.zst` when the plain log is the identity we keep."""
    if path.suffix != ".jsonl":
        return None
    archived = Path(str(path) + ".zst")
    try:
        if archived.is_file() and not archived.is_symlink():
            return archived
    except OSError:
        return None
    return None


def readable_log(path: Path, tool: str | None) -> Path | None:
    """Readable bytes for a discovery path. Codex may keep only the compressed sibling."""
    try:
        if path.is_symlink():
            return None
        if path.is_file():
            return path
        if tool == "codex":
            return archived_codex(path)
    except OSError:
        return None
    return None


def discovery_candidate(path: Path, tool: str | None) -> Path | None:
    """Logical transcript path for one directory entry."""
    try:
        if path.is_symlink():
            return None
    except OSError:
        return None
    if path.name.endswith(ARCHIVE_SUFFIX) and tool in (None, "codex"):
        logical = logical_jsonl(path)
        try:
            if logical.exists() or logical.is_symlink():
                return None
        except OSError:
            return None
        return logical
    if path.suffix == ".jsonl" or (tool != "claude" and path.suffix == ".txt"):
        return path
    return None


class ZstdBinaryReader:
    """Binary file interface over uncompressed zstd bytes. tell() counts those bytes."""

    def __init__(self, path):
        self._raw = Path(path).open("rb")
        self._pending = b""
        try:
            self._reader = zstandard.ZstdDecompressor().stream_reader(self._raw, read_across_frames=True)
        except zstandard.ZstdError as exc:
            self._raw.close()
            raise OSError("could not decompress Codex log") from exc
        except Exception:
            self._raw.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return False

    def _pull(self, size):
        try:
            return self._reader.read(size)
        except zstandard.ZstdError as exc:
            raise OSError("could not decompress Codex log") from exc

    def read(self, size=-1):
        if size is None or size < 0:
            data = self._pending + self._pull(-1)
            self._pending = b""
            return data
        while len(self._pending) < size:
            chunk = self._pull(max(size - len(self._pending), 65536))
            if not chunk:
                break
            self._pending += chunk
        result, self._pending = self._pending[:size], self._pending[size:]
        return result

    def readline(self, size=-1):
        # ZstdDecompressionReader.readline is unsupported, including the no-argument form.
        limit = None if size is None or size < 0 else size
        while b"\n" not in self._pending and (limit is None or len(self._pending) < limit):
            want = 65536 if limit is None else limit - len(self._pending)
            chunk = self._pull(want)
            if not chunk:
                break
            self._pending += chunk
        if not self._pending:
            return b""
        newline = self._pending.find(b"\n")
        cut = len(self._pending) if newline < 0 else newline + 1
        if limit is not None:
            cut = min(cut, limit)
        result, self._pending = self._pending[:cut], self._pending[cut:]
        return result

    def tell(self):
        return self._reader.tell() - len(self._pending)

    def close(self):
        self._reader.close()
        self._raw.close()


def open_transcript(path: Path):
    """Open a plain log, or the Codex archive when that plain file is gone."""
    try:
        plain = path.is_file() and not path.is_symlink()
    except OSError:
        plain = False
    if plain:
        return path.open("rb")
    archived = archived_codex(path)
    if archived is not None:
        return ZstdBinaryReader(archived)
    return path.open("rb")


def prefix_digest(opener, count, stop):
    """Hash `count` uncompressed bytes. The second value is false when the stream ends early."""
    digest = hashlib.sha256()
    with opener() as stream:
        remaining = count
        while remaining:
            if stop.is_set():
                raise InterruptedError("collection stopped")
            piece = stream.read(min(65536, remaining))
            if not piece:
                return digest.hexdigest(), False
            digest.update(piece)
            remaining -= len(piece)
    return digest.hexdigest(), True
