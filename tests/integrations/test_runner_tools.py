import sys
import pytest
from memory_hub.integrations.runner_tools import RunnerTools


def test_tools_check_every_operation(tmp_path):
    current = [True]
    tools = RunnerTools(tmp_path, ["a"], {}, lambda: current[0])
    tools.call("write", {"path": "a", "text": "value"})
    assert tools.call("read", {"path": "a"}) == "value"
    current[0] = False
    with pytest.raises(ValueError):
        tools.call("write", {"path": "a", "text": "bad"})
    assert (tmp_path / "a").read_text() == "value"


def test_no_shell_or_escapes(tmp_path):
    for name, arg in [
        ("read", {"path": "../x"}),
        ("write", {"path": "other", "text": "x"}),
        ("run", {"operation": "shell"}),
    ]:
        tools = RunnerTools(tmp_path, ["a"], {"shell": [sys.executable, "-c", "exit()"]}, lambda: True)
        with pytest.raises(ValueError):
            tools.call(name, arg)
        assert tools.denied


def test_safe_validation(tmp_path):
    (tmp_path / "a.py").write_text("raise Exception()")
    tools = RunnerTools(
        tmp_path, ["a.py"], {"syntax": [sys.executable, "-I", "-S", "-m", "py_compile", "a.py"]}, lambda: True
    )
    assert tools.call("run", {"operation": "syntax"}) == "exit 0"
    assert not (tmp_path / "__pycache__").exists()


def test_replayed_request_cannot_repeat_write(tmp_path):
    tools = RunnerTools(tmp_path, ["a"], {}, lambda: True)
    row = dict(id=1, method="tools/call", params=dict(name="write", arguments=dict(path="a", text="one")))
    reply = tools.rpc(row)
    (tmp_path / "a").write_text("later")
    assert tools.rpc(row) == reply
    assert (tmp_path / "a").read_text() == "later"
    row["params"]["arguments"]["text"] = "changed"
    assert tools.rpc(row)["result"]["isError"]
    assert tools.denied and (tmp_path / "a").read_text() == "later"
