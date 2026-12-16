"""Policy checks shared by the local approval boundary and the task store."""

from dataclasses import asdict, dataclass, field, is_dataclass
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import secrets
import time
from urllib.parse import urlsplit

from ..collaboration_models import ExecutionPolicy, LeadRef, TaskSpec
from ..common import canonical, utcnow
from ..storage.sanitize import sanitize


def encode(value):
    return json.dumps(
        asdict(value) if is_dataclass(value) else value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def require(condition, message="invalid collaboration operation"):
    if not condition:
        raise ValueError(message)


def redact(text):
    require(isinstance(text, str))
    return sanitize(
        re.sub(
            r"""(?i)\b([\w-]*(?:token|secret|password|api[_-]?key|authorization))["']?\s*[:=]\s*["']?(?:Bearer\s+)?[^\s"',}]+""",
            r"\1=[REDACTED]",
            text,
        )
    )


def clean(value, limit=256):
    require(
        isinstance(value, str) and 0 < len(value) <= limit and value.strip() and redact(value) == value,
        "empty, oversized or sensitive field",
    )
    return value


def identifier(value):
    require(re.fullmatch(r"[\w.:@/+\[\]-]+", clean(value)), "invalid identifier")
    return value


def safe_path(root, value):
    clean(value, 4096)
    parts = value.split("/")
    require(
        not PureWindowsPath(value).anchor
        and not any(c in value for c in "\\:*?<>|")
        and all(
            part not in ("", ".", "..") and part.casefold() != ".git" and part.rstrip(" .") == part
            for part in parts
        ),
        "unsafe relative path",
    )
    base = Path(root).resolve()
    path = base
    for part in parts:
        path = path / part
        require(
            not path.is_symlink() and path.resolve() == path and path.resolve().is_relative_to(base),
            "linked paths are not supported",
        )
    return path


def resolve_rules(root, allowed_paths, approved_sources=("AGENTS.md", "CLAUDE.md")):
    base = Path(root).resolve()
    dirs = {base}
    for relative in allowed_paths:
        path = safe_path(base, relative)
        if not path.is_dir():
            path = path.parent
        while path != base:
            dirs.add(path)
            path = path.parent
    manifest = {}
    for folder in sorted(dirs):
        for name in approved_sources:
            require(name in ("AGENTS.md", "CLAUDE.md"))
            rel = (folder / name).relative_to(base).as_posix()
            file = safe_path(base, rel)
            if file.is_file():
                manifest[rel] = hashlib.sha256(file.read_bytes()).hexdigest()
    return manifest


def rules_digest(root, paths):
    return digest(resolve_rules(root, paths))


def common_dir(root):
    """Resolve ordinary checkouts, linked worktrees and nested project roots without executing git."""
    base = Path(root).resolve()
    for parent in (base, *base.parents):
        git = parent / ".git"
        if git.is_file():
            label, sep, target = git.read_text(encoding="utf-8").strip().partition(": ")
            require(label == "gitdir" and sep and target, "invalid git directory")
            git = (parent / target).resolve()
            require(git.is_dir(), "invalid git directory")
        if git.is_dir():
            shared = git / "commondir"
            if shared.is_file():
                git = (git / shared.read_text(encoding="utf-8").strip()).resolve()
                require(git.is_dir(), "invalid common directory")
            return canonical(str(git.resolve()))
    return ""


def validate_policy(policy):
    require(isinstance(policy, ExecutionPolicy))
    clean(policy.registered_root, 4096)
    require(Path(policy.registered_root).is_absolute() and Path(policy.registered_root).is_dir())
    identifier(policy.provider_profile_ref)
    identifier(policy.model)
    require(type(policy.enabled) is bool and type(policy.preapproved) is bool)
    require(type(policy.codex_auto_review) is bool)
    require(policy.reviewer in ("", "codex"))
    require(policy.mode in ("legacy", "manual", "semi", "autonomous"))
    require(type(policy.auto_accept) is bool and type(policy.expires_at) is int)
    require(not policy.auto_accept or policy.mode == "autonomous")
    if policy.mode != "legacy":
        require(policy.preapproved == (policy.mode in ("semi", "autonomous")))
        require(policy.expires_at > 0 if policy.preapproved else policy.expires_at == 0)
    if policy.preapproved:
        require(
            isinstance(policy.approved_lead_digest, str)
            and re.fullmatch("[0-9a-f]{64}", policy.approved_lead_digest),
            "preapproval requires a bound lead",
        )
    else:
        require(policy.approved_lead_digest == "")
    for values in (policy.allowed_runners, policy.allowed_paths, policy.allowed_commands):
        require(isinstance(values, (list, tuple)) and len(values) <= 1024)
    require(policy.allowed_runners)
    seen = set()
    require(isinstance(policy.command_argv, (list, tuple)))
    for name, argv in policy.command_argv:
        require(name in policy.allowed_commands and name not in seen, "invalid command binding")
        require(isinstance(argv, (tuple, list)) and 0 < len(argv) <= 128)
        for arg in argv:
            clean(arg, 4096)
        require(Path(argv[0]).is_absolute() and Path(argv[0]).suffix.lower() not in (".cmd", ".bat"))
        seen.add(name)
    for name in (*policy.allowed_runners, *policy.allowed_commands):
        identifier(name)
    for value in (policy.raw_bytes, policy.attempt_seconds, policy.total_seconds, policy.rework_limit):
        require(type(value) is int and 0 <= value < 2**63)
    require(0 < policy.attempt_seconds <= policy.total_seconds)
    require(
        policy.rules_digest == rules_digest(policy.registered_root, policy.allowed_paths), "rules changed"
    )


def authorize_task(policy, spec, revision, repo):
    require(isinstance(spec, TaskSpec) and isinstance(spec.lead_ref, LeadRef))
    require(type(spec.readonly) is bool and type(spec.policy_revision) is int)
    require(
        policy.enabled and spec.policy_revision == revision and spec.worker_runner in policy.allowed_runners,
        "inactive or changed policy",
    )
    clean(spec.goal, 8192)
    clean(spec.acceptance, 16384)
    identifier(spec.lead_ref.lead_tool)
    for ref in (spec.lead_ref.host_id, spec.lead_ref.native_thread_id, spec.lead_ref.hub_session_id):
        if ref != "":
            clean(ref)
    for items in (
        spec.allowed_paths,
        spec.allowed_commands,
        spec.selected_untracked,
        spec.history_evidence_refs,
    ):
        require(isinstance(items, (list, tuple)) and len(items) <= 1024)
    for ref in spec.history_evidence_refs:
        identifier(ref)
    require(spec.readonly or (repo and spec.allowed_paths), "write requires a Git workspace")
    require(not spec.readonly or not spec.allowed_commands, "read-only tasks cannot run commands")
    require(set(spec.allowed_commands) <= set(policy.allowed_commands), "commands outside policy")
    require(set(spec.selected_untracked) <= set(spec.allowed_paths))
    for path in spec.allowed_paths:
        safe_path(policy.registered_root, path)
        require(path in policy.allowed_paths, "path outside policy")
    require(
        spec.rework_limit is None
        or (type(spec.rework_limit) is int and 0 <= spec.rework_limit <= policy.rework_limit)
    )
    require(len(encode(spec)) <= 65536)


_SEAL = object()


@dataclass(frozen=True)
class VerifiedGrant:
    project_id: str
    action: str
    version: int
    subject: str
    seal: object = field(repr=False)
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    issued_at: str = field(default_factory=utcnow)
    deadline: float = field(default_factory=lambda: time.monotonic() + 60)

    def check(self, project_id, action, version, subject):
        require(
            self.seal is _SEAL
            and self.deadline > time.monotonic()
            and (self.project_id, self.action, self.version, self.subject)
            == (project_id, action, version, subject),
            "local approval mismatch",
        )


def verify_local_grant(browser, scope, project_id, action, version, subject):
    """Only use server-owned ASGI scope and BrowserSessions, never request JSON."""
    require(type(version) is int and 0 <= version < 2**63)
    require(
        scope.get("type") == "http"
        and scope.get("method") == "POST"
        and (
            scope.get("path") == "/api/ui/collaboration"
            or scope.get("path", "").startswith("/api/ui/collaboration/")
        )
        and scope.get("ui_session"),
        "authenticated UI session required",
    )
    headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
    require(headers.get("host") in (f"127.0.0.1:{browser.config.port}", f"localhost:{browser.config.port}"))
    session = scope["ui_session"]
    require(
        browser.authenticate(scope, headers) is None and scope["ui_session"] is session, "invalid approval"
    )
    return VerifiedGrant(project_id, action, version, subject, _SEAL)


def build_execution_env(profile_ref, parent_env, profiles, expected_model):
    selected = profiles.get(profile_ref)
    require(selected and selected.get("ANTHROPIC_MODEL") == expected_model, "profile mismatch")
    url = urlsplit(selected.get("ANTHROPIC_BASE_URL", ""))
    require(
        url.scheme == "https"
        and url.hostname
        and not url.username
        and not url.password
        and not url.query
        and not url.fragment,
        "invalid provider endpoint",
    )
    credentials = [key for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY") if selected.get(key)]
    require(len(credentials) == 1, "missing or ambiguous credential")
    env = {
        k: v
        for k, v in parent_env.items()
        if k.upper()
        in {"PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "APPDATA", "LOCALAPPDATA"}
    }
    for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", *credentials):
        require(isinstance(selected[key], str) and selected[key].strip() and "\x00" not in selected[key])
        env[key] = selected[key]
    return env
