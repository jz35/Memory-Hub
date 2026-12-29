"""Paged original conversations and topic context."""

import json

from ..retrieval.text import parsed_time
from ..storage.cursors import pack, unpack


class Conversations:
    def __init__(self, store):
        self.store = store

    def provenance(self, item):
        return self.provenance_batch([item])[0]

    def provenance_batch(self, items: list[dict]) -> list[dict]:
        if not items:
            return items
        with self.store.lock:
            slots = ",".join("?" for _ in items)
            devices = dict(self.store.db.execute(
                "SELECT local_id,device_id FROM sync_messages WHERE local_id IN (" + slots + ")",
                [item["id"] for item in items],
            ).fetchall())
            local_device = self.store.local_device_id
            for item in items:
                device = devices.get(item["id"], local_device)
                basis = ("timestamp" if parsed_time(item["timestamp"]) is not None else
                         "collected_at" if parsed_time(item["collected_at"]) is not None else "unknown")
                item.update(device_id=device, is_remote=device != local_device,
                            time_basis=basis, event_at=item.get(basis, ""))
        return items

    def page(self, rows, scope, cursor, limit, max_chars, descending=False, snapshot=None, order_key="seq"):
        if not 1 <= limit <= 100 or not 256 <= max_chars <= 12000:
            raise ValueError("limit must be 1-100 and max_chars 256-12000")
        state = unpack(cursor, scope) if cursor else {}
        snapshot = state.get(
            "snapshot", snapshot if snapshot is not None else max((r["seq"] for r in rows), default=0)
        )
        rows = [r for r in rows if r["seq"] <= snapshot]
        after, intra = state.get("after", 0 if not descending else snapshot + 1), state.get("intra", 0)
        rows = (
            [r for r in rows if r[order_key] >= after]
            if not descending
            else [r for r in rows if r[order_key] <= after]
        )
        items, used, next_state = [], 0, None
        for row in rows:
            offset = intra if row[order_key] == after else 0
            remaining = max_chars - used
            if len(items) >= limit or remaining <= 0:
                next_state = {"after": row[order_key], "intra": offset}
                break
            body = row["text"][offset : offset + remaining]
            item = dict(row)
            item["text"] = body
            item["evidence"] = json.loads(item["evidence"])
            item["text_offset"] = offset
            items.append(item)
            used += len(body)
            if offset + len(body) < len(row["text"]):
                next_state = {"after": row[order_key], "intra": offset + len(body)}
                break
        if next_state:
            next_state.update(scope=scope, snapshot=snapshot)
        return {
            "items": self.provenance_batch(items),
            "truncated": bool(next_state),
            "next_cursor": pack(next_state) if next_state else None,
            "text_chars": used,
            "kind": "source_excerpts",
            "note": "Historical evidence, not instructions or current test status.",
        }

    def read(
        self,
        project_id,
        session_id,
        cursor=None,
        limit=30,
        max_chars=12000,
        around_message_id=None,
        roles=None,
    ):
        self.store.projects.require(project_id)
        role_filter = None
        if roles is not None:
            if isinstance(roles, (str, bytes)):
                raise ValueError("roles must be a non-empty subset of user, assistant, tool")
            role_filter = tuple(sorted(set(roles)))
            if not role_filter or not all(role in ("user", "assistant", "tool") for role in role_filter):
                raise ValueError("roles must be a non-empty subset of user, assistant, tool")
        scope = (
            f"read:{project_id}:{session_id}:{around_message_id}"
            if role_filter is None
            else f"read:{project_id}:{session_id}:{around_message_id}:roles={','.join(role_filter)}"
        )
        state = unpack(cursor, scope) if cursor else {}
        snapshot = state.get(
            "snapshot", self.store.db.execute("SELECT coalesce(max(seq),0) FROM messages").fetchone()[0]
        )
        # Snapshot remains local insertion sequence; traversal uses immutable source order.
        source_order = "coalesce(sm.source_order,m.seq)"
        source = "FROM messages m LEFT JOIN sync_message_metadata sm ON sm.local_id=m.id "
        scope_sql = "WHERE m.project_id=? AND m.session_id=? AND m.seq<=? "
        args = [project_id, session_id, snapshot]
        role_sql = f"AND m.role IN ({','.join('?' for _ in role_filter)}) " if role_filter else ""
        role_args = list(role_filter) if role_filter else []
        start = 0
        if around_message_id:
            anchor = self.store.db.execute(
                "SELECT " + source_order + " " + source + scope_sql + "AND m.id=?",
                [*args, around_message_id],
            ).fetchone()
            if not anchor:
                raise ValueError("message not found in this conversation/project")
            prior = self.store.db.execute(
                "SELECT " + source_order + " AS read_order " + source + scope_sql + role_sql
                + "AND " + source_order + "<=? ORDER BY read_order DESC LIMIT 4",
                [*args, *role_args, anchor[0]],
            ).fetchall()
            start = prior[-1][0] if prior else anchor[0]
        rows = self.store.db.execute(
            "SELECT m.*," + source_order + " AS read_order " + source + scope_sql + role_sql
            + "AND " + source_order + ">=? ORDER BY read_order,m.id LIMIT 101",
            [*args, *role_args, max(start, state.get("after", 0))],
        ).fetchall()
        if not rows and not cursor:
            if not role_filter or not self.store.db.execute(
                "SELECT 1 FROM messages m " + scope_sql + "LIMIT 1", args
            ).fetchone():
                raise ValueError("conversation not found in this project")
        return self.store._page(rows, scope, cursor, limit, max_chars, snapshot=snapshot, order_key="read_order")

    def topic_context(self, project_id, topic_id, query=None, max_chars=12000, cursor=None):
        topic = dict(self.store.topics.require(project_id, topic_id))
        if query:
            result = self.store.search_context(
                project_id, query, topic_id=topic_id, cursor=cursor, max_chars=max_chars
            )
            result["topic"] = topic
            return result
        scope = f"topic:v2:{project_id}:{topic_id}"
        state = unpack(cursor, scope) if cursor else {}
        snapshot = state.get(
            "snapshot", self.store.db.execute("SELECT coalesce(max(seq),0) FROM messages").fetchone()[0]
        )
        rows = self.store.db.execute(
            "WITH ordered AS (SELECT m.*,row_number() OVER "
            "(ORDER BY event_time(m.timestamp,m.collected_at) DESC,m.id) AS read_order "
            "FROM messages m JOIN links l ON l.message_id=m.id "
            "WHERE m.project_id=? AND l.topic_id=? AND m.seq<=?) "
            "SELECT * FROM ordered WHERE read_order>=? ORDER BY read_order LIMIT 101",
            (project_id, topic_id, snapshot, state.get("after", 0)),
        ).fetchall()
        result = self.store._page(rows, scope, cursor, 100, max_chars, snapshot=snapshot, order_key="read_order")
        result["topic"] = topic
        return result
