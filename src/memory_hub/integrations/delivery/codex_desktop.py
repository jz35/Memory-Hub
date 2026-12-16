"""Use only an explicitly supplied, authenticated app-tools channel. Never probe other pipes."""

from threading import Lock


class CodexDesktopDeliveryPlugin:
    def __init__(self, rpc=None, *, enabled=False, trusted_target=None):
        self.trusted_target = dict(trusted_target or {})
        self.rpc = rpc
        self.enabled = enabled
        self.outcomes = {}
        self.lock = Lock()

    def discover(self):
        return self.enabled and callable(self.rpc)

    def validate_target(self, target):
        if (
            not self.discover()
            or target != self.trusted_target
            or not all(target.get(k) for k in ("id", "host", "cwd"))
        ):
            return False
        info = self.rpc("read_thread", threadId=target["id"], includeTurns=False)
        thread = info.get("thread", info)
        return thread.get("status") == "idle" and all(
            thread.get(k) == target[k] for k in ("id", "host", "cwd")
        )

    def deliver(self, target, marker, message):
        with self.lock:
            if marker in self.outcomes:
                return self.outcomes[marker]
            try:
                if not self.validate_target(target):
                    return "fallback"
            except Exception:
                return "fallback"
            self.outcomes[marker] = "unknown"
            try:
                result = self.rpc(
                    "send_message_to_thread", threadId=target["id"], message=f"[{marker}] {message}"
                )
                if result.get("success") is True and result.get("threadId") == target["id"]:
                    self.outcomes[marker] = "acknowledged"
                elif result.get("success") is False:
                    self.outcomes[marker] = "rejected"
            except Exception:
                pass
            return self.outcomes[marker]
