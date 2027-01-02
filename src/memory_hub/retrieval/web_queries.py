"""Browser list queries. Callers hold the store lock and turn the rows into responses."""

from datetime import datetime, timedelta, timezone

from ..models import CAPTURE_TOOLS
from ..storage.archives import CONVERSATION_GROUP, parent_conversation_join
from ..storage.topics import _VISIBLE_TOPIC
from .labels import cursor_transcript_candidates, meaningful_line, session_title
from .text import expression, parsed_time


# Resolve candidate visibility once per topic before joining it to individual messages.
_VISIBLE_PROJECT_TOPICS = (
    "WITH visible_topics AS MATERIALIZED ("
    "SELECT t.id,t.name FROM topics t WHERE t.project_id=? "
    f"AND t.state!='archived' AND t.merged_into IS NULL AND {_VISIBLE_TOPIC}) "
)


def project_index(store):
    """Navigation only. Never scan messages or inspect paths during startup."""
    return [
        {**dict(row), "archived": bool(row["archived"])}
        for row in store.db.execute(
            "SELECT p.id,p.name,coalesce(a.archived,0) AS archived FROM projects p "
            "LEFT JOIN archive_states a ON a.project_id=p.id AND a.session_id='' "
            "ORDER BY p.pinned_at DESC,p.name,p.id"
        )
    ]


def project_state(store, cursor_root):
    projects = []
    has_mappings = store.db.execute("SELECT 1 FROM sync_messages LIMIT 1").fetchone()
    for project in store.db.execute(
        "SELECT id,name,enabled,pinned_at IS NOT NULL AS pinned,pin_version "
        "FROM projects ORDER BY pinned_at DESC,name,id"
    ):
        pid = project["id"]
        registered = store.projects.mapped_paths(pid)
        paths = sorted(registered)
        content = store.db.execute(
            "SELECT coalesce(messages,0) AS messages,coalesce(conversations,0) AS conversations,"
            "coalesce(turns,0) AS turns,coalesce(last_seq,0) AS last_seq,coalesce(revisions,0) AS revisions,"
            "coalesce((SELECT archived FROM archive_states WHERE project_id=? AND session_id=''),0) AS archived,"
            "(SELECT coalesce(max(update_seq),0) FROM archive_states WHERE project_id=?) AS archive_version "
            "FROM (SELECT ? AS project_id) LEFT JOIN project_stats USING(project_id)", (pid, pid, pid)
        ).fetchone()
        devices = [store.local_device_id] if content["messages"] else []
        if devices and has_mappings:
            devices = [r[0] for r in store.db.execute(
                "SELECT DISTINCT coalesce(i.device_id,?) FROM messages m "
                "LEFT JOIN sync_messages i ON i.local_id=m.id WHERE m.project_id=?",
                (store.local_device_id, pid))]
        projects.append({
            "id": pid,
            "name": project["name"],
            "enabled": project["enabled"],
            "pinned": bool(project["pinned"]),
            "pin_version": project["pin_version"],
            "archived": bool(content["archived"]),
            "paths": paths,
            "primary_path": registered[0] if registered else None,
            "devices": devices,
            "cursor_candidates": cursor_transcript_candidates(paths, cursor_root),
            "messages": content["messages"],
            "conversations": content["conversations"],
            "turns": content["turns"],
            "content_version": ":".join(str(content[key])
                                        for key in ("messages", "last_seq", "revisions", "archive_version")),
        })
    return projects


def overview(store, params):
    pid = params["project_id"]
    store.projects.require(pid)
    offset_minutes = int(params.get("utc_offset_minutes", "0"))
    if not -720 <= offset_minutes <= 840:
        raise ValueError("invalid UTC offset")
    zone = timezone(timedelta(minutes=offset_minutes))
    local_now = datetime.now(zone)
    last_day = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    first_day = last_day - timedelta(days=6)
    days = {(first_day + timedelta(days=day)).date().isoformat(): 0 for day in range(7)}
    start, end = first_day.timestamp(), local_now.timestamp()
    for row in store.db.execute(
        "SELECT strftime('%Y-%m-%d',event_time(m.timestamp,m.collected_at)+?,'unixepoch') AS day,"
        "count(DISTINCT m.session_id) AS session_count FROM messages m JOIN sessions s ON s.id=m.session_id "
        "WHERE m.project_id=? AND s.kind='main' AND event_time(m.timestamp,m.collected_at) BETWEEN ? AND ? "
        "GROUP BY day",
        (offset_minutes * 60, pid, start, end),
    ):
        days[row["day"]] = row["session_count"]
    active = store.db.execute(
        _VISIBLE_PROJECT_TOPICS
        + "SELECT t.id,t.name,count(DISTINCT m.session_id) AS session_count,"
        "strftime('%Y-%m-%dT%H:%M:%SZ',max(event_time(m.timestamp,m.collected_at)),'unixepoch') AS last_at "
        "FROM visible_topics t JOIN links l ON l.topic_id=t.id JOIN messages m ON m.id=l.message_id "
        "WHERE m.project_id=? AND event_time(m.timestamp,m.collected_at) BETWEEN ? AND ? "
        "GROUP BY t.id ORDER BY last_at DESC,session_count DESC,t.id LIMIT 5",
        (pid, pid, start, end),
    )
    candidates = store.db.execute(
        "SELECT count(*) FROM topics t WHERE t.project_id=? AND t.state='provisional' "
        f"AND t.merged_into IS NULL AND {_VISIBLE_TOPIC}", (pid,),
    ).fetchone()[0]
    return {
        "daily_conversations": [{"day": day, "session_count": count} for day, count in days.items()],
        "active_topics": [dict(row) for row in active],
        "candidate_count": candidates,
        "recent_conversations": conversations(store, {"project_id": pid}, page_size=10, prioritize_pins=False)["items"],
    }


