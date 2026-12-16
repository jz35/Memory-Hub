from memory_hub.integrations.delivery.codex_desktop import CodexDesktopDeliveryPlugin


def test_target_binding_and_unknown_no_retry():
    sent = []

    def rpc(name, **kwargs):
        if name == "read_thread":
            return {"id": "thread", "host": "local", "cwd": "root", "status": "idle"}
        sent.append(kwargs)
        raise TimeoutError

    target = dict(id="thread", host="local", cwd="root")
    assert CodexDesktopDeliveryPlugin(rpc, enabled=True).deliver(target, "m", "message") == "fallback"
    plugin = CodexDesktopDeliveryPlugin(rpc, enabled=True, trusted_target=target)
    assert plugin.deliver(dict(target, cwd="wrong"), "m", "message") == "fallback"
    assert plugin.deliver(target, "m", "message") == "unknown"
    assert plugin.deliver(target, "m", "message") == "unknown"
    assert len(sent) == 1
