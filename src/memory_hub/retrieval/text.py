"""Application-side CJK and code tokenization for SQLite FTS5."""

from datetime import datetime, timezone
from functools import lru_cache
import logging
import re

import jieba

jieba.setLogLevel(logging.ERROR)
_WORDS = re.compile(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+")


@lru_cache(maxsize=16384)
def _cjk_tokens(word: str, include_bigrams: bool) -> tuple[str, ...]:
    parts = [t.strip() for t in jieba.cut_for_search(word) if t.strip()]
    if include_bigrams:
        # Bigrams preserve useful substrings even for names not in the dictionary.
        parts.extend(word[i : i + 2] for i in range(len(word) - 1))
    return tuple(dict.fromkeys(parts))


def tokens(text: str) -> list[str]:
    result = []
    for word in _WORDS.findall(text.lower()):
        if word[0] >= "\u3400":
            result.extend(_cjk_tokens(word, True))
        else:
            result.append(word)
            if "_" in word:
                result.extend(p for p in word.split("_") if p)
    return list(dict.fromkeys(result))


_STOP = {"or", "and", "not", "near"}
# A clearly better bm25 match stays ahead of a merely newer one; a close match can still rise when it is new.
RELEVANCE_WEIGHT = 0.75
RECENCY_WEIGHT = 0.25


def query_terms(query: str) -> list[str]:
    terms = tokens(query)[:16]
    return [t for t in terms if t not in _STOP]


def content_terms(query: str) -> list[str]:
    """Words that must occur together. Character bigrams stay in the index and the any-term fallback."""
    result = []
    for word in _WORDS.findall(query.lower()):
        if word[0] >= "\u3400":
            result.extend(_cjk_tokens(word, False))
        else:
            result.append(word)
            result.extend(part for part in word.split("_") if part)
    return list(dict.fromkeys(term.strip() for term in result if term.strip() and term.strip() not in _STOP))[:16]


def _quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def expression(query: str) -> str:
    return " OR ".join(_quote(term) for term in query_terms(query))


def and_expression(query: str) -> str:
    return " AND ".join(_quote(term) for term in content_terms(query))


def parsed_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def event_time(timestamp, collected_at):
    """UTC seconds; invalid/missing source time falls back to collection, then epoch."""
    for value in (timestamp, collected_at):
        parsed = parsed_time(value)
        if parsed is not None:
            return parsed
    return 0.0


def blend_scores(hits: list[dict]) -> list[dict]:
    """Order one candidate set. FTS5 bm25 is better when it is more negative."""
    hits = list(hits)
    if not hits:
        return []
    ranks = [hit["rank"] for hit in hits]
    seqs = [hit.get("event_time", hit["seq"]) for hit in hits]
    best, worst = min(ranks), max(ranks)
    newest, oldest = max(seqs), min(seqs)
    rank_span = worst - best
    seq_span = newest - oldest
    for hit in hits:
        relevance = 1.0 if rank_span == 0 else (worst - hit["rank"]) / rank_span
        recency = 1.0 if seq_span == 0 else (hit.get("event_time", hit["seq"]) - oldest) / seq_span
        hit["score"] = RELEVANCE_WEIGHT * relevance + RECENCY_WEIGHT * recency
    return sorted(hits, key=lambda hit: (
        -hit["score"], -hit.get("event_time", hit["seq"]), -hit["seq"], hit["id"],
    ))


def matching_span(text: str, terms: list[str]) -> tuple[int, int] | None:
    """Locate an indexed word, code part or CJK token, retaining original character offsets."""
    wanted = set(terms)
    wants_cjk = any(re.search(r"[\u3400-\u9fff]", term) for term in wanted)
    lowered = text.lower()
    for word in _WORDS.finditer(lowered):
        value = word.group()
        if re.search(r"[\u3400-\u9fff]", value):
            if not wants_cjk:
                continue
            spans = list(jieba.tokenize(value, mode="search"))
            spans.extend((value[i : i + 2], i, i + 2) for i in range(len(value) - 1))
        else:
            spans = [(value, 0, len(value))]
            spans.extend((part.group(), part.start(), part.end()) for part in re.finditer(r"[^_]+", value))
        matches = [(start, end) for token, start, end in spans if token in wanted]
        if not matches:
            continue
        start, end = min(matches, key=lambda span: (span[0], -span[1]))
        start, end = word.start() + start, word.start() + end
        if len(lowered) == len(text):
            return start, end
        # Some characters (e.g. İ) expand during lowercasing; offsets still address stored text.
        positions = [index for index, char in enumerate(text) for _ in char.lower()]
        return positions[start], positions[end - 1] + 1
    return None