def conversations(store, params, *, page_size=30, prioritize_pins=True, allowed_tools=None):
    pid = params["project_id"]
    tool, query = params.get("tool", ""), params.get("query", "")
    offset = int(params.get("offset", "0"))
    if offset < 0 or offset > 1000000 or len(query) > 2000:
        raise ValueError("invalid page or query")
    valid_tools = set(allowed_tools) | set(CAPTURE_TOOLS) if allowed_tools is not None else set(CAPTURE_TOOLS)
    if tool and tool not in valid_tools and not store.db.execute(
        'SELECT 1 FROM custom_agents WHERE id=? AND project_id=?', (tool, pid),
    ).fetchone():
        raise ValueError("unsupported tool")
    archive_filter = params.get("archive_filter", "active")
    if archive_filter not in ("active", "archived", "all"):
        raise ValueError("invalid archive filter")
    pin_version = store.projects.require(pid)["pin_version"]
    versions = store.db.execute(
        "SELECT (SELECT coalesce(max(seq),0) FROM messages) AS snapshot,"
        "(SELECT coalesce(max(update_seq),0) FROM archive_states WHERE project_id=?) AS archive_version", (pid,),
    ).fetchone()
    archive_version = versions["archive_version"]
    if params.get("archive_version") is not None and int(params["archive_version"]) != archive_version:
        return {"items": [], "next_offset": None, "snapshot": 0,
                "archive_version": archive_version, "pin_version": pin_version, "archive_changed": True}
    if params.get("pin_version") is not None and int(params["pin_version"]) != pin_version:
        return {"items": [], "next_offset": None, "snapshot": 0,
                "archive_version": archive_version, "pin_version": pin_version, "pin_changed": True}
    local_device = store.local_device_id
    where, args = ["m.project_id=?"], [pid]
    if params.get("session_id"):
        where.append("s.id=?")
        args.append(params["session_id"])
    if archive_filter != "all":
        where.append("coalesce(a.archived,0)=?")
        args.append(int(archive_filter == "archived"))
    if params.get("device_id"):
        where.append("coalesce(si.device_id,?)=?")
        args.extend([local_device, params["device_id"]])
    snapshot = int(params.get("snapshot") or versions["snapshot"])
    if snapshot < 0 or (offset and "snapshot" not in params):
        raise ValueError("continuation requires the original snapshot")
    where.append("m.seq<=?")
    args.append(snapshot)
    parent = params.get("parent_session_id")
    if parent:
        if not store.db.execute(
            "SELECT 1 FROM messages m JOIN sessions s ON s.id=m.session_id "
            "WHERE m.project_id=? AND m.session_id=? AND m.seq<=? AND s.kind='main' LIMIT 1",
            (pid, parent, snapshot),
        ).fetchone():
            raise ValueError("parent conversation not found in this project")
        where.append("s.parent_session_id=? AND s.kind='subagent'")
        args.append(parent)
    elif params.get("include_subagents") not in ("true", "1"):
        where.append("s.kind='main'")
    if tool:
        where.append("s.tool=?")
        args.append(tool)
    if query:
        if store.database._pending_fts:
            store.database.flush_pending_fts()
        where.append("m.id IN (SELECT message_id FROM message_fts WHERE message_fts MATCH ?)")
        args.append(expression(query))
    if params.get("topic_id"):
        store.topics.require(pid, params["topic_id"])
        where.append("m.id IN (SELECT message_id FROM links WHERE topic_id=?)")
        args.append(params["topic_id"])
    pin_order = ("pin.position DESC,CASE WHEN pin.position IS NOT NULL THEN s.kind!='main' END,"
                 if prioritize_pins else "")
    found = store.db.execute(
        "SELECT s.id,s.tool,s.title,s.title_source,s.kind,s.agent_label,si.device_id,coalesce(a.archived,0) archived, "
        "pin.position IS NOT NULL AS pinned,parent.id AS parent_id, "
        "CASE WHEN s.kind='main' THEN ("
        "SELECT count(*) FROM sessions child "
        "WHERE child.parent_session_id=s.id AND child.kind='subagent' "
        "AND EXISTS(SELECT 1 FROM messages cm WHERE cm.project_id=m.project_id "
        "AND cm.session_id=child.id AND cm.seq<=?)) ELSE 0 END AS subagent_count, "
        "NOT EXISTS(SELECT 1 FROM messages peer WHERE peer.session_id=s.id "
        "AND peer.project_id!=m.project_id) AS can_rename, "
        "count(*) AS matched_messages,max(m.seq) AS latest_seq, "
        "max(event_time(m.timestamp,m.collected_at)) AS latest_event "
        "FROM messages m JOIN sessions s ON s.id=m.session_id "
        "LEFT JOIN sync_sessions si ON si.local_id=s.id"
        + parent_conversation_join(snapshot=True)
        + f"LEFT JOIN session_pins pin ON pin.project_id=m.project_id AND pin.session_id={CONVERSATION_GROUP} "
        f"LEFT JOIN archive_states a ON a.project_id=m.project_id AND a.session_id={CONVERSATION_GROUP} WHERE "
        + " AND ".join(where)
        + f" GROUP BY s.id ORDER BY {pin_order}latest_event DESC,s.id LIMIT ? OFFSET ?",
        [snapshot, snapshot, *args, page_size + 1, offset],
    ).fetchall()
    page = found[:page_size]
    titles, latest, counts = {}, {}, {}
    turns, topic_labels = {}, {}
    if page:
        ids = [row["id"] for row in page]
        slots = ",".join("?" for _ in ids)
        scope = "project_id=? AND session_id IN (" + slots + ")"
        counts = {
            row["session_id"]: (row["messages"], row["last_seq"])
            for row in store.db.execute(
                "SELECT session_id,count(*) AS messages,max(seq) AS last_seq FROM messages WHERE " + scope
                + " GROUP BY session_id", [pid, *ids]
            )
        }
        derive = {}
        for row in page:
            sid = row["id"]
            if row["can_rename"] and row["title"] and (
                row["title_source"] == "manual" or counts[sid][1] <= snapshot
            ):
                titles[sid] = (row["title"], row["title_source"])
            else:
                derive[sid] = row
        events = {sid: [] for sid in derive}
        turns = dict.fromkeys(ids, 0)
        include_roles = "role='user'"
        event_args = [pid, *ids, snapshot]
        if derive:
            include_roles += " OR session_id IN (" + ",".join("?" for _ in derive) + ")"
            event_args.extend(derive)
        for event in store.db.execute(
            "SELECT session_id,role,CASE WHEN role='tool' THEN '' ELSE text END AS text,"
            "json_extract(evidence,'$.call_id') AS call_id FROM messages WHERE " + scope
            + f" AND seq<=? AND ({include_roles}) ORDER BY seq", event_args,
        ):
            sid = event["session_id"]
            if event["role"] == "user" and meaningful_line(event["text"]):
                turns[sid] += 1
            if sid in derive:
                events[sid].append((event["role"], event["text"], event["call_id"]))
        for sid, row in derive.items():
            titles[sid] = session_title(
                events[sid], kind=row["kind"] if row["can_rename"] else "main",
                agent_label=row["agent_label"] if row["can_rename"] else "",
            )
        for label in store.db.execute(
            _VISIBLE_PROJECT_TOPICS
            + "SELECT DISTINCT m.session_id,t.id,t.name FROM visible_topics t "
            "JOIN links l ON l.topic_id=t.id JOIN messages m ON m.id=l.message_id "
            f"WHERE m.project_id=? AND m.session_id IN ({slots}) "
            "AND m.seq<=? ORDER BY t.name,t.id", [pid, pid, *ids, snapshot],
        ):
            topic_labels.setdefault(label["session_id"], []).append({"id": label["id"], "name": label["name"]})
        recent = store.db.execute(
            "SELECT session_id,timestamp,collected_at FROM ("
            "SELECT session_id,timestamp,collected_at,row_number() OVER ("
            "PARTITION BY session_id ORDER BY event_time(timestamp,collected_at) DESC,id) AS ordinal "
            "FROM messages WHERE " + scope + " AND seq<=?) WHERE ordinal=1",
            [pid, *ids, snapshot],
        )
        latest = {row["session_id"]: row["timestamp"] if parsed_time(row["timestamp"]) is not None
                  else row["collected_at"] for row in recent}
    items = []
    for row in page:
        sid = row["id"]
        title, source = titles[sid]
        labels = topic_labels.get(sid, [])
        items.append({
            "id": sid,
            "archived": bool(row["archived"]),
            "pinned": bool(row["pinned"]),
            "tool": row["tool"],
            "kind": row["kind"],
            "parent_id": row["parent_id"],
            "subagent_count": row["subagent_count"],
            "topic_ids": [label["id"] for label in labels],
            "topic_labels": labels,
            "turns": turns[sid],
            "matched_messages": row["matched_messages"],
            "latest_seq": row["latest_seq"],
            "latest_event": row["latest_event"],
            "preview": title,
            "title_source": source,
            "can_rename": bool(row["can_rename"]),
            "messages": counts[sid][0],
            "latest_at": latest[sid],
            "device_id": row["device_id"] or local_device,
            "is_remote": bool(row["device_id"] and row["device_id"] != local_device),
        })
    return {
        "items": items,
        "next_offset": offset + page_size if len(found) > page_size else None,
        "snapshot": snapshot,
        "archive_version": archive_version,
        "pin_version": pin_version,
    }
