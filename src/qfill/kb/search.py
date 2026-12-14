"""KB retrieval (D8): the question is tokenized and every token quoted, then OR-ed for FTS5.

Quoting makes FTS5 treat each token as a plain string, so punctuation or operators in the
question (`/ ( ' > ? - *`, AND/OR/NOT/NEAR) can never break the query syntax.
"""

import re

from qfill.store import KbHit, Store

# Generic English function words: they match almost every entry and only add noise to bm25.
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "if",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "the",
        "their",
        "there",
        "this",
        "to",
        "was",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "you",
        "your",
    ]
)


def tokens(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for token in re.findall(r"\w+", text.lower()):
        if len(token) > 1 and token not in STOPWORDS:
            seen.setdefault(token)
    return list(seen)


def build_match_query(text: str) -> str | None:
    """`"tok1" OR "tok2" ...`, or None when the text has no searchable token."""
    toks = tokens(text)
    return " OR ".join(f'"{t}"' for t in toks) if toks else None


def search(store: Store, text: str, k: int = 5) -> list[KbHit]:
    match = build_match_query(text)
    return store.search_kb(match, k) if match else []
