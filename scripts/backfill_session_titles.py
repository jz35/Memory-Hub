"""Fill empty session titles for a project in an existing Memory Hub database."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path

from memory_hub.retrieval.labels import session_title
from memory_hub.storage.store import HubStore


def backfill(store, project_id):
    store.projects.require(project_id)
    last_id = ""
    updated = 0
    while True:
        with store.transaction():
            sessions = store.db.execute(
                "SELECT s.id FROM sessions s WHERE s.id>? AND s.title='' "
                "AND EXISTS(SELECT 1 FROM messages m WHERE m.project_id=? AND m.session_id=s.id) "
                "ORDER BY s.id LIMIT 100",
                (last_id, project_id),
            ).fetchall()
            if not sessions:
                break
            for (sid,) in sessions:
                if store.messages.refresh_title(sid, project_id=project_id):
                    updated += 1
            last_id = sessions[-1][0]

    with store.lock:
        titles = store.db.execute(
            "SELECT s.id,s.title_source FROM sessions s WHERE EXISTS("
            "SELECT 1 FROM messages m WHERE m.project_id=? AND m.session_id=s.id)",
            (project_id,),
        ).fetchall()
        sources = Counter(row["title_source"] for row in titles if row["title_source"])
        for row in titles:
            if not row["title_source"]:
                events = store.db.execute(
                    "SELECT role,CASE WHEN role='tool' THEN '' ELSE text END,"
                    "json_extract(evidence,'$.call_id') FROM messages "
                    "WHERE project_id=? AND session_id=? ORDER BY seq",
                    (project_id, row["id"]),
                )
                _, source = session_title(events)
                sources[source] += 1
    total = sum(sources.values())
    return {
        "updated": updated,
        "sessions": total,
        "sources": dict(sources),
        "fallback_percent": round(100 * sources["fallback"] / total, 2) if total else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--project-path", type=Path, required=True)
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("database must be an existing file")
    with closing(HubStore(args.database)) as store:
        project = store.projects.for_path(str(args.project_path.resolve()))
        if project["project_id"] is None:
            parser.error(project["note"])
        print(json.dumps(backfill(store, project["project_id"]), indent=2))


if __name__ == "__main__":
    main()
