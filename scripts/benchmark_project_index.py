"""Compare full state project queries and navigation in isolated synthetic databases."""
import argparse
from contextlib import closing
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from memory_hub.retrieval.web_queries import project_index, project_state
from memory_hub.storage.store import HubStore


def seed(path, size):
    with closing(HubStore(path)) as store, store.db:
        store.db.execute("INSERT INTO projects(id,name) VALUES('p','test')")
        store.db.execute("INSERT INTO sessions(id,tool,source_session_id) VALUES('s','codex','s')")
        store.db.execute("""
            WITH RECURSIVE x(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM x WHERE i<?)
            INSERT INTO messages(id,project_id,session_id,native_key,role,text,timestamp,
                                 collected_at,source,position,evidence)
            SELECT i,'p','s',i,CASE i%2 WHEN 0 THEN 'user' ELSE 'assistant' END,
                   'hello','','','test',i,'{}' FROM x
        """, (size,))


def measure(store, full):
    start = perf_counter()
    with store.lock:
        acquired = perf_counter()
        rows = project_state(store, store.path.parent) if full else project_index(store)
    elapsed = perf_counter() - start
    assert len(rows) == 1
    return elapsed * 1000, (acquired - start) * 1000


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--query', choices=['full', 'index', 'both'], default='both')
    args = parser.parse_args()
    for size in (100_000, 1_000_000):
        with TemporaryDirectory(dir=Path.cwd()) as root:
            path = Path(root) / 'synthetic.db'
            seed(path, size)
            for query in ('full', 'index'):
                if args.query not in ('both', query):
                    continue
                for cold in (True, False):
                    samples = []
                    if cold:
                        for _ in range(30):
                            with closing(HubStore(path)) as store:
                                samples.append(measure(store, query == 'full'))
                    else:
                        with closing(HubStore(path)) as store:
                            samples = [measure(store, query == 'full') for _ in range(30)]
                    print(size, query, 'reopen' if cold else 'reuse', end=' ')
                    for name, values in zip(('total', 'lock'), zip(*samples, strict=True), strict=True):
                        times = sorted(values)
                        for p in (50, 95):
                            print(f'{name}_p{p}={times[ceil(len(times)*p/100)-1]:.4f}ms', end=' ')
                    print(flush=True)


if __name__ == '__main__':
    main()
