from types import SimpleNamespace
from contextlib import closing
import secrets

import pytest

from memory_hub.api.web import BrowserSessions
from memory_hub.integrations.collaboration_policy import verify_local_grant
from memory_hub.storage.store import HubStore
from memory_hub.collaboration_models import ExecutionPolicy, LeadRef, TaskSpec
from memory_hub.integrations.collaboration_policy import rules_digest
from memory_hub.api.collaboration import CollaborationAPI


def test_no_forged_session():
    browser = BrowserSessions(SimpleNamespace(port=8765))
    for scope in (
        {"approved": True, "thread": "fake"},
        {"ui_session": {"csrf": "fake"}},
        {"method": "POST", "path": "/api/ui/collaboration", "headers": [(b"authorization", b"Bearer read")]},
    ):
        with pytest.raises(ValueError):
            verify_local_grant(browser, scope, "p", "approve", 1, "task")


def test_browser_and_lead_separation(tmp_path):
    browser = BrowserSessions(SimpleNamespace(port=8765))
    token, session = browser.exchange(browser.ticket()["ticket"])
    headers = {
        "host": "127.0.0.1:8765",
        "origin": "http://127.0.0.1:8765",
        "x-csrf-token": session["csrf"],
        "cookie": "mh_session=" + token,
    }
    scope = {
        "type": "http",
        "path": "/api/ui/collaboration",
        "method": "POST",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
    }
    with closing(HubStore(tmp_path / "hub.db")) as hub:
        p = hub.create_project("first", [str(tmp_path)])
        other = hub.create_project("second", [])
        api = CollaborationAPI(SimpleNamespace(store=hub), browser)
        pol = ExecutionPolicy(
            str(tmp_path), ("fake",), "profile", "model", ("a",), (), rules_digest(tmp_path, ("a",))
        )
        with pytest.raises(ValueError):
            api.configure(scope, p, pol, 0)
        assert browser.authenticate(scope, headers) is None
        api.configure(scope, p, pol, 0)
        proof = secrets.token_urlsafe(32)
        spec = TaskSpec("look", "verify", "fake", ("a",), (), LeadRef("lead"), 1, readonly=True)
        t = api.propose(p, spec, "req", proof)
        assert t["state"] == "proposed"
        key = t["id"]
        with pytest.raises(ValueError):
            api.approve({"approved": True}, p, key, 1)
        with pytest.raises(ValueError):
            api.cancel(p, key, 1, secrets.token_urlsafe(32))
        with pytest.raises(ValueError):
            api.get(other, key)
        with pytest.raises(ValueError):
            api.approve(dict(scope, headers=scope["headers"][:-1]), p, key, 1)
        with pytest.raises(ValueError):
            api.approve(dict(scope, path="/api/ui/session", headers=scope["headers"][:2]), p, key, 1)
        for header in (b"origin", b"x-csrf-token"):
            invalid = [(k, b"invalid" if k == header else v) for k, v in scope["headers"]]
            with pytest.raises(ValueError):
                api.approve(dict(scope, headers=invalid), p, key, 1)
        t = api.approve(scope, p, key, 1)
        assert t["state"] == "authorized"
        count = hub.db.total_changes
        assert api.get(p, key) == t and api.list_tasks(p)["items"][0]["id"] == key
        assert proof not in str(t) and "lead_digest" not in t
        assert api.events(p, key)["items"] and hub.db.total_changes == count
        assert api.cancel(p, key, 2, proof)["state"] == "cancelled"
        assert proof not in str(list(hub.db.iterdump()))
