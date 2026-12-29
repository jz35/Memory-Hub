"""Transactional local store. All public reads require an explicit enabled project."""

from ..retrieval.conversations import Conversations
from ..retrieval.search import Search
from .agent_runs import AgentRuns
from .archives import Archives
from .collaboration import Collaboration
from .cursors import pack, unpack
from .database import Database
from .handoffs import Handoffs
from .ingest import IngestState
from .maintenance import Maintenance
from .memory_tasks import TaskMemory
from .messages import Messages
from .projects import Projects
from .topics import Topics

__all__ = ["HubStore", "pack", "unpack"]


class HubStore:
    def __init__(self, path):
        self._search_cache = None
        self.database = Database(path)
        self.database.owner = self
        self.projects = Projects(self)
        self.archives = Archives(self)
        self.messages = Messages(self)
        self.topics = Topics(self)
        self.handoffs = Handoffs(self)
        self.task_memory = TaskMemory(self)
        self.agent_runs = AgentRuns(self)
        self.collaboration = Collaboration(self)
        self.conversations = Conversations(self)
        self.search = Search(self)
        self.ingest = IngestState(self)
        self.maintenance = Maintenance(self)

    @property
    def path(self):
        return self.database.path

    @property
    def db(self):
        return self.database.db

    @db.setter
    def db(self, value):
        self.database.db = value

    @property
    def lock(self):
        return self.database.lock

    @lock.setter
    def lock(self, value):
        self.database.lock = value

    def close(self):
        self.database.close()

    @property
    def local_device_id(self) -> str:
        return self.database.local_device_id

    def _ensure_local_device(self):
        self.database.ensure_local_device()

    @property
    def sync_store(self):
        return self.database.sync_store

    @property
    def tx_cache(self):
        return self.database.tx_cache

    def clear_tx_cache(self):
        self.database.clear_tx_cache()

    def transaction(self):
        return self.database.transaction()

    def _project(self, project_id):
        return self.projects.require(project_id)

    def list_collaboration_tasks(self, project_id, **kwargs):
        return self.collaboration.list_tasks(project_id, **kwargs)

    def get_collaboration_task(self, project_id, task_id):
        return self.collaboration.get_task(project_id, task_id)

    def get_collaboration_revision(self, project_id, task_id, revision):
        return self.collaboration.get_revision(project_id, task_id, revision)

    def list_collaboration_events(self, project_id, task_id, **kwargs):
        return self.collaboration.list_events(project_id, task_id, **kwargs)

    def read_collaboration_evidence(self, project_id, task_id, evidence_id, **kwargs):
        return self.collaboration.read_evidence(project_id, task_id, evidence_id, **kwargs)

    def create_project(self, name, paths):
        return self.projects.create(name, paths)

    def map_path(self, project_id, path):
        return self.projects.map_path(project_id, path)

    def resolve_project(self, path, include_paused=False):
        return self.projects.resolve(path, include_paused)

    def project_for_path(self, path):
        return self.projects.for_path(path)

    def list_projects(self):
        return self.projects.list()

    def pause(self, project_id, paused=True):
        return self.projects.pause(project_id, paused)

    def add_message(self, *args, **kwargs):
        return self.messages.add(*args, **kwargs)

    def note_session(self, *args, **kwargs):
        return self.messages.note_session(*args, **kwargs)

    def _delete_fts(self, message_id: str) -> None:
        self.messages.delete_fts(message_id)

    def _index_message(self, message_id: str, text: str) -> None:
        self.messages.index(message_id, text)

    def create_topic(self, project_id, name, aliases, state="confirmed"):
        return self.topics.create(project_id, name, aliases, state)

    def _topic(self, project_id, topic_id):
        return self.topics.require(project_id, topic_id)

    def list_topics(self, project_id, query=""):
        return self.topics.list(project_id, query)

    def list_topics_page(self, project_id, query="", cursor=None, limit=100):
        return self.topics.page(project_id, query, cursor, limit)

    def link_messages(self, project_id, topic_id, message_ids, method="user"):
        return self.topics.link(project_id, topic_id, message_ids, method)

    def unlink_messages(self, project_id, topic_id, message_ids):
        return self.topics.unlink(project_id, topic_id, message_ids)

    def archive_topic(self, project_id, topic_id):
        return self.topics.archive(project_id, topic_id)

    def rename_topic(self, project_id, topic_id, name, aliases):
        return self.topics.rename(project_id, topic_id, name, aliases)

    def merge_topics(self, project_id, source, target):
        return self.topics.merge(project_id, source, target)

    def discard_cursor_wrapper_topics(self, project_id, mid):
        return self.topics.discard_cursor_wrappers(project_id, mid)

    def assign_topic(self, project_id, mid, **kwargs):
        return self.topics.assign(project_id, mid, **kwargs)

    def create_handoff(self, *args, **kwargs):
        return self.handoffs.create(*args, **kwargs)

    def list_handoffs(self, *args, **kwargs):
        return self.handoffs.list(*args, **kwargs)

    def get_handoff(self, *args, **kwargs):
        return self.handoffs.get(*args, **kwargs)

    def update_handoff_status(self, *args, **kwargs):
        return self.handoffs.set_status(*args, **kwargs)

    def list_memory_tasks(self, *args, **kwargs):
        return self.task_memory.list_tasks(*args, **kwargs)

    def get_task_context(self, *args, **kwargs):
        return self.task_memory.get_task_context(*args, **kwargs)

    def save_task_checkpoint(self, *args, **kwargs):
        return self.task_memory.save_semantic_checkpoint(*args, **kwargs)

    def delete_messages(self, project_id, message_ids, *, _sync_import=False):
        return self.messages.delete(project_id, message_ids, _sync_import=_sync_import)

    def _provenance(self, item):
        return self.conversations.provenance(item)

    def _provenance_batch(self, items: list[dict]) -> list[dict]:
        return self.conversations.provenance_batch(items)

    def _page(self, rows, scope, cursor, limit, max_chars, descending=False, snapshot=None, order_key="seq"):
        return self.conversations.page(
            rows, scope, cursor, limit, max_chars, descending, snapshot, order_key
        )

    def read_conversation(
        self, project_id, session_id, cursor=None, limit=30, max_chars=12000, around_message_id=None, roles=None
    ):
        return self.conversations.read(
            project_id, session_id, cursor, limit, max_chars, around_message_id, roles=roles
        )

    def search_context(self, *args, **kwargs):
        return self.search.context(*args, **kwargs)

    def _ranked_hits(self, expr, project_id, snapshot, topic_id, tools, since, until, roles, include_archived=True):
        return self.search.ranked_hits(
            expr, project_id, snapshot, topic_id, tools, since, until, roles, include_archived
        )

    def _uncached_ranked_hits(self, expr, project_id, snapshot, topic_id, tools, since, until, roles,
                              include_archived=True):
        return self.search.uncached_ranked_hits(
            expr, project_id, snapshot, topic_id, tools, since, until, roles, include_archived
        )

    def _search_page(self, rows, expr, terms, limit, max_chars):
        return self.search.page(rows, expr, terms, limit, max_chars)

    def get_topic_context(self, project_id, topic_id, query=None, max_chars=12000, cursor=None):
        return self.conversations.topic_context(project_id, topic_id, query, max_chars, cursor)

    def checkpoint(self, source_id):
        return self.ingest.checkpoint(source_id)

    def hold_unassigned(self, source_id, data):
        return self.ingest.hold_unassigned(source_id, data)

    def list_unassigned(self):
        return self.ingest.list_unassigned()

    def assign_unassigned(self, project_id, source_id):
        return self.ingest.assign_unassigned(project_id, source_id)

    def save_checkpoint(self, source_id, state):
        return self.ingest.save_checkpoint(source_id, state)

    def diagnostic(self, source_id, status, detail="", **metadata):
        return self.ingest.diagnostic(source_id, status, detail, **metadata)

    def status(self):
        return self.maintenance.status()

    def backup(self, target):
        return self.maintenance.backup(target)

    def export(self, project_id):
        return self.maintenance.export(project_id)
