"""Pure domain rules for collaboration review validation, replay, and task transitions."""

from dataclasses import asdict, dataclass
import json
import re

from ....collaboration_models import ReviewDecision, TERMINAL

_IDENTIFIER_RE = re.compile(r"[\w.:@/+\[\]-]+")
_POLICY_SECRET_RE = re.compile(
    r"""(?i)\b([\w-]*(?:token|secret|password|api[_-]?key|authorization))["']?\s*[:=]\s*["']?(?:Bearer\s+)?[^\s"',}]+"""
)
_SANITIZE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN (?:\w+ )?PRIVATE KEY-----[\s\S]*?-----END (?:\w+ )?PRIVATE KEY-----"),
        "[REDACTED]",
    ),
    (re.compile(r"\b(?:sk-[\w-]{16,}|gh[pousr]_[\w]{20,}|github_pat_[\w]{20,})"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[\w.~-]+"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"""(?i)(password|secret|api[_-]?key|access[_-]?token)["']?\s*[:=]\s*["']?[^\s"',}]{8,}"""
        ),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=]+"), "[IMAGE OMITTED]"),
)


def _require(condition: bool, message: str = "invalid collaboration operation") -> None:
    if not condition:
        raise ValueError(message)


def _redact(text: str) -> str:
    _require(isinstance(text, str))
    value = _POLICY_SECRET_RE.sub(r"\1=[REDACTED]", text)
    for pattern, replacement in _SANITIZE_PATTERNS:
        value = pattern.sub(replacement, value)
    return value.replace("\x00", "")


def _clean(value: str, limit: int = 256) -> str:
    _require(
        isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip()) and _redact(value) == value,
        "empty, oversized or sensitive field",
    )
    return value


def validate_review_id(value: str) -> str:
    """Validate an identifier used for review_id or validation evidence references."""
    _require(_IDENTIFIER_RE.fullmatch(_clean(value)) is not None, "invalid identifier")
    return value


def canonical_decision_payload(decision: ReviewDecision) -> str:
    """Encode ReviewDecision identically to the persisted collaboration_reviews payload."""
    return json.dumps(
        asdict(decision),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


@dataclass(frozen=True)
class ReviewTarget:
    """Minimal task + policy snapshot required to decide a review transition."""

    project_id: str
    task_id: str
    state: str
    state_version: int
    revision: int
    attempt_id: str
    code_digest: str
    review_state: str
    wait_reason: str | None
    readonly: bool
    rework_count: int
    execution_seconds: int
    spec_rework_limit: int | None
    grant_id: str | None
    policy_grant_id: str | None
    policy_mode: str
    policy_auto_accept: bool
    policy_rework_limit: int
    policy_total_seconds: int
    cancel_requested: bool = False
    stop_requested: bool = False


@dataclass(frozen=True)
class ReviewTransition:
    """Computed domain outcome to persist inside one local transaction."""

    review_id: str
    verdict: str
    task_changes: dict
    evidence_findings: str | None


def validate_review_decision(decision: ReviewDecision) -> None:
    """Validate ReviewDecision structure, references, and findings hygiene."""
    _require(isinstance(decision, ReviewDecision))
    validate_review_id(decision.review_id)
    _require(
        decision.verdict in ("approved", "changes_requested")
        and isinstance(decision.findings, str)
        and isinstance(decision.validation_refs, (list, tuple))
        and 0 < len(decision.validation_refs) <= 1024
    )
    for ref in decision.validation_refs:
        validate_review_id(ref)
    if decision.findings or decision.verdict == "changes_requested":
        _clean(decision.findings, 16384)


def evaluate_review_replay(
    existing_task_id: str,
    existing_encoded_decision: str,
    task_id: str,
    decision: ReviewDecision,
) -> None:
    """Allow identical idempotent retries and reject conflicting payloads for the same review_id."""
    _require(
        existing_task_id == task_id and existing_encoded_decision == canonical_decision_payload(decision),
        "review conflict",
    )


def evaluate_review(
    target: ReviewTarget,
    decision: ReviewDecision,
    expected_version: int,
) -> ReviewTransition:
    """Evaluate all review eligibility and task state transition rules purely in memory."""
    _require(isinstance(decision, ReviewDecision))
    validate_review_id(decision.review_id)
    _require(
        type(expected_version) is int
        and type(decision.revision) is int
        and target.state not in TERMINAL
        and not target.cancel_requested
        and not target.stop_requested
        and target.state_version == expected_version
        and target.review_state == "pending"
        and target.revision == decision.revision
        and target.attempt_id == decision.attempt_id
        and target.code_digest == decision.code_digest
        and not target.wait_reason
    )
    validate_review_decision(decision)

    changes: dict = {"review_state": decision.verdict}
    if decision.verdict == "changes_requested":
        limit = target.policy_rework_limit if target.spec_rework_limit is None else target.spec_rework_limit
        if target.rework_count >= limit:
            changes["wait_reason"] = "rework_limit"
        elif target.execution_seconds >= target.policy_total_seconds:
            changes["wait_reason"] = "execution_limit"
        else:
            changes["state"] = "authorized"
            changes["execution_state"] = "rework"
    elif decision.verdict == "approved" and not target.readonly and target.policy_mode != "legacy":
        if not (target.policy_auto_accept and target.grant_id == target.policy_grant_id):
            changes["wait_reason"] = "accept_changes"

    return ReviewTransition(
        review_id=decision.review_id,
        verdict=decision.verdict,
        task_changes=changes,
        evidence_findings=decision.findings or None,
    )
