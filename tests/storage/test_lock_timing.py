"""Lock timing stays off unless the process explicitly asks for it."""

from contextlib import closing
import threading

from memory_hub.storage.lock_timing import TimedRLock
from memory_hub.storage.store import HubStore


def test_lock_timing_is_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMORY_HUB_LOCK_TIMING", raising=False)
    with closing(HubStore(tmp_path / "hub.db")) as hub:
        assert type(hub.lock) is type(threading.RLock())


def test_lock_timing_records_only_the_outermost_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_HUB_LOCK_TIMING", "1")
    with closing(HubStore(tmp_path / "hub.db")) as hub:
        assert isinstance(hub.lock, TimedRLock)
        with hub.lock:
            with hub.lock:
                hub.list_projects()
        assert len(hub.lock.samples) == 1
        thread, wait, hold = hub.lock.samples[0]
        assert thread == threading.current_thread().name
        assert wait >= 0
        assert hold >= 0
