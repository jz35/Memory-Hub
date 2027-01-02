"""Topic records and the links that attach messages to them."""

import hashlib
import json
from uuid import uuid4

from ..retrieval.labels import meaningful_line
from .cursors import pack, unpack

_VISIBLE_TOPIC = """(
    t.state != 'provisional' OR
    (SELECT count(DISTINCT m.session_id) FROM links l JOIN messages m ON m.id=l.message_id
     WHERE l.topic_id=t.id AND m.project_id=t.project_id) >= 2
)"""


class Topics:
    def __init__(self, store):
        self.store = store
        self._matcher_cache: dict[str, tuple[int, tuple]] = {}

    def _invalidate_matcher(self, project_id=None):
        if project_id is None:
            self._matcher_cache.clear()
        else:
            self._matcher_cache.pop(project_id, None)
        tx = self.store.tx_cache
        if tx is not None:
            tx.pop("topics_active", None)
            tx.pop("session_topic", None)
            tx.pop("has_link_exclusions", None)

    def require(self, project_id, topic_id):
        self.store.projects.require(project_id)
        row = self.store.db.execute(
            "SELECT * FROM topics WHERE id=? AND project_id=? AND state!='archived' AND merged_into IS NULL",
            (topic_id, project_id),
        ).fetchone()
        if not row:
            raise ValueError("topic not found in this project or archived/merged")
        return row

    def create(self, project_id, name, aliases, state="confirmed"):
        self.store.projects.require(project_id)
        if not name.strip() or len(name) > 200:
            raise ValueError("topic name must contain 1-200 characters")
        with self.store.transaction():
            row = self.store.db.execute(
                "SELECT id FROM topics WHERE project_id=? AND name=? AND state!='archived' "
                "AND merged_into IS NULL",
                (project_id, name),
            ).fetchone()
            if row:
                return row[0]
            tid = str(uuid4())
            self.store.db.execute(
                "INSERT INTO topics(id,project_id,name,aliases,state) VALUES(?,?,?,?,?)",
                (tid, project_id, name, json.dumps(aliases, ensure_ascii=False), state),
            )
            cached = self._matcher_cache.get(project_id)
            if cached is not None:
                data_ver, flat_terms = cached
                for term in (name, *aliases):
                    if term:
                        flat_terms.append((term.lower(), tid))
                self._matcher_cache[project_id] = (data_ver, flat_terms)
            tx = self.store.tx_cache
            if tx is not None:
                tx.pop("topics_active", None)
            return tid

    def list(self, project_id, query="", *, include_candidates=True):
        self.store.projects.require(project_id)
        rows = self.store.db.execute(
            "SELECT t.* FROM topics t WHERE project_id=? AND state!='archived' "
            f"AND merged_into IS NULL AND (? OR {_VISIBLE_TOPIC}) ORDER BY name,id",
            (project_id, include_candidates),
        ).fetchall()
        return [
            {**dict(r), "aliases": json.loads(r["aliases"])}
            for r in rows
            if not query or query.lower() in (r["name"] + r["aliases"]).lower()
        ]

    def page(self, project_id, query="", cursor=None, limit=100, *, topic_state=""):
        self.store.projects.require(project_id)
        if not 1 <= limit <= 100:
            raise ValueError("limit must be 1-100")
        if topic_state not in ("", "confirmed", "provisional"):
            raise ValueError("unsupported topic state")
        scope_parts = [project_id, query, topic_state] if topic_state else [project_id, query]
        scope = "topics:" + hashlib.sha256(json.dumps(scope_parts).encode()).hexdigest()
        state = unpack(cursor, scope) if cursor else {}
        snapshot = state.get(
            "snapshot", self.store.db.execute("SELECT coalesce(max(rowid),0) FROM topics").fetchone()[0]
        )
        rows = self.store.db.execute(
            "SELECT t.rowid AS ordinal,t.* FROM topics t WHERE project_id=? AND state!='archived' "
            "AND merged_into IS NULL AND rowid>? AND rowid<=? AND instr(lower(name||aliases),lower(?))>0 "
            f"AND (?='' OR t.state=?) AND {_VISIBLE_TOPIC} "
            "ORDER BY rowid LIMIT ?",
            (project_id, state.get("after", 0), snapshot, query, topic_state, topic_state, limit + 1),
        ).fetchall()
        more = len(rows) > limit
        items = [{**dict(r), "aliases": json.loads(r["aliases"])} for r in rows[:limit]]
        return {
            "items": items,
            "truncated": more,
            "next_cursor": pack({"scope": scope, "snapshot": snapshot, "after": rows[limit - 1]["ordinal"]})
            if more
            else None,
        }

    def describe(self, project_id, items):
        """Attach activity and a meaningful question from this project's linked messages."""
        if not items:
            return []
        slots = ",".join("?" for _ in items)
        scope = f"FROM links l JOIN messages m ON m.id=l.message_id WHERE m.project_id=? AND l.topic_id IN ({slots})"
        args = [project_id, *(item["id"] for item in items)]
        counts = {row["topic_id"]: dict(row) for row in self.store.db.execute(
            "SELECT l.topic_id,count(DISTINCT m.session_id) AS session_count,"
            "strftime('%Y-%m-%dT%H:%M:%SZ',min(event_time(m.timestamp,m.collected_at)),'unixepoch') AS first_at,"
            "strftime('%Y-%m-%dT%H:%M:%SZ',max(event_time(m.timestamp,m.collected_at)),'unixepoch') AS last_at "
            + scope + " GROUP BY l.topic_id", args,
        )}
        questions = {}
        for row in self.store.db.execute(
            "SELECT l.topic_id,m.text " + scope + " AND m.role='user' "
            "ORDER BY event_time(m.timestamp,m.collected_at) DESC,m.seq DESC", args,
        ):
            tid = row["topic_id"]
            if tid not in questions and (question := meaningful_line(row["text"])):
                questions[tid] = question
        return [{
            **item,
            "session_count": counts.get(item["id"], {}).get("session_count", 0),
            "first_at": counts.get(item["id"], {}).get("first_at"),
            "last_at": counts.get(item["id"], {}).get("last_at"),
            "representative_question": questions.get(item["id"]),
        } for item in items]

    def detail(self, project_id, topic_id):
        row = self.require(project_id, topic_id)
        item, = self.describe(project_id, [{**dict(row), "aliases": json.loads(row["aliases"])}])
        return item

    def link(self, project_id, topic_id, message_ids, method="user"):
        self.require(project_id, topic_id)
        with self.store.transaction():
            for mid in message_ids:
                if not self.store.db.execute(
                    "SELECT 1 FROM messages WHERE id=? AND project_id=?", (mid, project_id)
                ).fetchone():
                    raise ValueError("message not found in this project")
                if method == "user":
                    self.store.db.execute(
                        "DELETE FROM link_exclusions WHERE topic_id=? AND message_id=?", (topic_id, mid)
                    )
                elif self.store.db.execute(
                    "SELECT 1 FROM link_exclusions WHERE topic_id=? AND message_id=?", (topic_id, mid)
                ).fetchone():
                    continue
                self.store.db.execute(
                    "INSERT INTO links VALUES(?,?,?) ON CONFLICT(topic_id,message_id) "
                    "DO UPDATE SET method=excluded.method WHERE links.method!='user'",
                    (topic_id, mid, method),
                )

    def unlink(self, project_id, topic_id, message_ids):
        self.require(project_id, topic_id)
        with self.store.transaction():
            for mid in message_ids:
                if not self.store.db.execute(
                    "SELECT 1 FROM messages WHERE id=? AND project_id=?", (mid, project_id)
                ).fetchone():
                    raise ValueError("message not found in this project")
                self.store.db.execute("DELETE FROM links WHERE topic_id=? AND message_id=?", (topic_id, mid))
                self.store.db.execute("INSERT OR IGNORE INTO link_exclusions VALUES(?,?)", (topic_id, mid))
            self._invalidate_matcher(project_id)
            self.store.clear_tx_cache()

    def archive(self, project_id, topic_id):
        self.require(project_id, topic_id)
        with self.store.transaction():
            self.store.db.execute("DELETE FROM links WHERE topic_id=?", (topic_id,))
            self.store.db.execute("UPDATE topics SET state='archived' WHERE id=?", (topic_id,))
            self._invalidate_matcher(project_id)
            self.store.clear_tx_cache()

    def rename(self, project_id, topic_id, name, aliases):
        self.require(project_id, topic_id)
        if not name.strip() or len(name) > 200:
            raise ValueError("invalid topic name")
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE topics SET name=?,aliases=coalesce(?,aliases),state='confirmed' WHERE id=?",
                (name, json.dumps(aliases, ensure_ascii=False) if aliases is not None else None, topic_id),
            )
            self._invalidate_matcher(project_id)
            self.store.clear_tx_cache()

    def confirm(self, project_id, topic_id):
        with self.store.transaction():
            self.require(project_id, topic_id)
            self.store.db.execute("UPDATE topics SET state='confirmed' WHERE id=?", (topic_id,))

    def merge(self, project_id, source, target):
        self.require(project_id, source)
        self.require(project_id, target)
        if source == target:
            raise ValueError("cannot merge topic into itself")
        with self.store.transaction():
            self.store.db.execute(
                "INSERT OR IGNORE INTO links SELECT ?,message_id,method FROM links WHERE topic_id=?",
                (target, source),
            )
            self.store.db.execute("DELETE FROM links WHERE topic_id=?", (source,))
            self.store.db.execute("UPDATE topics SET merged_into=? WHERE id=?", (target, source))
            self.store.db.execute("UPDATE topics SET state='confirmed' WHERE id=?", (target,))
            self._invalidate_matcher(project_id)
            self.store.clear_tx_cache()

    def discard_cursor_wrappers(self, project_id, mid):
        """Repair only automatic metadata-derived candidates during the parser refresh."""
        self.store.projects.require(project_id)
        with self.store.transaction():
            rows = self.store.db.execute(
                "SELECT t.id FROM topics t JOIN links l ON l.topic_id=t.id "
                "WHERE t.project_id=? AND l.message_id=? AND l.method='rule_candidate' "
                "AND t.state='provisional' AND t.aliases='[]' AND t.merged_into IS NULL "
                "AND (t.name LIKE '<timestamp>%' OR t.name LIKE '<user_query>%')",
                (project_id, mid),
            ).fetchall()
            for row in rows:
                self.store.db.execute("DELETE FROM links WHERE topic_id=? AND message_id=?", (row[0], mid))
                self.store.db.execute(
                    "UPDATE topics SET state='archived' WHERE id=? "
                    "AND NOT EXISTS(SELECT 1 FROM links WHERE topic_id=?)",
                    (row[0], row[0]),
                )
            if rows:
                self._invalidate_matcher(project_id)

    def assign(self, project_id, mid, *, role=None, text=None, session_id=None):
        with self.store.transaction():
            self._assign(project_id, mid, role=role, text=text, session_id=session_id)

    def _active_topic_terms(self, project_id):
        tx = self.store.tx_cache
        if tx is not None:
            tx_active = tx.get("topics_active")
            if tx_active is not None and project_id in tx_active:
                return tx_active[project_id]
        data_ver = self.store.db.execute("PRAGMA data_version").fetchone()[0]
        cached = self._matcher_cache.get(project_id)
        if cached is not None and cached[0] == data_ver:
            if tx is not None:
                tx.setdefault("topics_active", {})[project_id] = cached[1]
            return cached[1]
        rows = self.store.db.execute(
            "SELECT id,name,aliases FROM topics WHERE project_id=? AND state!='archived' "
            "AND merged_into IS NULL ORDER BY name,id",
            (project_id,),
        ).fetchall()
        flat_terms: list[tuple[str, str]] = []
        for r in rows:
            tid = r["id"]
            for term in (r["name"], *json.loads(r["aliases"])):
                if term:
                    flat_terms.append((term.lower(), tid))
        self._matcher_cache[project_id] = (data_ver, flat_terms)
        if tx is not None:
            tx.setdefault("topics_active", {})[project_id] = flat_terms
        return flat_terms

    def _assign(self, project_id, mid, *, role=None, text=None, session_id=None):
        seq = None
        if role is None or text is None or session_id is None:
            row = self.store.db.execute(
                "SELECT role,text,session_id,seq FROM messages WHERE id=? AND project_id=?", (mid, project_id)
            ).fetchone()
            if not row:
                return
            role, text, session_id, seq = row["role"], row["text"], row["session_id"], row["seq"]
        title = meaningful_line(text) if role == "user" else None
        if role == "user" and not title:
            return
        lowered = text.lower()
        matched_ids: set[str] = set()
        for term, tid in self._active_topic_terms(project_id):
            if term in lowered:
                matched_ids.add(tid)
                if len(matched_ids) > 1:
                    break
        matches = list(matched_ids)
        tx = self.store.tx_cache
        if len(matches) == 1:
            tid = matches[0]
        elif matches:
            return  # ambiguous: remains searchable at project scope
        else:
            sess_key = (project_id, session_id)
            prior_tid = tx.get("session_topic", {}).get(sess_key) if tx is not None else None
            if prior_tid:
                tid = prior_tid
            else:
                if seq is None:
                    srow = self.store.db.execute(
                        "SELECT seq FROM messages WHERE id=? AND project_id=?", (mid, project_id)
                    ).fetchone()
                    if not srow:
                        return
                    seq = srow["seq"]
                prior = self.store.db.execute(
                    "SELECT l.topic_id FROM topics t CROSS JOIN links l ON l.topic_id=t.id "
                    "JOIN messages m ON m.id=l.message_id "
                    "WHERE t.project_id=? AND m.project_id=? AND m.session_id=? AND m.seq<? "
                    "AND t.state!='archived' AND t.merged_into IS NULL "
                    "ORDER BY m.seq DESC, l.method='user' DESC, t.rowid LIMIT 1",
                    (project_id, project_id, session_id, seq),
                ).fetchone()
                if prior:
                    tid = prior[0]
                else:
                    if not title:
                        return
                    earlier_users = self.store.db.execute(
                        "SELECT text FROM messages WHERE project_id=? AND session_id=? AND seq<? AND role='user'",
                        (project_id, session_id, seq),
                    )
                    if any(meaningful_line(earlier["text"]) for earlier in earlier_users):
                        return
                    title = title[:60].rstrip()
                    if self.store.db.execute(
                        "SELECT 1 FROM topics WHERE project_id=? AND name=? AND state='archived'",
                        (project_id, title),
                    ).fetchone():
                        return
                    tid = self.create(project_id, title, [], "provisional")
        if tx is not None:
            has_excl = tx.get("has_link_exclusions")
            if has_excl is None:
                has_excl = bool(self.store.db.execute("SELECT 1 FROM link_exclusions LIMIT 1").fetchone())
                tx["has_link_exclusions"] = has_excl
            if not has_excl:
                self.store.db.execute(
                    "INSERT OR IGNORE INTO links VALUES(?,?,?) ON CONFLICT(topic_id,message_id) "
                    "DO UPDATE SET method=excluded.method WHERE links.method!='user'",
                    (tid, mid, "rule_candidate"),
                )
                tx.setdefault("session_topic", {})[(project_id, session_id)] = tid
                return
        self.link(project_id, tid, [mid], "rule_candidate")
        if tx is not None:
            tx.setdefault("session_topic", {})[(project_id, session_id)] = tid

    def cleanup(self, project_id):
        """Archive unusable candidates and fill gaps left in the project's topic links."""
        with self.store.transaction():
            topics = {topic["id"]: topic for topic in self.list(project_id)}
            invalid = {tid for tid, topic in topics.items() if not meaningful_line(topic["name"])}
            linked = set()
            manual = set()
            first_by_session = {}
            rows = self.store.db.execute(
                "SELECT m.session_id,t.id,l.method,m.id FROM links l JOIN messages m ON m.id=l.message_id "
                "JOIN topics t ON t.id=l.topic_id WHERE t.project_id=? AND m.project_id=? "
                "AND t.state!='archived' AND t.merged_into IS NULL ORDER BY m.seq,t.rowid",
                (project_id, project_id),
            ).fetchall()
            for session_id, tid, method, _ in rows:
                linked.add(tid)
                if method == "user":
                    manual.add(tid)
                if tid not in invalid:
                    first_by_session.setdefault(session_id, tid)
            later = linked.difference(first_by_session.values())
            archived = [
                topic for tid, topic in topics.items()
                if topic["state"] == "provisional" and not topic["aliases"] and tid not in manual
                and (tid in invalid or tid in later)
            ]
            for topic in archived:
                self.archive(project_id, topic["id"])
            archived_ids = {topic["id"] for topic in archived}
            retained_messages = {mid for _, tid, _, mid in rows if tid not in archived_ids}
            messages = self.store.db.execute(
                "SELECT id FROM messages WHERE project_id=? ORDER BY seq", (project_id,)
            ).fetchall()
            for (mid,) in messages:
                if mid not in retained_messages:
                    self._assign(project_id, mid)
            return archived
