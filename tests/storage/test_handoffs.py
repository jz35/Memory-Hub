from contextlib import closing

import pytest

from memory_hub.storage.store import HubStore


@pytest.fixture
def hub(tmp_path):
    with closing(HubStore(tmp_path / "hub.sqlite3")) as store:
        yield store


def test_handoff_uses_only_its_projects_topic_and_source(hub):
    project = hub.create_project("One", [])
    other = hub.create_project("Two", [])
    message = hub.add_message(project, "source", "codex", "m", "user", "Topic evidence",
                              source="fixture", position=0)
    topic = hub.create_topic(project, "Launch", [])
    hub.link_messages(project, topic, [message])
    foreign_topic = hub.create_topic(other, "Foreign", [])

    def create(**refs):
        return hub.create_handoff(project, "Continue", "Confirmed facts", ["Review evidence"],
                                  ["src/main.py"], "cursor", **refs)

    with pytest.raises(ValueError, match="topic"):
        create(topic_id=foreign_topic)
    with pytest.raises(ValueError, match="session"):
        hub.create_handoff(other, "Continue", "", [], [], "cursor", source_session_id="codex:source")
    handoff = create(topic_id=topic, source_session_id="codex:source")
    detail = hub.get_handoff(handoff["id"])
    assert detail["from_tool"] == "codex" and detail["source_session_id"] == "codex:source"
    assert detail["topic_excerpts"][0]["text"] == "Topic evidence"
    with pytest.raises(ValueError):
        hub.get_handoff(handoff["id"], project_id=other)
    with pytest.raises(ValueError):
        hub.update_handoff_status(handoff["id"], "invalid")
    accepted = hub.update_handoff_status(handoff["id"], "accepted")
    assert hub.update_handoff_status(handoff["id"], "accepted")["updated_at"] == accepted["updated_at"]
    assert not hub.list_handoffs(project)["items"]
    assert hub.list_handoffs(project, "accepted")["items"][0]["id"] == handoff["id"]
    hub.archive_topic(project, topic)
    assert hub.get_handoff(handoff["id"])["topic_excerpts"] == []
    hub.pause(project)
    with pytest.raises(ValueError):
        hub.get_handoff(handoff["id"])
    with pytest.raises(ValueError):
        hub.update_handoff_status(handoff["id"], "done")


def test_handoff_limits_and_bounded_listing(hub):
    project = hub.create_project("One", [])
    for summary, steps, files in [("x" * 8001, [], []), ("", ["x"] * 21, []), ("", [], ["x"] * 101)]:
        with pytest.raises(ValueError):
            hub.create_handoff(project, "Title", summary, steps, files, "cursor")
    first = hub.create_handoff(project, "First", "x" * 1000, ["step"], ["file.py"], "cursor")
    second = hub.create_handoff(project, "Second", "", [], [], "cursor")
    detail = hub.get_handoff(first["id"], max_chars=256)
    assert len(detail["summary"]) == 256 and detail["truncated"]
    assert detail["from_tool"] == "unknown"
    page = hub.list_handoffs(project, limit=1)
    assert page["items"][0]["id"] == second["id"]
    assert hub.list_handoffs(project, limit=1, cursor=page["next_cursor"])["items"][0]["id"] == first["id"]
    with pytest.raises(ValueError):
        hub.list_handoffs(project, "accepted", cursor=page["next_cursor"])


def test_guarded_handoff_status_handles_retry_and_stale_agent(hub):
    project = hub.create_project("One", [])
    other = hub.create_project("Two", [])
    record = hub.create_handoff(project, "Continue", "", [], [], "claude", from_tool="codex")
    hid = record["id"]
    assert hub.get_handoff(hid, project_id=project)["from_tool"] == "codex"
    with pytest.raises(ValueError, match="project"):
        hub.update_handoff_status(hid, "accepted", project_id=other, expected_status="open")
    with pytest.raises(ValueError, match="transition"):
        hub.update_handoff_status(hid, "done", project_id=project, expected_status="open")
    accepted = hub.update_handoff_status(hid, "accepted", project_id=project, expected_status="open")
    assert hub.update_handoff_status(hid, "accepted", project_id=project, expected_status="open") == accepted
    done = hub.update_handoff_status(hid, "done", project_id=project, expected_status="accepted")
    stale = hub.update_handoff_status(hid, "accepted", project_id=project, expected_status="open")
    assert stale == {**done, "conflict": True}
    assert hub.get_handoff(hid)["status"] == "done"
