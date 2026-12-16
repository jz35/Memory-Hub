"""Preview topic cleanup on a temporary SQLite snapshot of a project."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from memory_hub.retrieval.labels import meaningful_line
from memory_hub.storage.store import HubStore


def preview(database: Path, project_path: Path) -> dict:
    with TemporaryDirectory(prefix="memory-hub-topic-preview-") as directory:
        snapshot = Path(directory) / "memory.sqlite3"
        source_uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True)) as source:
            with closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)

        with closing(HubStore(snapshot)) as store:
            project = store.projects.for_path(str(project_path.resolve()))
            project_id = project["project_id"]
            if project_id is None:
                raise ValueError(project["note"])
            before = store.list_topics(project_id)
            visible_before = store.topics.list(project_id, include_candidates=False)
            archived = store.topics.cleanup(project_id)
            after = store.list_topics(project_id)
            visible_after = store.topics.list(project_id, include_candidates=False)
            return {
                "project": project["name"],
                "active_before": len(before),
                "active_after": len(after),
                "visible_before_cleanup_with_new_rules": len(visible_before),
                "visible_after_cleanup": len(visible_after),
                "visible_names_rejected_by_filter": sum(
                    meaningful_line(topic["name"]) is None for topic in visible_after
                ),
                "archived": len(archived),
                "archive_examples": [topic["name"] for topic in archived[:8]],
                "visible_examples": [topic["name"] for topic in visible_after[:8]],
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--project-path", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = preview(args.database, args.project_path)
    except (sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
