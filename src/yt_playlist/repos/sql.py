"""Shared SQLite parameter-list helpers for repository queries."""

SQL_CHUNK_SIZE = 400


def in_placeholders(values) -> str:
    """Return comma-separated '?' placeholders for a count or collection."""
    count = values if isinstance(values, int) else len(values)
    if count < 0:
        raise ValueError('in_placeholders count must be non-negative')
    return ','.join('?' * count)


def chunked(values, size: int = SQL_CHUNK_SIZE):
    """Yield slices of `values` of at most `size` items each."""
    items = values if isinstance(values, (list, tuple)) else list(values)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def fetch_in_chunks(conn, sql_template: str, values, *, prefix=(), suffix=(),
                    size: int = SQL_CHUNK_SIZE):
    """Execute `sql_template.format(in_placeholders(chunk))` over chunks and return all rows."""
    rows = []
    for chunk in chunked(values, size):
        rows.extend(conn.execute(
            sql_template.format(in_placeholders(chunk)),
            (*prefix, *chunk, *suffix),
        ).fetchall())
    return rows
