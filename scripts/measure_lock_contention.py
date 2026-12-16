"""Measure outermost lock wait while writes and reads run together.

Set MEMORY_HUB_LOCK_TIMING=1 before the store opens. Prints reader and writer
wait and hold percentiles in milliseconds. Does not open a user data directory.
"""

from contextlib import closing
import os
from pathlib import Path
import tempfile
import threading
import time

os.environ["MEMORY_HUB_LOCK_TIMING"] = "1"

from memory_hub.storage.store import HubStore


def percentile(values, rank):
    ordered = sorted(values)
    if not ordered:
        return None
    index = max(0, min(len(ordered) - 1, round((len(ordered) - 1) * rank)))
    return ordered[index] * 1000


def report(title, samples):
    waits = [item[1] for item in samples]
    holds = [item[2] for item in samples]
    print(f"{title}: n={len(samples)} "
          f"wait p50={percentile(waits, .50):.3f}ms p95={percentile(waits, .95):.3f}ms "
          f"p99={percentile(waits, .99):.3f}ms "
          f"hold p50={percentile(holds, .50):.3f}ms p95={percentile(holds, .95):.3f}ms "
          f"p99={percentile(holds, .99):.3f}ms")


def main():
    root = Path(tempfile.mkdtemp(prefix="memory-hub-lock-"))
    stop = threading.Event()
    with closing(HubStore(root / "hub.db")) as hub:
        project = hub.create_project("synthetic", [])
        for index in range(2000):
            hub.add_message(project, "chat", "codex", f"seed-{index}", "user",
                            f"seed marker {index} " + ("token " * 40),
                            source="synthetic", position=index,
                            timestamp="2026-11-01T00:00:00Z")
        hub.lock.samples.clear()

        def write():
            index = 0
            while not stop.is_set():
                with hub.lock:
                    hub.add_message(project, "chat", "codex", f"live-{index}", "assistant",
                                    f"live marker {index}", source="synthetic", position=index,
                                    timestamp="2026-11-14T00:00:00Z")
                index += 1

        def read():
            while not stop.is_set():
                with hub.lock:
                    hub.search_context(project, "marker", limit=5)
                    hub.list_projects()

        workers = [threading.Thread(target=write, name="writer")]
        workers += [threading.Thread(target=read, name=f"reader-{i}") for i in range(3)]
        for worker in workers:
            worker.start()
        time.sleep(4)
        stop.set()
        for worker in workers:
            worker.join()
        samples = list(hub.lock.samples)
    readers = [item for item in samples if item[0].startswith("reader")]
    writers = [item for item in samples if item[0] == "writer"]
    report("reader", readers)
    report("writer", writers)
    reader_p95 = percentile([item[1] for item in readers], .95)
    print(f"reader wait p95 threshold 50ms: {'above' if reader_p95 > 50 else 'within'}")


if __name__ == "__main__":
    main()
