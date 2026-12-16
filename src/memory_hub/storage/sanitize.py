"""Redact common secrets without collecting configuration or hidden reasoning."""

import re

_PATTERNS = [
    (r"-----BEGIN (?:\w+ )?PRIVATE KEY-----[\s\S]*?-----END (?:\w+ )?PRIVATE KEY-----", "[REDACTED]"),
    (r"\b(?:sk-[\w-]{16,}|gh[pousr]_[\w]{20,}|github_pat_[\w]{20,})", "[REDACTED]"),
    (r"(?i)\bBearer\s+[\w.~-]+", "Bearer [REDACTED]"),
    (
        r"""(?i)(password|secret|api[_-]?key|access[_-]?token)["']?\s*[:=]\s*["']?[^\s"',}]{8,}""",
        r"\1=[REDACTED]",
    ),
    (r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=]+", "[IMAGE OMITTED]"),
]


def sanitize(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = re.sub(pattern, replacement, text)
    return text.replace("\x00", "")
