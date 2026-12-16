import hashlib
import json
from pathlib import Path
import sys
from threading import Event

import httpx
import pytest

from memory_hub.integrations.runners.adapter_probe import check_adapter
from memory_hub.integrations.runners.generic_api import GenericAPI
from memory_hub.integrations.runners.generic_cli import GenericCLI


def cli(code, approved=True):
    exe = Path(sys.executable).resolve()
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    return GenericCLI(exe, ("-I", "-c", code), digest if approved else "old")


def test_real_cli(monkeypatch):
    monkeypatch.setenv("PRIVATE_FIXTURE", "hidden")
    adapter = cli("import sys,os; assert 'PRIVATE_FIXTURE' not in os.environ; print(sys.stdin.read().split()[-1])")
    result = check_adapter(adapter)
    assert result.status == "reachable" and not result.verified_roles
    assert check_adapter(cli("pass", False)).status == "permission_denied"
    assert check_adapter(cli("print('wrong')")).status == "invalid_response"
    assert check_adapter(cli("import time; time.sleep(5)"), timeout=0.3).status == "timeout"
    cancel = Event()
    cancel.set()
    assert check_adapter(adapter, cancel).status == "cancelled"


@pytest.mark.parametrize("code,status", [(200, "reachable"), (302, "unavailable"), (401, "permission_denied")])
def test_api(code, status):
    requests = []

    def reply(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer fake"
        data = json.loads(request.content)
        assert set(data) == {"model", "messages"}
        marker = data["messages"][0]["content"].split()[-1]
        return httpx.Response(code, headers={"Location": "https://other.invalid"},
                              json={"choices": [{"message": {"content": marker}}]})

    api = GenericAPI("https://example.invalid/v1/chat/completions", "test", lambda: "fake", httpx.MockTransport(reply))
    result = check_adapter(api)
    assert len(requests) == 1 and result.status == status and not result.verified_roles


def test_no_secret_for_insecure_endpoint():
    calls = []
    api = GenericAPI("http://example.invalid", "test", lambda: calls.append(1))
    assert check_adapter(api).status == "unavailable"
    assert not calls
