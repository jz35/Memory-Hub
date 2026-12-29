from dataclasses import dataclass, field, asdict
import json
import os
from pathlib import Path
import secrets

from .models import Source
from .collaboration_models import RAW_LIMIT


def _collaboration_defaults(settings):
    defaults = {"raw_bytes": RAW_LIMIT, "attempt_seconds": 1800, "total_seconds": 5400, "rework_limit": 2, "review_slots": 2}
    if not isinstance(settings, dict) or settings.keys() - defaults.keys() or any(
        type(v) is not int or not 0 <= v < 2**63 for v in settings.values()
    ):
        raise ValueError("invalid collaboration defaults")
    defaults.update(settings)
    if not 1 <= defaults["review_slots"] <= 8:
        raise ValueError("invalid review concurrency")
    if not 0 < defaults["attempt_seconds"] <= defaults["total_seconds"]:
        raise ValueError("invalid execution limits")
    return defaults


APPEARANCE_THEMES = ('light', 'dark', 'system')
HOOK_MODES = ('basic', 'auto', 'strict')


def _hook_tokens(value, name, default, minimum, maximum):
    if value is None:
        return default
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass
class HubConfig:
    data_dir: Path
    port: int = 8765
    sources: list[Source] = field(default_factory=list)
    read_token: str = field(default="", repr=False)
    admin_token: str = field(default="", repr=False)
    auto_roots: list[str] = field(default_factory=list)
    auto_history: bool = True
    codex_sessions: str = ""
    cursor_projects: str = ""
    antigravity_home: str = ""
    allow_agent_handoff_writes: bool = True
    ui_theme: str = 'light'
    collaboration_defaults: dict = field(default_factory=lambda: _collaboration_defaults({}))
    hook_mode: str = 'auto'
    hook_overview_tokens: int = 500
    hook_prompt_tokens: int = 800
    targeted_scheduling: bool = True
    structured_handoff_enabled: bool = True
    use_adapter_registry: bool = True

    @property
    def structured_handoff_experimental(self) -> bool:
        """Backward-compatible alias for structured_handoff_enabled."""
        return self.structured_handoff_enabled

    @structured_handoff_experimental.setter
    def structured_handoff_experimental(self, value: bool) -> None:
        self.structured_handoff_enabled = bool(value)

    @property
    def device_id(self):
        from .sync.identity import get_device_id
        return get_device_id(self.data_dir)

    @property
    def db_path(self):
        return self.data_dir / "memory.sqlite3"

    @property
    def codex_root(self):
        return Path(self.codex_sessions) if self.codex_sessions else Path.home() / ".codex" / "sessions"

    @property
    def cursor_root(self):
        return Path(self.cursor_projects) if self.cursor_projects else Path.home() / ".cursor" / "projects"

    @property
    def claude_root(self):
        return (Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects").resolve()

    @property
    def antigravity_root(self):
        return Path(self.antigravity_home) if self.antigravity_home else Path(
            os.environ.get("ANTIGRAVITY_HOME") or Path.home() / ".gemini" / "antigravity"
        )

    @classmethod
    def initialize(cls, directory):
        root = Path(directory).resolve()
        root.mkdir(parents=True, exist_ok=True)
        config_path = root / "config.json"
        if config_path.exists():
            config = cls.load(root)
            _ = config.device_id
            return config
        config = cls(root, read_token=secrets.token_urlsafe(32), admin_token=secrets.token_urlsafe(32))
        for name, value in [("read.token", config.read_token), ("admin.token", config.admin_token)]:
            fd = os.open(root / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(value)
        config.save()
        _ = config.device_id
        return config

    @classmethod
    def load(cls, directory):
        root = Path(directory).resolve()
        settings = json.loads((root / "config.json").read_text(encoding="utf-8"))
        port = settings.get("port", 8765)
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            raise ValueError("port must be between 1024 and 65535")
        ui_theme = settings.get('ui_theme')
        raw_hook_mode = settings.get('hook_mode', 'auto')
        hook_mode = raw_hook_mode if raw_hook_mode in HOOK_MODES else 'auto'
        return cls(
            root,
            port,
            [Source(**s) for s in settings.get("sources", [])],
            (root / "read.token").read_text().strip(),
            (root / "admin.token").read_text().strip(),
            [str(r) for r in settings.get("auto_roots", [])],
            bool(settings.get("auto_history", True)),
            str(settings.get("codex_sessions", "")),
            str(settings.get("cursor_projects", "")),
            str(settings.get("antigravity_home", "")),
            settings.get("allow_agent_handoff_writes", True) is True,
            ui_theme=ui_theme if ui_theme in APPEARANCE_THEMES else 'light',
            collaboration_defaults=_collaboration_defaults(settings.get("collaboration_defaults", {})),
            hook_mode=hook_mode,
            hook_overview_tokens=_hook_tokens(settings.get("hook_overview_tokens"), "hook_overview_tokens", 500, 150, 2000),
            hook_prompt_tokens=_hook_tokens(settings.get("hook_prompt_tokens"), "hook_prompt_tokens", 800, 150, 4000),
            targeted_scheduling=settings.get("targeted_scheduling", True) is not False,
            structured_handoff_enabled=(
                settings["structured_handoff_enabled"] is not False
                if "structured_handoff_enabled" in settings
                else (
                    settings["structured_handoff_experimental"] is True
                    if "structured_handoff_experimental" in settings
                    else True
                )
            ),
            use_adapter_registry=settings.get("use_adapter_registry", True) is not False,
        )

    def public(self):
        return {
            "data_dir": str(self.data_dir),
            "port": self.port,
            "sources": [asdict(s) for s in self.sources],
            "url": f"http://127.0.0.1:{self.port}/mcp",
            "auto_roots": list(self.auto_roots),
            "auto_history": self.auto_history,
            "codex_sessions": self.codex_sessions,
            "cursor_projects": self.cursor_projects,
            "antigravity_home": self.antigravity_home,
            "allow_agent_handoff_writes": self.allow_agent_handoff_writes,
            "ui_theme": self.ui_theme,
            "collaboration_defaults": _collaboration_defaults(self.collaboration_defaults),
            "hook_mode": self.hook_mode,
            "hook_overview_tokens": self.hook_overview_tokens,
            "hook_prompt_tokens": self.hook_prompt_tokens,
            "targeted_scheduling": self.targeted_scheduling,
            "structured_handoff_enabled": self.structured_handoff_enabled,
            "use_adapter_registry": self.use_adapter_registry,
        }

    def save(self):
        pending = self.data_dir / "config.pending"
        pending.write_text(json.dumps(self.public(), ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(self.data_dir / "config.json")


class InstanceLock:
    def __init__(self, directory, filename="service.lock"):
        self.path, self.file = Path(directory) / filename, None

    def __enter__(self):
        self.file = self.path.open("a+b")
        # Windows can lock past EOF. A placeholder write can race another owner.
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise RuntimeError("Memory Hub already running for this data directory") from exc
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()
