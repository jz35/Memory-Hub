from dataclasses import dataclass, field
import re


SESSION_TOOLS = ("codex", "cursor", "claude")
CAPTURE_TOOLS = (*SESSION_TOOLS, "antigravity")


def is_custom_agent(tool):
    return isinstance(tool, str) and re.fullmatch(r"custom-[0-9a-f]{32}", tool) is not None


def is_valid_agent_id(tool):
    return (
        isinstance(tool, str)
        and not tool.startswith("custom-")
        and re.fullmatch(r"[a-z][a-z0-9._-]{1,63}", tool) is not None
    )


@dataclass
class Event:
    role: str = "metadata"
    text: str = ""
    native_id: str = ""
    timestamp: str = ""
    session_id: str = ""
    cwd: str = ""
    parent_session_id: str = ""
    kind: str = "main"
    agent_label: str = ""
    evidence: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Source:
    tool: str
    path: str
    project_id: str | None = None
    enabled: bool = True
    project_filter: str | tuple[str, ...] | None = None
    authorized_root: str | None = None
    root_identity: str | None = None
    custom_spec: dict | None = None

    def __post_init__(self):
        if is_custom_agent(self.tool):
            if not (
                self.custom_spec and self.authorized_root
                and self.root_identity and self.project_id and self.project_filter == (self.project_id,)
            ):
                raise ValueError("unsupported tool")
        elif self.tool not in CAPTURE_TOOLS and not is_valid_agent_id(self.tool):
            raise ValueError("unsupported tool")
