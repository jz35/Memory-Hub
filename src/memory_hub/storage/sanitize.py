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


_COMPILED = [(re.compile(pattern), replacement) for pattern, replacement in _PATTERNS]
_FAST_CHECK = re.compile(
    r"(?i)BEGIN |sk-|gh[pousr]_|github_pat_|Bearer\s|password|secret|api[_-]?key|access[_-]?token|data:image/|\x00"
)


def sanitize(text: str) -> str:
    if _FAST_CHECK.search(text) is None:
        return text
    for pattern, replacement in _COMPILED:
        text = pattern.sub(replacement, text)
    return text.replace("\x00", "")
