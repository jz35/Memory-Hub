import pytest
from types import SimpleNamespace
from memory_hub.integrations.worker_runner import RunnerRegistry, RunnerCapabilities


def test_registry_isolated():
    def fake(name):
        return SimpleNamespace(capabilities=lambda: RunnerCapabilities(name, False))

    a, b = fake("one"), fake("two")
    registry = RunnerRegistry(a, b)
    assert registry.resolve("one") is a
    assert registry.resolve("two") is b
    with pytest.raises(ValueError):
        registry.register(fake("two"))
    with pytest.raises(ValueError):
        registry.resolve("unknown")
