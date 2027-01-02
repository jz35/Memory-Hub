"""Path identity and timestamps shared by storage and sync."""

from datetime import datetime, timedelta, timezone
import ntpath
import os
from pathlib import Path
import threading

_clock_lock = threading.Lock()
_last_now = None


def utcnow():
    """UTC timestamp with microseconds. Consecutive calls in one process keep moving forward."""
    global _last_now
    now = datetime.now(timezone.utc)
    with _clock_lock:
        if _last_now is not None and now <= _last_now:
            now = _last_now + timedelta(microseconds=1)
        _last_now = now
    # Fixed width sorts correctly. A bare seconds value would sort after a same-second fraction.
    return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


def canonical(path: str) -> str:
    path = str(path).removeprefix("\\\\?\\").removeprefix("file:///")
    if len(path) > 1 and path[1] == ":" or "\\" in path:
        return ntpath.normpath(path).replace("\\", "/").lower().rstrip("/")
    return str(Path(path).resolve()).replace("\\", "/").rstrip("/")


class InstanceLock:
    def __init__(self, directory, filename="service.lock"):
        self.path, self.file = Path(directory) / filename, None

    def __enter__(self):
        self.file = self.path.open("a+b")
        # Windows can lock past EOF. A placeholder write can race another owner.
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise RuntimeError("Memory Hub already running for this data directory") from exc
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()
