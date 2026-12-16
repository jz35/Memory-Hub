"""Optional lock wait and hold timing. Off unless MEMORY_HUB_LOCK_TIMING=1."""

import os
import threading
import time

_SAMPLE_LIMIT = 20000


def timing_enabled() -> bool:
    return os.environ.get("MEMORY_HUB_LOCK_TIMING") == "1"


def make_lock():
    if timing_enabled():
        return TimedRLock()
    return threading.RLock()


class TimedRLock:
    """Reentrant lock that records the outermost wait and hold on each thread."""

    def __init__(self):
        self._lock = threading.RLock()
        self.samples: list[tuple[str, float, float]] = []
        self._local = threading.local()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        started = time.perf_counter()
        acquired = self._lock.acquire(blocking, timeout)
        if not acquired:
            return False
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            self._local.wait = time.perf_counter() - started
            self._local.hold_started = time.perf_counter()
        self._local.depth = depth + 1
        return True

    def release(self) -> None:
        depth = self._local.depth - 1
        self._local.depth = depth
        if depth == 0:
            self.samples.append((
                threading.current_thread().name,
                self._local.wait,
                time.perf_counter() - self._local.hold_started,
            ))
            if len(self.samples) > _SAMPLE_LIMIT:
                del self.samples[: len(self.samples) - _SAMPLE_LIMIT]
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()

    def _is_owned(self) -> bool:
        return self._lock._is_owned()
