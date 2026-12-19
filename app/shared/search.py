"""A person's search text as a query for the caption and story search indexes (SQLite FTS5)."""

MAX_SEARCH_WORDS: int = 32  # FTS5 caps an expression's size; words past this are ignored


def fts_query(q: str) -> str:
    """A person's search text as an FTS5 query that can't be a syntax error: each word quoted, so
    nothing in it is an operator, and matched as a prefix; every word must match. "" for blank text.
    NUL goes first since FTS5 would stop reading the query there, inside an open quote."""
    words: list[str] = q.replace("\x00", " ").split()[:MAX_SEARCH_WORDS]
    return " ".join('"' + word.replace('"', '""') + '"*' for word in words)
