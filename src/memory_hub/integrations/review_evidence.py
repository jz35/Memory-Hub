"""Bounded, digest-checked inputs for an independent reviewer."""

import json

from .collaboration_policy import clean, digest, encode

PAGE = 30_000
PART = 48_000
MAX_BYTES = 12 * 1024 * 1024
MAX_PARTS = 48


class EvidenceError(ValueError):
    pass


class InvalidDecision(ValueError):
    pass


def fingerprint(c, task):
    """Called under the store lock, both at claim and immediately before committing."""
    rows = c._sql(
        """SELECT a.kind,e.id,e.digest,e.chars,e.original_bytes,e.cleared,e.truncated
        FROM collaboration_artifacts a JOIN collaboration_evidence e ON e.id=a.evidence_id
        WHERE a.attempt_id=? AND e.task_id=? ORDER BY a.kind""",
        task["attempt_id"],
        task["id"],
    )
    return digest([task["revision"], task["attempt_id"], task["code_digest"], [tuple(r) for r in rows]])


def read_complete(c, task, kind, remaining):
    key, project = task["id"], task["project_id"]
    ref = task["evidence_refs"].get(kind)
    if not ref:
        raise EvidenceError("missing_" + kind)
    cursor = None
    seen = set()
    chunks = []
    size = 0
    while True:
        try:
            page = c.read_evidence(project, key, ref, cursor=cursor, max_chars=PAGE)
        except ValueError as exc:
            raise EvidenceError("missing_page") from exc
        if page["cleared"] or page["truncated"] or not page["text"]:
            raise EvidenceError("incomplete_" + kind)
        if page["id"] != ref or page["kind"] != ("result" if kind == "report" else kind):
            raise EvidenceError("wrong_artifact")
        size += len(page["text"].encode())
        if max(size, page["original_bytes"]) > remaining:
            raise EvidenceError("evidence_budget")
        chunks.append(page["text"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
        if cursor in seen or len(page["text"]) != PAGE:
            raise EvidenceError("invalid_cursor")
        seen.add(cursor)
    text = "".join(chunks)
    if (
        not text.strip()
        or size != page["original_bytes"]
        or len(text) != page["chars"]
        or digest(text) != page["digest"]
    ):
        raise EvidenceError("digest_mismatch")
    return text


def load_inputs(c, task):
    kinds = ["report", "test"] if task["readonly"] else ["diff", "test"]
    if not task["readonly"] and "report" in task["evidence_refs"]:
        kinds.append("report")
    evidence = {}
    remaining = MAX_BYTES
    for kind in kinds:
        text = read_complete(c, task, kind, remaining)
        remaining -= len(text.encode())
        evidence[kind] = text
    try:
        checks = json.loads(evidence["test"])
        if (
            not isinstance(checks, dict)
            or checks.get("code_digest") != task["code_digest"]
            or checks.get("passed_operations") != list(task["spec"]["allowed_commands"])
            or checks.get("validation") != ("no_commands" if task["readonly"] else "commands_passed")
        ):
            raise EvidenceError("mismatched_checks")
    except json.JSONDecodeError as exc:
        raise EvidenceError("invalid_checks") from exc
    return evidence


def parts(text):
    start = 0
    while start < len(text):
        end = min(start + PART, len(text))
        if end < len(text):
            for marker in ("\ndiff --git ", "\n@@ ", "\n"):
                pos = text.rfind(marker, start, end)
                if pos >= start:
                    end = pos + 1
                    break
        yield text[start:end]
        start = end


def decide(reviewer, payload, cancel):
    try:
        answer = reviewer(payload, cancel)
        if type(answer) is not dict or set(answer) != {"verdict", "findings"}:
            raise InvalidDecision
        if answer["verdict"] not in ("approved", "changes_requested", "needs_human"):
            raise InvalidDecision
        clean(answer["findings"], 8192)
        return answer
    except ValueError as exc:
        raise InvalidDecision from exc


def review_inputs(evidence, spec, invoke, record):
    base = dict(goal=spec["goal"], acceptance=spec["acceptance"], test=evidence["test"])
    if len(base["test"]) > PART:
        raise EvidenceError("checks_budget")
    bodies = {k: v for k, v in evidence.items() if k != "test"}
    if sum(map(len, bodies.values())) <= PART:
        response = invoke({**base, **bodies})
        record([digest(bodies)])
        return response

    blocks = [(kind, block) for kind, text in bodies.items() for block in parts(text)]
    if len(blocks) > MAX_PARTS:
        raise EvidenceError("review_part_budget")
    coverage, findings = [], []
    for i, (kind, block) in enumerate(blocks, 1):
        identity = digest([i, kind, block])
        reply = invoke(dict(base, stage="part", part=i, total=len(blocks), **{kind: block}))
        coverage.append(identity)
        record(coverage)
        if reply["verdict"] != "approved":
            return reply
        findings.append(dict(part=i, kind=kind, digest=identity, findings=reply["findings"]))
    if len(encode(findings)) > PART:
        raise EvidenceError("summary_budget")
    return invoke(dict(base, stage="cross_file", parts=findings))
