from memory_hub.integrations.notifications import NotificationService
from tests.storage.test_collaboration import ctx, approved  # noqa: F401


def test_local_fallback_and_marker(ctx):  # noqa: F811
    hub, c, p, spec, _ = ctx
    calls = []

    def send(message):
        calls.append(message)
        raise OSError("offline")

    n = NotificationService(c, send=send)
    t = approved(c, p, spec)
    t = c.set_wait(p, t["id"], "permission", t["state_version"])
    n.scan()
    n.scan()
    assert len(calls) == 1
    assert t["id"] in n.summary(t) and "get_task" in n.summary(t)
    assert c.get_task(p, t["id"])["wait_reason"] == "permission"


def test_unknown_delivery_falls_back_once_across_restart(ctx):  # noqa: F811
    from tests.storage.test_collaboration import start, result

    _, c, p, spec, _ = ctx
    sent, local = [], []

    class Delivery:
        def deliver(self, target, marker, message):
            sent.append(marker)
            raise TimeoutError

    t = approved(c, p, spec)
    a = start(c, p, t)
    c.finish_attempt(p, a["id"], result(), 1)
    for _ in range(2):
        NotificationService(c, send=local.append, delivery=Delivery()).scan()
    assert len(sent) == len(local) == 1
    assert t["id"] in sent[0]
