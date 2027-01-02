"""Transactional schema upgrades. Backups read committed state under the upgrade lock."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3

from ..sync.store import queue_schema

from .project_stats import install as v20_schema

from .delegation import install as v21_schema

from .memory_tasks import install as v22_schema

from .structured_handoffs import install as v23_schema

from .fts_meta import install as v24_schema

SCHEMA_VERSION = 24


def sync_identity_schema(db):
    for statement in (
        'CREATE TABLE IF NOT EXISTS sync_devices(device_id TEXT PRIMARY KEY)',
        'CREATE TABLE IF NOT EXISTS sync_roots(root_id TEXT PRIMARY KEY,local_root TEXT NOT NULL UNIQUE)',
        'CREATE TABLE IF NOT EXISTS sync_projects(local_id TEXT PRIMARY KEY REFERENCES projects(id),global_id TEXT NOT NULL UNIQUE)',
        'CREATE TABLE IF NOT EXISTS sync_sessions(local_id TEXT PRIMARY KEY REFERENCES sessions(id),global_id TEXT NOT NULL UNIQUE,device_id TEXT NOT NULL REFERENCES sync_devices(device_id))',
        'CREATE TABLE IF NOT EXISTS sync_messages(local_id TEXT PRIMARY KEY,global_id TEXT NOT NULL UNIQUE,device_id TEXT NOT NULL REFERENCES sync_devices(device_id))',
    ):
        db.execute(statement)


def sync_queue_schema(db):
    queue_schema(db)


def sync_client_schema(db):
    db.execute('CREATE TABLE sync_client_state(slot INTEGER PRIMARY KEY CHECK(slot=1),body TEXT NOT NULL)')
    db.execute('CREATE TABLE sync_project_state(local_id TEXT PRIMARY KEY REFERENCES projects(id),'
               'enabled INTEGER NOT NULL,boundary INTEGER NOT NULL,scanned INTEGER NOT NULL)')
    db.execute('CREATE TABLE sync_upload_state(op_id TEXT PRIMARY KEY,upload_id TEXT NOT NULL,digest TEXT NOT NULL,next_chunk INTEGER NOT NULL DEFAULT 0)')
    db.execute('CREATE TABLE sync_download_state(op_id TEXT PRIMARY KEY,epoch TEXT NOT NULL,size INTEGER NOT NULL,digest TEXT NOT NULL)')
    db.execute('CREATE TABLE sync_download_chunks(op_id TEXT NOT NULL,idx INTEGER NOT NULL,data BLOB NOT NULL,PRIMARY KEY(op_id,idx))')
    db.execute('CREATE INDEX sync_outbox_entity ON sync_outbox(json_extract(body,\'$.entity_id\'))')
    db.execute('CREATE INDEX sync_outbox_project ON sync_outbox(json_extract(body,\'$.global_project_id\'))')


def sync_parking_schema(db):
    db.execute('CREATE TABLE sync_parked(seq INTEGER PRIMARY KEY AUTOINCREMENT,op_id TEXT UNIQUE NOT NULL,'
               'global_project_id TEXT NOT NULL,entity_id TEXT NOT NULL,kind TEXT NOT NULL,body TEXT NOT NULL)')
    db.execute('CREATE INDEX sync_parked_project ON sync_parked(global_project_id,seq)')
    db.execute('CREATE INDEX sync_parked_entity ON sync_parked(entity_id)')


def _table_exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def v7_schema(db):
    if not _table_exists(db, 'device_names'):
        db.execute('CREATE TABLE device_names(device_id TEXT PRIMARY KEY,name TEXT NOT NULL,'
                   'pending INTEGER NOT NULL DEFAULT 0)')
    if not _table_exists(db, 'message_chunks'):
        db.execute('CREATE TABLE message_chunks(fts_rowid INTEGER PRIMARY KEY,'
                   'message_id TEXT NOT NULL,chunk INTEGER NOT NULL)')
        db.execute('CREATE INDEX message_chunks_message ON message_chunks(message_id)')
        db.execute('INSERT INTO message_chunks(fts_rowid,message_id,chunk) '
                   'SELECT rowid,message_id,chunk FROM message_fts')


def v8_schema(db):
    """The split release used version 8 for the v7 tables. There is no v8 schema change."""


def v9_schema(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
    if 'title' not in columns:
        db.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
    if 'title_source' not in columns:
        db.execute("ALTER TABLE sessions ADD COLUMN title_source TEXT NOT NULL DEFAULT ''")
    if 'kind' not in columns:
        db.execute("ALTER TABLE sessions ADD COLUMN kind TEXT NOT NULL DEFAULT 'main'")
    if 'parent_session_id' not in columns:
        db.execute('ALTER TABLE sessions ADD COLUMN parent_session_id TEXT')
    if 'agent_label' not in columns:
        db.execute("ALTER TABLE sessions ADD COLUMN agent_label TEXT NOT NULL DEFAULT ''")
    db.execute('CREATE INDEX IF NOT EXISTS sessions_parent ON sessions(parent_session_id)')
    topic_columns = {row[1] for row in db.execute('PRAGMA table_info(topics)')}
    if 'created_at' not in topic_columns:
        db.execute("ALTER TABLE topics ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
    if not _table_exists(db, 'handoffs'):
        db.execute(
            'CREATE TABLE handoffs(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),'
            'topic_id TEXT,from_tool TEXT NOT NULL,to_tool TEXT NOT NULL,title TEXT NOT NULL,'
            'summary TEXT NOT NULL,next_steps TEXT NOT NULL,files TEXT NOT NULL,source_session_id TEXT,'
            "status TEXT NOT NULL DEFAULT 'open',created_at TEXT NOT NULL,updated_at TEXT NOT NULL)"
        )
        db.execute('CREATE INDEX handoffs_project ON handoffs(project_id,status,created_at)')


def v10_schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS agent_runs(id TEXT PRIMARY KEY, handoff_id TEXT NOT NULL REFERENCES handoffs(id),"
        " project_id TEXT NOT NULL REFERENCES projects(id), request_id TEXT NOT NULL, target TEXT NOT NULL,"
        " project_path TEXT NOT NULL, retry_of TEXT REFERENCES agent_runs(id), status TEXT NOT NULL,"
        " cancel_requested INTEGER NOT NULL DEFAULT 0, snapshot_id TEXT, result TEXT, error TEXT,"
        " created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, UNIQUE(project_id,request_id))"
    )
    db.execute("CREATE INDEX IF NOT EXISTS agent_runs_handoff ON agent_runs(handoff_id,created_at DESC,id DESC)")


def v11_schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS archive_states("
        "project_id TEXT NOT NULL REFERENCES projects(id),session_id TEXT NOT NULL,"
        "archived INTEGER NOT NULL CHECK(archived IN (0,1)),revision INTEGER NOT NULL,"
        "device_id TEXT NOT NULL,update_seq INTEGER NOT NULL,PRIMARY KEY(project_id,session_id))"
    )
    db.execute("CREATE INDEX IF NOT EXISTS archive_project_version ON archive_states(project_id,update_seq)")
    db.execute("CREATE TABLE IF NOT EXISTS sync_archive_cursor(slot INTEGER PRIMARY KEY CHECK(slot=1),"
               "value TEXT NOT NULL)")


def v12_schema(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(diagnostics)")}
    if "metadata" not in columns:
        db.execute("ALTER TABLE diagnostics ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")


def v13_schema(db):
    project_columns = {row[1] for row in db.execute("PRAGMA table_info(projects)")}
    if "pinned_at" not in project_columns:
        db.execute("ALTER TABLE projects ADD COLUMN pinned_at TEXT")
    if "pin_version" not in project_columns:
        db.execute("ALTER TABLE projects ADD COLUMN pin_version INTEGER NOT NULL DEFAULT 0")
    handoff_columns = {row[1] for row in db.execute("PRAGMA table_info(handoffs)")}
    if "removed_at" not in handoff_columns:
        db.execute("ALTER TABLE handoffs ADD COLUMN removed_at TEXT")
    db.execute(
        "CREATE TABLE IF NOT EXISTS session_pins(project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,"
        "session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,"
        "position INTEGER NOT NULL,PRIMARY KEY(project_id,session_id))"
    )


def v14_schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS custom_agents("
        "id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),"
        "root TEXT NOT NULL,name TEXT NOT NULL,spec TEXT NOT NULL,UNIQUE(project_id,root))"
    )


def v15_schema(db):
    # Execute DDL one statement at a time. executescript would commit the migration transaction.
    ddl = """
    CREATE TABLE IF NOT EXISTS collaboration_projects(
      project_id TEXT PRIMARY KEY REFERENCES projects(id), revision INTEGER NOT NULL,
      policy TEXT NOT NULL, common_dir TEXT NOT NULL, grant_id TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS collaboration_grants(
      id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), action TEXT NOT NULL,
      subject TEXT NOT NULL, version INTEGER NOT NULL, issued_at TEXT NOT NULL, policy TEXT);
    CREATE TABLE IF NOT EXISTS collaboration_tasks(
      seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, project_id TEXT NOT NULL REFERENCES projects(id),
      request_id TEXT NOT NULL, request_digest TEXT NOT NULL, lead_digest TEXT NOT NULL,
      revision INTEGER NOT NULL, policy_revision INTEGER NOT NULL, state_version INTEGER NOT NULL DEFAULT 1,
      state TEXT NOT NULL, execution_state TEXT NOT NULL DEFAULT 'idle', review_state TEXT NOT NULL DEFAULT 'none',
      notification_state TEXT NOT NULL DEFAULT 'none', integration_state TEXT NOT NULL DEFAULT 'none',
      wait_reason TEXT, waiting_since TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
      stop_requested INTEGER NOT NULL DEFAULT 0, grant_id TEXT REFERENCES collaboration_grants(id),
      readonly INTEGER NOT NULL, common_dir TEXT NOT NULL, occupied INTEGER NOT NULL DEFAULT 0,
      owner_epoch TEXT, attempt_id TEXT, code_digest TEXT, execution_seconds INTEGER NOT NULL DEFAULT 0,
      rework_count INTEGER NOT NULL DEFAULT 0, raw_used INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(project_id, request_id));
    CREATE INDEX IF NOT EXISTS collaboration_by_project ON collaboration_tasks(project_id,seq);
    CREATE UNIQUE INDEX IF NOT EXISTS collaboration_project_writer ON collaboration_tasks(project_id)
      WHERE occupied=1 AND readonly=0;
    CREATE UNIQUE INDEX IF NOT EXISTS collaboration_repo_writer ON collaboration_tasks(common_dir)
      WHERE occupied=1 AND readonly=0;
    CREATE TABLE IF NOT EXISTS collaboration_revisions(
      task_id TEXT REFERENCES collaboration_tasks(id), revision INTEGER, spec TEXT NOT NULL,
      policy_revision INTEGER NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(task_id,revision));
    CREATE TABLE IF NOT EXISTS collaboration_attempts(
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL, revision INTEGER NOT NULL, reason TEXT NOT NULL,
      owner_epoch TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, result TEXT,
      FOREIGN KEY(task_id,revision) REFERENCES collaboration_revisions(task_id,revision));
    CREATE UNIQUE INDEX IF NOT EXISTS collaboration_open_attempt ON collaboration_attempts(task_id)
      WHERE ended_at IS NULL;
    CREATE TABLE IF NOT EXISTS collaboration_reviews(
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES collaboration_tasks(id),
      attempt_id TEXT NOT NULL UNIQUE REFERENCES collaboration_attempts(id), decision TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS collaboration_deliveries(
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES collaboration_tasks(id), revision INTEGER NOT NULL,
      attempt_id TEXT NOT NULL REFERENCES collaboration_attempts(id), kind TEXT NOT NULL, payload_ref TEXT NOT NULL,
      state TEXT NOT NULL, receipt TEXT, UNIQUE(task_id,revision,attempt_id,kind));
    CREATE TABLE IF NOT EXISTS collaboration_integrations(
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES collaboration_tasks(id), revision INTEGER NOT NULL,
      attempt_id TEXT NOT NULL UNIQUE REFERENCES collaboration_attempts(id), code_digest TEXT NOT NULL,
      before_digest TEXT NOT NULL, after_digest TEXT NOT NULL, mode TEXT NOT NULL,
      state TEXT NOT NULL, observed TEXT, validated INTEGER);
    CREATE TABLE IF NOT EXISTS collaboration_workspaces(
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE REFERENCES collaboration_tasks(id),
      original_root TEXT NOT NULL, path TEXT NOT NULL UNIQUE, base_digest TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS collaboration_session_bindings(
      task_id TEXT PRIMARY KEY REFERENCES collaboration_tasks(id), tool TEXT NOT NULL, native_id TEXT NOT NULL,
      hub_session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL, workspace_id TEXT REFERENCES collaboration_workspaces(id),
      UNIQUE(tool,native_id));
    CREATE TABLE IF NOT EXISTS collaboration_evidence(
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES collaboration_tasks(id),
      kind TEXT NOT NULL, digest TEXT NOT NULL, original_bytes INTEGER NOT NULL, chars INTEGER NOT NULL,
      truncated INTEGER NOT NULL, cleared INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS collaboration_chunks(
      evidence_id TEXT REFERENCES collaboration_evidence(id), part INTEGER, body TEXT NOT NULL,
      PRIMARY KEY(evidence_id,part));
    CREATE TABLE IF NOT EXISTS collaboration_events(
      task_id TEXT, seq INTEGER, revision INTEGER NOT NULL, attempt_id TEXT REFERENCES collaboration_attempts(id),
      source TEXT NOT NULL, source_key TEXT NOT NULL, source_seq INTEGER, kind TEXT NOT NULL,
      payload TEXT NOT NULL, digest TEXT NOT NULL, gap INTEGER NOT NULL, created_at TEXT NOT NULL,
      evidence_id TEXT REFERENCES collaboration_evidence(id), PRIMARY KEY(task_id,seq),
      FOREIGN KEY(task_id,revision) REFERENCES collaboration_revisions(task_id,revision),
      UNIQUE(task_id,source,source_key), UNIQUE(task_id,source,source_seq));
    CREATE INDEX IF NOT EXISTS collaboration_revision_events ON collaboration_events(task_id,revision,seq);
    """
    for statement in ddl.split(";"):
        if statement.strip():
            db.execute(statement)


def v16_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_baselines(
        workspace_id TEXT PRIMARY KEY REFERENCES collaboration_workspaces(id),
        snapshot TEXT NOT NULL, base_commit TEXT NOT NULL, git_dir TEXT NOT NULL,
        cleaned_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_journal(
        integration_id TEXT PRIMARY KEY REFERENCES collaboration_integrations(id),
        workspace_id TEXT NOT NULL REFERENCES collaboration_baselines(workspace_id),
        plan TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_writes(
        integration_id TEXT REFERENCES collaboration_journal(integration_id),
        path TEXT NOT NULL, before_image BLOB, written_at TEXT,
        PRIMARY KEY(integration_id,path))""")


def v17_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_executions(
        attempt_id TEXT PRIMARY KEY REFERENCES collaboration_attempts(id),
        runner TEXT NOT NULL, policy_revision INTEGER NOT NULL, model TEXT,
        workspace_id TEXT REFERENCES collaboration_workspaces(id),
        native_id TEXT, pid INTEGER, created TEXT, elapsed INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE INDEX IF NOT EXISTS collaboration_native_session
        ON collaboration_executions(runner,native_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_source_links(
        task_id TEXT NOT NULL REFERENCES collaboration_tasks(id),
        native_id TEXT NOT NULL, native_key TEXT NOT NULL,
        message_id TEXT UNIQUE NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        event_seq INTEGER, PRIMARY KEY(task_id,native_id,native_key),
        FOREIGN KEY(task_id,event_seq) REFERENCES collaboration_events(task_id,seq))""")


def v18_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_leads(
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
        label TEXT NOT NULL, token_digest TEXT UNIQUE NOT NULL,
        created_at TEXT NOT NULL, revoked_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_notices(
        task_id TEXT REFERENCES collaboration_tasks(id), marker TEXT NOT NULL,
        state TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(task_id,marker))""")
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_artifacts(
        attempt_id TEXT REFERENCES collaboration_attempts(id), kind TEXT NOT NULL,
        evidence_id TEXT NOT NULL REFERENCES collaboration_evidence(id),
        PRIMARY KEY(attempt_id,kind))""")


def v19_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS collaboration_review_jobs(
        attempt_id TEXT PRIMARY KEY REFERENCES collaboration_attempts(id),
        revision INTEGER NOT NULL, fingerprint TEXT NOT NULL, phase TEXT NOT NULL,
        owner TEXT, heartbeat REAL, lease_until REAL NOT NULL DEFAULT 0, pid INTEGER, created TEXT,
        retries INTEGER NOT NULL DEFAULT 0, next_run REAL NOT NULL DEFAULT 0,
        spent REAL NOT NULL DEFAULT 0, error TEXT, coverage TEXT NOT NULL DEFAULT '[]')""")
    # Existing v18 tasks may already have the sanitized final result in their event stream.
    db.execute("""INSERT OR IGNORE INTO collaboration_artifacts(attempt_id,kind,evidence_id)
        SELECT t.attempt_id,'report',min(e.evidence_id) FROM collaboration_tasks t
        JOIN collaboration_events e ON e.task_id=t.id AND e.attempt_id=t.attempt_id
            AND e.revision=t.revision AND e.source=t.attempt_id AND e.kind='result'
        WHERE t.execution_state='finished' AND t.review_state='pending'
        GROUP BY t.attempt_id HAVING count(*)=1 AND min(e.evidence_id) IS NOT NULL""")


MIGRATIONS = {3: sync_identity_schema, 4: sync_queue_schema, 5: sync_client_schema,
              6: sync_parking_schema, 7: v7_schema, 8: v8_schema, 9: v9_schema, 10: v10_schema,
              11: v11_schema, 12: v12_schema, 13: v13_schema, 14: v14_schema, 15: v15_schema,
              16: v16_schema, 17: v17_schema, 18: v18_schema, 19: v19_schema, 20: v20_schema, 21: v21_schema,
              22: v22_schema, 23: v23_schema, 24: v24_schema}


def _backup(path, version):
    prefix = f'pre-v{version + 1:02d}-'
    backup = Path(path).with_name(prefix + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.sqlite3')
    # A separate reader avoids backup() waiting on our own write transaction.
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)


def migrate(db, path, base_schema):
    db.execute('BEGIN IMMEDIATE')
    try:
        version = db.execute('PRAGMA user_version').fetchone()[0]
        # The split release stored the v7 tables at version 8. That stamp continues into v9.
        if version == 8 and not (
            _table_exists(db, 'device_names') and _table_exists(db, 'message_chunks')
        ):
            raise ValueError('database version is newer than this application')
        if version > SCHEMA_VERSION or version < 0:
            raise ValueError('database version is newer than this application')
        if version == SCHEMA_VERSION:
            # A device-names-only v7 may have been stamped current before its chunk map existed.
            if not _table_exists(db, 'message_chunks'):
                _backup(path, version)
                MIGRATIONS[7](db)
            db.execute('COMMIT')
            return
        # Version 7 can carry device names without the chunk map. Rebuild that map, then continue.
        repair_chunks = version == 7 and not _table_exists(db, 'message_chunks')
        if version:
            _backup(path, version)
        if version < 2:
            for statement in base_schema.split(';'):
                if statement.strip():
                    db.execute(statement)
            db.execute('PRAGMA user_version=2')
            version = 2
        if repair_chunks:
            MIGRATIONS[7](db)
        start = 8 if repair_chunks else version + 1
        for target in range(start, SCHEMA_VERSION + 1):
            MIGRATIONS[target](db)
            db.execute(f'PRAGMA user_version={target}')
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise
